#!/usr/bin/env python3
"""Browser acceptance for the console; uses disposable DB/raw and an owned server.

Run with a Python containing playwright 1.58 (optional [browser] extra).
The server runs using the repository's .venv. Nothing writes to the user library.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def _seed_disposable_markdown(md_root: Path) -> None:
    chapter = md_root / "books/compiler/ch01.md"
    chapter.parent.mkdir(parents=True, exist_ok=True)
    chapter.write_text(
        """---
title: "编译器三段式架构"
status: "needs-review"
curated_date: 2026-08-15
sources:
  - url: https://example.com/compiler-guide
---

# 第1章 概览

引言内容。

## 1.1 中间表示与索引优化

核心结论：LLVM IR 解耦前端与后端，支持元数据索引优化。<img src=x onerror=window.__xss=1>

## 1.2 代码生成

后端指令选择与调度。

> 寄存器分配

- **选择**指令
- 生成 `IR`，参见[笔记](../note.md)

| 阶段 | 作者 | 审阅状态 | 结果 |
| --- | --- | --- | --- |
| 前端 | 编译器小组 | 已审阅 | 语法树 |

````text
## 围栏中的标题
```
````

~~~
compiler_stage_compiler_stage_compiler_stage_compiler_stage_compiler_stage_compiler_stage_compiler_stage_compiler_stage_
~~~

![图片](https://example.com/remote.png)
""",
        encoding="utf-8",
    )
    note = md_root / "research/iceberg/amt.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(
        "# Iceberg 元数据树\n\n## 摘要\n\n元数据树等于索引。\n",
        encoding="utf-8",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="evidplane-browser-") as tmp:
        md_root = Path(tmp) / "synthetic-kb"
        _seed_disposable_markdown(md_root)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        sources_file = Path(tmp) / "markdown-roots.conf"
        sources_file.write_text(f"kb={md_root}\n", encoding="utf-8")
        env = os.environ.copy()
        env.pop("EVIDPLANE_MD_ROOTS", None)
        env.update(
            EVIDPLANE_DB=f"{tmp}/test.db",
            EVIDPLANE_RAW_ROOT=f"{tmp}/raw",
            EVIDPLANE_RAW_BACKEND="local",
            EVIDPLANE_MD_ROOTS_FILE=str(sources_file),
        )
        for name in ("NOTION_TOKEN", "NOTION_DATABASE_ID", "NOTION_PAGE_IDS"):
            env.pop(name, None)
        url = f"http://127.0.0.1:{port}"
        with open(f"{tmp}/server.log", "w") as log:
            process = subprocess.Popen(
                [
                    str(ROOT / ".venv/bin/python"),
                    "-m",
                    "console.server",
                    "--port",
                    str(port),
                ],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=log,
            )
        try:
            for _ in range(80):
                try:
                    with urlopen(url + "/api/health", timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    if process.poll() is not None:
                        raise RuntimeError(Path(f"{tmp}/server.log").read_text())
                    time.sleep(0.1)
            else:
                raise RuntimeError("Browser test server did not become ready")
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1440, "height": 1050})
                errors = []
                external = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on(
                    "request",
                    lambda request: (
                        external.append(request.url)
                        if not request.url.startswith(url)
                        else None
                    ),
                )
                page.goto(url, wait_until="networkidle")
                page.get_by_text("从第一条证据开始").wait_for()
                assert page.locator("#stat-total").inner_text() == "0"

                # 1) Sync local Markdown directory
                page.locator('nav a[data-view="sources"]').click()
                page.locator("#local-md-setup summary").click()
                with page.expect_download() as download:
                    page.get_by_role("link", name="下载示例配置文件").click()
                assert download.value.suggested_filename == "markdown-roots.conf"
                assert "notes=/path/to/notes" in download.value.path().read_text()
                extra_root = Path(tmp) / "research notes"
                extra_root.mkdir()
                sources_file.write_text(f"kb={md_root}\nresearch={extra_root}\n")
                page.get_by_role("button", name="刷新目录").click()
                expect(page.locator("#local-md-roots")).to_contain_text("research")
                expect(page.locator("#local-md-state")).to_contain_text("2 个目录")
                page.locator("#sync-local-md").click()
                page.locator("#view-library").wait_for(state="visible")
                expect(page.locator("#search-summary")).to_have_text("共 2 条证据")

                # 2) CJK search + collection filter + section TOC detail + inert HTML
                page.locator("#search-query").fill("索引")
                options = page.locator("#search-form summary")
                expect(page.locator("#search-collection")).to_be_hidden()
                options.click()
                page.locator("#search-collection").select_option("books/compiler")
                options.click()
                expect(options).to_contain_text("books/compiler")
                page.get_by_role("button", name="搜索", exact=True).click()
                expect(page.locator("#search-summary")).to_have_text("共 1 条证据")
                page.locator("#library-items .evidence-row").click()
                page.locator("#detail-dialog").wait_for(state="visible")
                page.locator(".detail-toc").wait_for(state="visible")
                assert "LLVM IR" in page.locator(".detail-body").inner_text()
                assert page.locator(".detail-body img").count() == 0
                body = page.locator(".detail-body")
                expect(body.locator("tbody td").last).to_have_text("语法树")
                expect(body.locator("li strong")).to_have_text("选择")
                expect(body.locator("li code:visible")).to_have_text("IR")
                expect(body.locator("blockquote")).to_have_text("寄存器分配")
                expect(body.locator("pre code").first).to_have_text("## 围栏中的标题\n```")
                path_button = body.get_by_role("button", name="笔记，查看引用路径")
                expect(body.locator(".link-path")).to_be_hidden()
                path_button.click()
                expect(body.locator(".link-path")).to_have_text("../note.md")
                path_button.click()
                expect(page.locator(".toc-link")).to_have_count(3)
                page.set_viewport_size({"width": 390, "height": 844})
                assert body.locator("pre").last.evaluate("el => el.scrollWidth > el.clientWidth")
                assert page.locator("#detail-dialog").evaluate(
                    "el => el.scrollWidth <= el.clientWidth"
                )
                table = body.locator(".table-scroll")
                expect(body.locator(".table-hint")).to_be_visible()
                assert table.evaluate("el => { el.scrollLeft = el.scrollWidth; return el.scrollLeft > 0 }")
                dialog = page.locator("#detail-dialog")
                dialog.evaluate("el => el.scrollTop = el.scrollHeight")
                toc = dialog.locator(".detail-toc summary")
                expect(toc).to_be_in_viewport()
                toc.click()
                dialog.get_by_role("button", name="1.2 代码生成").click()
                expect(body.get_by_role("heading", name="1.2 代码生成")).to_be_in_viewport()
                page.set_viewport_size({"width": 1440, "height": 1050})
                assert page.evaluate("window.__xss || null") is None
                page.keyboard.press("Escape")

                # 3) Topic + all-time pack + citation roundtrip
                with page.expect_response(lambda r: "/api/pack?" in r.url) as response:
                    page.locator("#use-search-pack").click()
                expect(page.locator("#pack-query")).to_have_value("索引")
                expect(page.locator("#pack-collection")).to_have_value("books/compiler")
                expect(page.locator("#pack-days")).to_have_value("all")
                page.locator("#pack-text").wait_for(state="visible")
                assert "LLVM IR" in page.locator("#pack-text").inner_text()
                expect(page.locator("#pack-range")).to_contain_text("books/compiler")
                page.locator("#pack-original summary").click()
                original = page.locator("#pack-original pre").text_content()
                assert original == response.value.json()["text"]
                page.context.grant_permissions(["clipboard-read", "clipboard-write"])
                page.locator("#copy-pack").click()
                assert page.evaluate("navigator.clipboard.readText()") == original
                page.locator("#pack-original summary").click()
                page.locator(".citation-button").first.click()
                page.locator("#detail-dialog").wait_for(state="visible")
                expect(page.locator(".cited-section")).to_contain_text("LLVM IR")
                expect(page.get_by_role("link", name="外部参考")).to_have_attribute(
                    "href", "https://example.com/compiler-guide"
                )
                expect(page.locator("#close-detail")).to_have_text("返回 Pack")
                page.go_back()
                expect(page.locator("#detail-dialog")).to_be_hidden()
                expect(page.locator(".citation-button").first).to_be_focused()
                expect(page.locator("#pack-query")).to_have_value("索引")
                page.go_forward()
                expect(page.locator(".cited-section")).to_contain_text("LLVM IR")
                page.locator("#close-detail").click()
                expect(page.locator(".citation-button").first).to_be_focused()

                # The standalone Pack form remains editable after transfer.
                page.locator("#pack-query").fill("LLVM IR 索引")
                page.locator("#generate-pack").click()
                expect(page.locator("#pack-meta")).to_contain_text("LLVM IR 索引")
                expect(page.locator("#pack-text")).to_contain_text("LLVM IR")

                # 4) Manual note + JSON file + explicit demo
                page.locator('nav a[data-view="sources"]').click()
                page.locator('[data-tab="text"]').click()
                page.locator("#note-title").fill("项目进展与下一步")
                page.locator("#note-text").fill(
                    "Milestone: 完成单机工作台。<img src=x onerror=window.__xss=2>"
                )
                page.locator("#note-url").fill("https://example.com/project")
                page.get_by_role("button", name="保存到证据库").click()
                page.locator("#view-library").wait_for(state="visible")
                page.locator('nav a[data-view="sources"]').click()
                page.locator('[data-tab="file"]').click()
                page.locator("#import-file").set_input_files(
                    str(ROOT / "connectors/calendar/demo_pull.json")
                )
                page.get_by_role("button", name="导入文件", exact=False).click()
                page.locator("#view-library").wait_for(state="visible")
                page.locator('nav a[data-view="sources"]').click()
                page.locator("#import-demo").click()
                page.locator("#view-library").wait_for(state="visible")
                page.locator('nav a[data-view="overview"]').click()
                page.locator("#demo-note").wait_for(state="visible")
                assert not page.evaluate(
                    "document.documentElement.scrollWidth > innerWidth"
                )
                if args.screenshots:
                    args.screenshots.mkdir(parents=True, exist_ok=True)
                    page.screenshot(
                        path=str(args.screenshots / "console-desktop.png"),
                        full_page=True,
                    )
                page.set_viewport_size({"width": 390, "height": 844})
                for view in ("overview", "library", "pack", "sources"):
                    page.locator(f'nav a[data-view="{view}"]').click()
                    page.locator(f"#view-{view}").wait_for(state="visible")
                    assert not page.evaluate(
                        "document.documentElement.scrollWidth > innerWidth"
                    ), view
                if args.screenshots:
                    page.screenshot(
                        path=str(args.screenshots / "console-mobile.png"),
                        full_page=True,
                    )
                for index in range(32):
                    (md_root / f"paging-{index}.md").write_text(
                        f"# Paging {index:02d}\n\nPagingFixture", encoding="utf-8"
                    )
                page.locator('[data-tab="local-md"]').click()
                page.locator("#sync-local-md").click()
                page.locator("#view-library").wait_for(state="visible")
                page.locator('nav a[data-view="overview"]').click()
                page.locator("#home-query").fill("PagingFixture")
                page.locator("#home-search").get_by_role("button").click()
                expect(page.locator("#page-label")).to_have_text("1–30 / 32")
                page.locator("#next-page").click()
                expect(page.locator("#page-label")).to_have_text("31–32 / 32")
                expect(page.locator("#library-items .evidence-row")).to_have_count(2)
                page.locator("#prev-page").click()
                expect(page.locator("#page-label")).to_have_text("1–30 / 32")
                assert not errors, errors
                assert not external, external
                saved_total = page.request.get(url + "/api/status").json()["total"]
                process.terminate()
                process.wait(timeout=10)
                with open(f"{tmp}/server.log", "a") as log:
                    process = subprocess.Popen(
                        [
                            str(ROOT / ".venv/bin/python"),
                            "-m",
                            "console.server",
                            "--port",
                            str(port),
                        ],
                        cwd=ROOT,
                        env=env,
                        stdout=log,
                        stderr=log,
                    )
                for _ in range(80):
                    try:
                        with urlopen(url + "/api/health", timeout=1):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Restarted server did not become ready")
                page.reload(wait_until="networkidle")
                assert (
                    page.request.get(url + "/api/status").json()["total"] == saved_total
                )
                browser.close()
                print(
                    json.dumps(
                        {
                            "result": "BROWSER SMOKE OK",
                            "checks": [
                                "empty state",
                                "local markdown sync",
                                "CJK search + collection filter",
                                "detail section TOC + inert HTML",
                                "topic all-time pack + cite roundtrip",
                                "manual import",
                                "file import",
                                "explicit demo",
                                "mobile four views",
                                "overview search and paged results",
                                "no external requests",
                                "no JS errors",
                                "process restart preserves evidence",
                            ],
                        },
                        ensure_ascii=False,
                    )
                )
        finally:
            process.terminate()
            process.wait(timeout=10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
