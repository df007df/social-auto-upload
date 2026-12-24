"""打开平台专用浏览器窗口（持久 profile = 自动化固定身份，登录一次长期使用）。

用法: nohup .venv/bin/python scripts/open_platform_browser.py <xiaohongshu|bilibili|youtube|tencent|zhihu> > /tmp/<platform>_browser.log 2>&1 &
关闭方式: 直接关掉窗口，脚本自动退出。

原则（小红书 2026-12-14 验证）：
- patchright 裸奔（不加 stealth 注入、不导 channel），加料反而触发风控；
- 所有窗口（自动化+手动）都经 patchright 以同一 profile 启动，不能用 open -na 直接开；
- 登录态不做 cookie 跨指纹重放，profile 常驻即登录态。
"""
import asyncio
import sys
from pathlib import Path

from patchright.async_api import async_playwright

# 与 scripts/resident_worker.py 的 PROFILES 一一对应：平台 → (profile 目录名, 打开的首页)
PLATFORMS = {
    "xiaohongshu": ("chrome-profile-xiaohongshu", "https://creator.xiaohongshu.com/"),
    "bilibili": ("chrome-profile-bilibili", "https://member.bilibili.com/platform/home"),
    "youtube": ("chrome-profile-youtube", "https://studio.youtube.com"),
    "tencent": ("chrome-profile-tencent", "https://channels.weixin.qq.com/platform"),
    "zhihu": ("chrome-profile-zhihu", "https://www.zhihu.com/creator"),
}


async def main(platform: str) -> None:
    profile_name, start_url = PLATFORMS[platform]
    profile = Path.home() / ".social-auto-upload" / profile_name
    profile.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            str(profile),
            channel="chrome",
            headless=False,
            args=["--no-first-run", "--no-default-browser-check", "--disable-session-crashed-bubble"]
                 + ([] if platform == "youtube" else ["--no-proxy-server"]),
            viewport=None,  # 跟随窗口大小，放大窗口页面跟着渲染
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(start_url, wait_until="domcontentloaded", timeout=120000)
        print("opened:", page.url[:80], flush=True)
        while True:
            await asyncio.sleep(3)
            pages = [pg for pg in ctx.pages if not pg.is_closed()]
            if not pages:
                break
        print("all pages closed, exiting", flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in PLATFORMS:
        print(f"usage: {sys.argv[0]} <{'|'.join(PLATFORMS)}>", file=sys.stderr)
        sys.exit(2)
    asyncio.run(main(sys.argv[1]))
