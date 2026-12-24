"""打开小红书专用浏览器窗口（持久 profile = 自动化固定身份，登录一次永久使用）。

用法: nohup .venv/bin/python scripts/open_xhs_browser.py > /tmp/xhs_browser.log 2>&1 &
关闭方式: 直接关掉窗口，脚本自动退出。
"""
import asyncio
from pathlib import Path

from patchright.async_api import async_playwright

PROFILE = Path.home() / ".social-auto-upload/chrome-profile-xiaohongshu"
START_URL = "https://creator.xiaohongshu.com/"


async def main() -> None:
    PROFILE.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            str(PROFILE),
            channel="chrome",
            headless=False,
            args=["--no-first-run", "--no-default-browser-check", "--disable-session-crashed-bubble", "--no-proxy-server"],
            viewport=None,  # 跟随窗口大小，放大窗口页面跟着渲染
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(START_URL, wait_until="domcontentloaded", timeout=120000)
        print("opened:", page.url[:80], flush=True)
        while True:
            await asyncio.sleep(3)
            pages = [pg for pg in ctx.pages if not pg.is_closed()]
            if not pages:
                break
        print("all pages closed, exiting", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
