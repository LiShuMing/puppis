"""Markdown presentation of the unified question/answer record."""

from __future__ import annotations

import json


def render_run_report(result: dict) -> str:
    """Render a normalized run without changing its evidence or review state.

    Expects the application's run schema, including evidence for every citation;
    raises KeyError for missing references rather than inventing placeholder
    sources. captured_at labels message time, not a decision or acceptance date.
    Rendering does not independently validate citations or judge their meaning.
    """
    lines = [
        "# Evidplane 问答记录",
        "",
        result["question"],
        "",
        f"状态：`{result['status']}`；运行 ID：`{result['run_id']}`。",
        "引用已做程序检查，不等于人工认可；反馈另存，原记录保持不变。",
        "",
    ]
    evidence = {i["item_id"]: i for i in result["evidence"]["items"]}
    basis = {
        "user_explicit": "用户原话",
        "assistant_suggestion": "历史助手建议",
        "inference": "模型推断",
    }
    for n, finding in enumerate(result["findings"], 1):
        lines.extend(
            [
                f"## {n}. {finding['statement']}",
                "",
                f"依据类型：{basis[finding['basis']]}。",
                "",
            ]
        )
        for cite in finding["evidence"]:
            item = evidence[cite["item_id"]]
            lines.extend(
                [
                    f"来源：`{item['item_id']}` · {item['captured_at']} · {item['role']}",
                    "",
                    "> " + cite["quote"].replace("\n", "\n> "),
                    "",
                    f"原始链接：{item['source_url'] or '(无)'}",
                    "",
                ]
            )
    if result["gaps"]:
        lines.extend(["## 待补充", "", *[f"- {g}" for g in result["gaps"]], ""])
    if not result["findings"]:
        lines.extend(
            [f"本次找到 {len(evidence)} 条候选证据；尚无通过校验的模型回答。", ""]
        )
    lines.extend(
        [
            "## 请求记录",
            "",
            "```json",
            json.dumps(result["metering"], ensure_ascii=False, indent=2),
            "```",
            "",
        ]
    )
    return "\n".join(lines)
