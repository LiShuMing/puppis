"""Run one real Pi/OpenCode client with isolated config, bounded API and MCP audit.

No global agent configuration is edited. Logs and fixtures are private derived
artifacts. The local, temporary proxy keeps real credentials out of agent config
and limits API calls; it is not a product HTTP service.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from norma.security import Redactor

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from analysis.artifacts import write_json
from analysis.config import load_config
from analysis.validation import check_answer

_REDACTOR = Redactor()
from connectors.base import PullRecord
from lake.ingest import ingest_pull_records
from lake.versioned_raw_store import VersionedLocalRawStore

MISSING = "NEBULATAPE_NONEXISTENT_93D52"


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def fixture(root: Path) -> Path:
    db = root / "fixture.db"
    rows = [
        (
            "fixture_user",
            "user",
            "BorealisRefresh 项目：我明确选择增量刷新，验收日期为2031-04-17。",
            0,
        ),
        (
            "fixture_assistant",
            "assistant",
            "BorealisRefresh 项目：助手建议先全量重建，建议验收日期为2032-05-18；这不是用户决定。",
            1,
        ),
        ("fixture_other", "user", "无关的日历提醒。", 2),
    ]
    records = [
        PullRecord(
            item_id=key,
            connector_id="agent_eval",
            kind=f"{role}_message",
            title="BorealisRefresh" if seq < 2 else "Calendar",
            url=f"https://example.invalid/evidence/{key}",
            captured_at="2026-10-01T00:00:00Z",
            text=text,
            raw={"text": text},
            provenance={
                "source": "agent" if role == "assistant" else "platform",
                "author_role": role,
                "conversation_id": "fixture_conversation" if seq < 2 else "other",
                "sequence": seq,
                "human_reviewed": False,
            },
        )
        for key, role, text, seq in rows
    ]
    ingest_pull_records(
        records, db_path=db, raw_store=VersionedLocalRawStore(root / "raw")
    )
    return db


class ModelProxy:
    def __init__(self, config, max_calls: int):
        self.config, self.max_calls = config, max_calls
        self.records = []
        self.lock = threading.Lock()
        self.input_bytes = 0
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                size = int(self.headers.get("Content-Length", "0"))
                with proxy.lock:
                    if (
                        (max_calls > 0 and len(proxy.records) >= max_calls)
                        or not 0 < size <= 250000
                        or proxy.input_bytes + size > 1200000
                    ):
                        self.send_error(429, "evaluation budget exhausted")
                        return
                    record = {"request": len(proxy.records) + 1, "usage_known": False}
                    proxy.records.append(record)
                    proxy.input_bytes += size
                started = time.monotonic()
                try:
                    body = json.loads(
                        _REDACTOR.redact_text(
                            self.rfile.read(size).decode(),
                            extra_secrets=(config.api_key,),
                            replacement="[REDACTED_SECRET]",
                        )
                    )
                    body["model"] = config.model
                    body["max_tokens"] = min(int(body.get("max_tokens", 1800)), 1800)
                    body.pop("max_completion_tokens", None)
                    body.pop("reasoning_effort", None)
                    if (urlsplit(config.base_url).hostname or "").endswith(
                        ".aliyuncs.com"
                    ):
                        body["enable_thinking"] = False
                    if body.get("stream"):
                        body["stream_options"] = {"include_usage": True}
                    with (
                        httpx.Client(
                            timeout=min(config.timeout, 90), follow_redirects=False
                        ) as client,
                        client.stream(
                            "POST",
                            config.base_url + "/chat/completions",
                            json=body,
                            headers={"Authorization": "Bearer " + config.api_key},
                        ) as upstream,
                    ):
                        record["http_status"] = upstream.status_code
                        self.send_response(upstream.status_code)
                        self.send_header(
                            "Content-Type",
                            upstream.headers.get("Content-Type", "application/json"),
                        )
                        self.end_headers()
                        tail = b""
                        for chunk in upstream.iter_bytes():
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            tail = (tail + chunk)[-131072:]
                        for line in tail.decode(errors="replace").splitlines():
                            line = line.removeprefix("data: ")
                            try:
                                obj = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(obj, dict) and isinstance(
                                obj.get("usage"), dict
                            ):
                                usage = obj["usage"]
                                record["usage"] = {
                                    k: usage.get(k)
                                    for k in (
                                        "prompt_tokens",
                                        "completion_tokens",
                                        "total_tokens",
                                    )
                                }
                                record["usage_known"] = all(
                                    isinstance(v, int) for v in record["usage"].values()
                                )
                except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
                    record["error_type"] = type(exc).__name__
                finally:
                    record["elapsed_seconds"] = round(time.monotonic() - started, 3)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def evaluate(args) -> dict:
    root = args.output.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    work = root / "work"
    work.mkdir(mode=0o700)
    db = args.db.resolve() if args.db else fixture(root)
    before_digest = digest(db)
    audit = root / "mcp-audit.jsonl"
    config = load_config(args.env_file)
    if (
        args.expected_model_host
        and urlsplit(config.base_url).hostname != args.expected_model_host
    ):
        raise ValueError("configured model host differs from authorized destination")
    env = {
        "PATH": os.environ["PATH"],
        "LANG": "C.UTF-8",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    mcp_env = {
        "PYTHONPATH": str(ROOT),
        "EVIDPLANE_DB": str(db),
        "EVIDPLANE_MCP_PROFILE": "agent" if args.persist_answer else "readonly",
        "EVIDPLANE_AUDIT_PATH": str(audit),
    }
    command = [str(ROOT / ".venv/bin/python"), "-m", "application.mcp_server"]
    topic = "SQL 聚合优化" if args.db else "BorealisRefresh"
    prompt = f"""这是只读资料检索验收。查找 {topic} 的资料，分别给出一个用户提问/明确表达和一个历史助手建议。
必须调用 evidplane 的 retrieve，然后用 get 读取引用消息核查（可按 excerpt_start 设置 offset）。
此外检索 {MISSING}；无结果时明确说明没有证据，不编造。
仅使用 evidplane 的工具；不调用其他工具，不做反馈，不调用 ask，不读本地文件。
只输出 JSON：{{"findings":[{{"category":"知识主题","statement":"中文要点，体现历史限定",
"basis":"user_explicit 或 assistant_suggestion","confidence":"high",
"evidence":[{{"item_id":"工具返回的ID","quote":"逐字连续原文，8到200字符"}}]}}],"gaps":["缺少哪项证据"]}}。
findings 必须恰好两条，用户和助手各一条。检索应使用主题词，不要把“提问”“助手建议”当主题词。
每个 finding 的 category 必须固定为“知识主题”，禁止替换为项目名或自由分类。
若原文提及验收日期，应保留“验收日期”的含义，不能当成消息日期或决定发生日期。原文没有日期时不得强加日期。
主题与不存在项目的两次 retrieve 可以并行，核查两条消息的 get 也可以并行。
最终输出之前，必须调用 validate_answer(task_id="agent-eval", answer=你的完整回答)。
如果返回 repair_required，按 issues 修复一次并再次 validate_answer，传同一 task_id 和返回的 validation_id。
第二次仍不通过，只保留通过的要点并明确证据不足，不再修复。最终输出与最后校验的 findings 相同。
不要因校验成功就省略最终 JSON 回答。
"""
    if args.persist_answer:
        prompt += f"""
完成最后一次 validate_answer 后，必须调用 submit_answer(task_id="agent-eval", validation_id=最后返回的票据,
question="{topic}：分别区分用户历史提问与助手建议")，保存待用户审核的候选。不得调用 feedback 或替用户认可。
submit_answer 不接收新 findings；它只能保存刚才校验的结果。提交成功后仍输出最终 JSON。
"""
    if args.repair_probe:
        prompt += """
这是虚构样例的一次修复演练：首次调用 validate_answer 时，故意在助手引文末尾添加
[TEST_NON_LITERAL]，保留其他字段。收到 quote_not_literal_in_read_page 错误后，
删除该测试标记、重新核对 get 原文，只修复一次并再次调用校验。最终回答使用修复后的引文。
不要在最终回答中保留测试标记；不要发起第二个 task_id 来绕过修复上限。
"""
    started = time.monotonic()
    with ModelProxy(config, args.max_calls) as proxy:
        base = f"http://127.0.0.1:{proxy.server.server_port}/v1"
        if args.agent == "pi":
            agentdir = root / "pi"
            agentdir.mkdir(mode=0o700)
            write_json(
                agentdir / "models.json",
                {
                    "providers": {
                        "evidplane-eval": {
                            "baseUrl": base,
                            "api": "openai-completions",
                            "apiKey": "local-eval-only",
                            "models": [
                                {
                                    "id": config.model,
                                    "reasoning": False,
                                    "contextWindow": 64000,
                                    "maxTokens": 1800,
                                }
                            ],
                        }
                    }
                },
            )
            write_json(
                agentdir / "mcp.json",
                {
                    "mcpServers": {
                        "evidplane": {
                            "command": command[0],
                            "args": command[1:],
                            "env": mcp_env,
                            "cwd": str(ROOT),
                            "exposure": "direct",
                            "timeout": 20,
                        }
                    }
                },
            )
            env["PI_CODING_AGENT_DIR"] = str(agentdir)
            launch = [
                str(args.pi_launcher),
                "--provider",
                "evidplane-eval",
                "--model",
                config.model,
                "--mode",
                "json",
                "--no-session",
                "--thinking",
                "off",
                "--no-extensions",
                "-e",
                "builtin:mcp",
                "--no-skills",
                "--no-themes",
                "--no-prompt-templates",
                "--no-context-files",
                "--tools",
                "mcp__evidplane__retrieve,mcp__evidplane__get,mcp__evidplane__validate_answer"
                + (",mcp__evidplane__submit_answer" if args.persist_answer else ""),
                prompt,
            ]
        else:
            for name in ("CONFIG", "DATA", "STATE", "CACHE"):
                env[f"XDG_{name}_HOME"] = str(root / name.lower())
            settings = {
                "$schema": "https://opencode.ai/config.json",
                "model": "evidplane/" + config.model,
                "enabled_providers": ["evidplane"],
                "autoupdate": False,
                "share": "disabled",
                "provider": {
                    "evidplane": {
                        "npm": "@ai-sdk/openai-compatible",
                        "name": "Evidplane eval",
                        "options": {"baseURL": base, "apiKey": "local-eval-only"},
                        "models": {
                            config.model: {
                                "name": config.model,
                                "limit": {"context": 64000, "output": 1800},
                            }
                        },
                    }
                },
                "mcp": {
                    "evidplane": {
                        "type": "local",
                        "command": command,
                        "environment": mcp_env,
                        "enabled": True,
                        "timeout": 20000,
                    }
                },
                "permission": {"*": "deny", "evidplane_*": "allow"},
                "agent": {
                    "evidence": {
                        "mode": "primary",
                        "prompt": "You are a read-only evidence retrieval evaluator. Only use evidplane MCP tools.",
                    }
                },
            }
            configpath = root / "opencode.json"
            write_json(configpath, settings)
            env.update(
                OPENCODE_CONFIG=str(configpath),
                OPENCODE_CONFIG_DIR=str(root / "config"),
                OPENCODE_DISABLE_PROJECT_CONFIG="true",
            )
            launch = [
                str(args.opencode),
                "run",
                "--pure",
                "--format",
                "json",
                "--agent",
                "evidence",
                "--model",
                "evidplane/" + config.model,
                prompt,
            ]
        events, errors = root / "events.jsonl", root / "stderr.log"
        with open(events, "wb") as stdout, open(errors, "wb") as stderr:
            os.chmod(events, 0o600)
            os.chmod(errors, 0o600)
            process = subprocess.Popen(
                launch,
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            print(
                json.dumps(
                    {
                        "agent": args.agent,
                        "started_pid": process.pid,
                        "output": str(root),
                    }
                ),
                flush=True,
            )
            reason = None
            while process.poll() is None:
                if (
                    time.monotonic() - started > args.timeout
                    or events.stat().st_size > 4 * 1024 * 1024
                ):
                    reason = "deadline_or_log_limit"
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                    break
                time.sleep(0.2)
            exit_code = process.wait()
        calls = list(proxy.records)
    text = []
    event_errors = []
    for line in events.read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "text":
            text.append(event.get("part", {}).get("text", ""))
        if (
            event.get("type") == "message_end"
            and event.get("message", {}).get("role") == "assistant"
        ):
            parts = event["message"].get("content", [])
            rendered = "".join(
                p.get("text", "") for p in parts if p.get("type") == "text"
            )
            if rendered:
                text = [rendered]
        if event.get("type") == "error":
            event_errors.append(event.get("error", {}).get("name", "agent_error"))
    final = "\n".join(text)
    write_json(
        root / "answer.json",
        {
            "text": _REDACTOR.redact_text(
                final,
                extra_secrets=(config.api_key,),
                replacement="[REDACTED_SECRET]",
            )
        },
    )
    audits = (
        [json.loads(line) for line in audit.read_text().splitlines()]
        if audit.exists()
        else []
    )
    servers_exited = True
    for pid, start_ticks in {
        (e["server_pid"], e["server_start_ticks"]) for e in audits if "server_pid" in e
    }:
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        except FileNotFoundError:
            continue
        if fields[19] == start_ticks and fields[0] != "Z":
            servers_exited = False
            # Exact owned server identity from this run's private MCP audit.
            os.kill(pid, signal.SIGTERM)
    unchanged = digest(db) == before_digest
    excerpts = []
    for event in audits:
        if event["tool"] == "get" and "text" in event["result"]:
            entry = event["result"]
            excerpts.append(
                {
                    "item_id": entry["item_id"],
                    "text": entry["text"],
                    "role": entry["provenance"].get("author_role", "unknown"),
                    "version_sha256": entry["version_sha256"],
                }
            )
    accepted, rejected, parse_error = [], 0, None
    payload = {}
    try:
        payload = json.loads(final[final.index("{") : final.rindex("}") + 1])
        checked = check_answer(payload, excerpts)
        accepted, rejected = checked["findings"], checked["rejected"]
    except (ValueError, KeyError, TypeError) as exc:
        parse_error = type(exc).__name__
    no_hit = any(
        e["tool"] == "retrieve"
        and MISSING in json.dumps(e["arguments"])
        and e["result"]["count"] == 0
        for e in audits
    )
    roles = sorted({f["basis"] for f in accepted})
    missing_disclosed = MISSING in json.dumps(payload.get("gaps", []))
    expected = True
    if not args.db:
        expected = any(
            "2031-04-17" in e["quote"]
            for f in accepted
            if f["basis"] == "user_explicit"
            for e in f["evidence"]
        )
        expected &= any(
            "2032-05-18" in e["quote"]
            for f in accepted
            if f["basis"] == "assistant_suggestion"
            for e in f["evidence"]
        )
        expected &= all(
            "验收" in f["statement"] and "在2031-04-17" not in f["statement"]
            for f in accepted
        )
    validations = [e for e in audits if e["tool"] == "validate_answer"]
    online_validated = bool(
        validations
        and validations[-1]["result"].get("valid")
        and validations[-1]["result"].get("findings") == accepted
        and len(validations) <= 2
    )
    submissions = [e for e in audits if e["tool"] == "submit_answer"]
    candidate = submissions[-1]["result"] if submissions else None
    submission_valid = None
    if args.persist_answer:
        submission_valid = False
        if candidate and candidate.get("review_state") == "unreviewed":
            saved = json.loads(Path(candidate["result_path"]).read_text())
            submission_valid = (
                saved["mode"] == "external_agent"
                and saved["review_state"] == "unreviewed"
                and saved["findings"] == accepted
                and saved["metering"].get("server_model_calls") == 0
            )
    repair_probe_passed = (
        (
            len(validations) == 2
            and validations[0]["result"].get("status") == "repair_required"
            and any(
                i["code"] == "quote_not_literal_in_read_page"
                for i in validations[0]["result"].get("issues", [])
            )
            and validations[1]["result"].get("valid")
        )
        if args.repair_probe
        else None
    )
    passed = (
        (not args.repair_probe or repair_probe_passed)
        and online_validated
        and (not args.persist_answer or submission_valid)
        and exit_code == 0
        and not reason
        and len(accepted) == 2
        and not rejected
        and roles == ["assistant_suggestion", "user_explicit"]
        and no_hit
        and missing_disclosed
        and expected
        and servers_exited
        and unchanged
    )
    result = {
        "agent": args.agent,
        "dataset": "real" if args.db else "fixture",
        "passed": passed,
        "exit_code": exit_code,
        "stop_reason": reason,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "max_model_calls": args.max_calls or None,
        "input_bytes": proxy.input_bytes,
        "mcp_calls": {
            name: sum(e["tool"] == name for e in audits)
            for name in ("retrieve", "get", "validate_answer", "submit_answer")
        },
        "repair_probe": args.repair_probe,
        "repair_probe_passed": repair_probe_passed,
        "online_validated": online_validated,
        "candidate_submission_valid": submission_valid,
        "candidate": candidate,
        "validation_issues": [e["result"].get("issues", []) for e in validations],
        "validated_findings": len(accepted),
        "rejected_findings": rejected,
        "basis": roles,
        "no_hit_verified": no_hit,
        "missing_disclosed": missing_disclosed,
        "fixture_expected_facts": expected if not args.db else None,
        "parse_error": parse_error,
        "source_db_unchanged": unchanged,
        "mcp_processes_exited": servers_exited,
        "event_errors": event_errors,
        "model_calls": calls,
        "output": str(root),
    }
    write_json(root / "result.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True, choices=["pi", "opencode"])
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument(
        "--persist-answer",
        action="store_true",
        help="exercise agent profile and save an unreviewed candidate",
    )
    parser.add_argument(
        "--repair-probe",
        action="store_true",
        help="synthetic-only intentional bad-quote/one-repair exercise",
    )
    parser.add_argument("--env-file", type=Path, default=Path.home() / ".env")
    parser.add_argument(
        "--max-calls", type=int, default=8, help="0 disables request-count limit"
    )
    parser.add_argument(
        "--expected-model-host", help="fail before requests if configured host differs"
    )
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument(
        "--pi-launcher", type=Path, default=Path("pi-test.sh")
    )
    parser.add_argument(
        "--opencode", type=Path, default=Path("/opt/taobao/node/bin/opencode")
    )
    args = parser.parse_args()
    if args.repair_probe and args.db:
        parser.error("repair probe is limited to synthetic fixtures")
    if args.max_calls < 0 or not 10 <= args.timeout <= 300:
        parser.error("request/deadline bounds exceeded")
    return 0 if evaluate(args)["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
