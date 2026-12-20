#!/usr/bin/env python3
"""Run the offline evidence gates with explicit isolation and preserved logs."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    """Create a new workspace, stop on failure, and retain each stage's evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    args = parser.parse_args()
    work = args.work_dir.resolve()
    work.mkdir(mode=0o700, parents=True, exist_ok=False)
    if sys.version_info < (3, 12):  # noqa: UP036 -- this script also diagnoses unsupported interpreters
        raise RuntimeError("Python 3.12+ required")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE VIRTUAL TABLE fts_probe USING fts5(body)")
    env = dict(
        os.environ,
        EVIDPLANE_DB=str(work / "lake.db"),
        EVIDPLANE_RAW_ROOT=str(work / "raw"),
        EVIDPLANE_RAW_BACKEND="local",
        EVIDPLANE_MCP_PROFILE="full",
        EVIDPLANE_DEMO_SEED="0",
        TMPDIR=str(work),
    )
    env.pop("EVIDPLANE_AUDIT_PATH", None)
    for name in (
        "EVIDPLANE_SEMANTIC",
        "EVIDPLANE_MODEL_DIR",
        "EVIDPLANE_VECTOR_INDEX",
        "EVIDPLANE_EMBEDDING_PYTHON",
        "EVIDPLANE_MIN_VECTOR_SCORE",
        "EVIDPLANE_RERANK",
        "EVIDPLANE_DEDUPLICATE",
        "EVIDPLANE_RETRIEVAL_EVENTS",
        "EVIDPLANE_SHADOW",
    ):
        env.pop(name, None)
    commands = [
        ("tests", ["-m", "pytest", "tests", "-q", f"--basetemp={work / 'pytest'}"])
    ]
    commands += [
        (name, [f"scripts/{name}.py"])
        for name in ("smoke_lake", "smoke_pack", "smoke_mcp", "smoke_l0_quality")
    ]
    commands += [
        ("stdio", ["scripts/check_stdio.py", "--work-dir", str(work / "stdio")])
    ]
    evidence = {
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "stages": [],
    }
    for name, command in commands:
        log = work / f"{name}.log"
        timed_out = False
        with log.open("w") as output:
            try:
                result = subprocess.run(
                    [sys.executable, *command],
                    cwd=ROOT,
                    env=env,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    check=False,
                    timeout=240,
                )
                code = result.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                code = 124
        evidence["stages"].append(
            {"name": name, "exit_code": code, "timeout": timed_out, "log": str(log)}
        )
        (work / "result.json").write_text(json.dumps(evidence, indent=2) + "\n")
        print(f"{name}: {'passed' if code == 0 else 'failed'} ({log})", flush=True)
        if code:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
