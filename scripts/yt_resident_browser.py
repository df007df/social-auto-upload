"""YouTube 常驻浏览器 worker（xiaohongshu-mcp 模式）：进程内拥有浏览器与自动化，
CLI 通过任务文件目录 ~/.social-auto-upload/yt_resident_jobs/ 投递 check/upload，
结果写回 *.result.json。不跨进程 CDP attach（patchright attach 会崩）。

用法: nohup .venv/bin/python scripts/yt_resident_browser.py > /tmp/yt_resident.log 2>&1 &
关闭方式: 直接关掉窗口，脚本自动退出。
"""
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from patchright.async_api import async_playwright  # noqa: E402
from conf import YT_PROXY  # noqa: E402
from uploader.youtube_uploader.main import YouTubeVideo, _probe_context  # noqa: E402

HOME = Path.home() / ".social-auto-upload"
PROFILE = HOME / "chrome-profile-youtube"
JOBS = HOME / "yt_resident_jobs"
START_URL = "https://studio.youtube.com"


def kill_stale() -> None:
    out = subprocess.run(["pgrep", "-f", str(PROFILE)], capture_output=True, text=True).stdout.split()
    for pid in out:
        subprocess.run(["kill", "-9", pid], capture_output=True)
    if out:
        print(f"killed {len(out)} stale process(es)")
        time.sleep(1)


async def handle_job(context, job_path: Path) -> None:
    result = {"done": True, "ok": False}
    out_path = job_path.with_suffix(".result.json")
    try:
        job = json.loads(job_path.read_text())
        action = job.get("action")
        if action == "check":
            result["ok"] = await _probe_context(context)
        elif action == "upload":
            app = YouTubeVideo(
                job["title"], job["file"], job.get("tags", []), job.get("account_file", ""),
                description=job.get("desc", ""),
                thumbnail_path=job.get("thumbnail") or None,
                playlist=job.get("playlist"),
                visibility=job.get("visibility", "public"),
                debug=True, headless=False,
            )
            video_url = await app.upload(None, context=context)  # playwright 参数仅在冷启动分支用到
            result["ok"] = True
            result["video_url"] = video_url
        else:
            result["error"] = f"unknown action: {action}"
    except Exception as exc:  # 任务失败不拖垮常驻进程
        result["error"] = str(exc)[:800]
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print("job done:", out_path.name, "ok:", result.get("ok"), result.get("error", ""), flush=True)
    job_path.unlink(missing_ok=True)


async def main() -> None:
    kill_stale()
    PROFILE.mkdir(parents=True, exist_ok=True)
    JOBS.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            str(PROFILE),
            channel="chrome",
            headless=False,
            proxy={"server": YT_PROXY} if YT_PROXY else None,  # request 探针必须走代理
            args=[
                "--no-first-run", "--no-default-browser-check",
                "--disable-session-crashed-bubble",
                "--remote-debugging-port=9222",  # 存活探针（resident_alive 检测用）
            ],
            viewport=None,
        )
        page = context.pages[0] if context.pages else await context.new_page()
        try:
            await page.goto(START_URL, wait_until="domcontentloaded", timeout=120000)
        except Exception as exc:
            print("start page nav failed (kept resident):", str(exc)[:120], flush=True)
        print("resident worker up, profile:", PROFILE, flush=True)
        while True:
            try:
                jobs = sorted(JOBS.glob("*.job.json"))
                for job_path in jobs:
                    await handle_job(context, job_path)
                pages = [pg for pg in context.pages if not pg.is_closed()]
                if not pages:
                    break
            except Exception as exc:
                print("loop error (kept resident):", str(exc)[:200], flush=True)
            await asyncio.sleep(2)
    print("all pages closed, exiting", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
