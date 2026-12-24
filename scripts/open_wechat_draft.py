"""用已保存的公众号会话打开指定草稿，窗口留着给人看/手动操作。

用法:
    nohup .venv/bin/python scripts/open_wechat_draft.py > /tmp/wechat_draft.log 2>&1 &
    # 默认打开最近一次 upload-article 结果里的 editor_url；也可显式传 URL：
    .venv/bin/python scripts/open_wechat_draft.py --url "<editor_url>"

关闭方式：直接关掉浏览器窗口，脚本退出。
注意：脚本用 storage_state 起临时上下文（与 sau wechat 同一会话文件），
      不做 cookie 跨指纹复制，不会额外产生新草稿。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from patchright.async_api import async_playwright  # noqa: E402

from uploader.wechat_uploader.article import TITLE_EDITOR  # noqa: E402
from uploader.wechat_uploader.session import (  # noqa: E402
    browser_launch_kwargs,
    read_wechat_identity,
)

REPO = Path(__file__).resolve().parent.parent


def latest_editor_url() -> str:
    results = sorted((REPO / "cookies" / "wechat_results").glob("*.json"))
    for path in reversed(results):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("editor_url"):
            print(f"使用最近结果: {path.name} (status={data.get('status')})", flush=True)
            return data["editor_url"]
    raise SystemExit("cookies/wechat_results/ 里没有带 editor_url 的结果，请用 --url 指定")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="")
    parser.add_argument("--account", default="main")
    args = parser.parse_args()

    account_file = REPO / "cookies" / f"wechat_{args.account}.json"
    if not account_file.is_file():
        raise SystemExit(f"缺少会话文件: {account_file}，请先 sau wechat login --account {args.account}")
    url = args.url or latest_editor_url()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(**browser_launch_kwargs(False))
        context = await browser.new_context(storage_state=str(account_file), timezone_id="Asia/Shanghai")
        page = await context.new_page()
        try:
            await page.goto(url, wait_until="commit", timeout=60000)
        except Exception:
            await page.evaluate("u => { window.location.href = u; }", url)
        if "action=edit" in page.url:
            try:
                await page.locator(TITLE_EDITOR).first.wait_for(state="visible", timeout=240000)
                print("草稿编辑器已打开:", flush=True)
                print("  标题:", await page.locator(TITLE_EDITOR).first.inner_text(), flush=True)
                try:
                    print("  账号:", (await read_wechat_identity(page))["nickname"], flush=True)
                except Exception:
                    pass
                print("  提示：点右下角「预览」可生成手机预览二维码。", flush=True)
            except Exception as exc:
                print("⚠️ 表单未在预期时间内出现，窗口仍保留供人工查看:", str(exc)[:160], flush=True)
        else:
            print("页面已打开（非编辑页，跳过表单等待）:", page.url[:90], flush=True)
        # 窗口留着，直到所有页面被关闭
        while True:
            await asyncio.sleep(3)
            if not [pg for pg in context.pages if not pg.is_closed()]:
                break
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
