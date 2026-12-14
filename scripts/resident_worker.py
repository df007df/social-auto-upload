"""social-auto-upload 统一常驻 worker（一个进程，按站点惰性开窗保温）。

平台与策略：
- youtube  : profile chrome-profile-youtube（需代理，登录态已就位）
- tencent  : profile chrome-profile-tencent（视频号，国内直连，微信扫码登录）
- zhihu    : profile chrome-profile-zhihu（知乎，国内直连，网页登录）
- bilibili : 不开窗口（biliup 纯 API，账号文件 cookies/bilibili_<name>.json）
- xiaohongshu : 不在此 worker（主人已用 xiaohongshu-mcp 对接）

任务通道: ~/.social-auto-upload/worker_jobs/<stamp>_<platform>_<action>.job.json
          → 同名 .result.json（{"done":true,"ok":...,"error":...,...}）
存活探针: ~/.social-auto-upload/worker.pid（进程退出时删除）

用法: nohup .venv/bin/python scripts/resident_worker.py > /tmp/sau_worker.log 2>&1 &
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
from uploader.tencent_uploader.main import (  # noqa: E402
    TencentVideo, _is_tencent_login_completed, cookie_auth as tencent_cookie_check,
)
from uploader.youtube_uploader.main import (  # noqa: E402
    YouTubeVideo, _probe_context,
)
from uploader.zhihu_uploader.constants import ZHIHU_CREATOR_URL  # noqa: E402
from uploader.zhihu_uploader.session import (  # noqa: E402
    PROFILE_IMAGE, read_zhihu_identity,
)
from uploader.zhihu_uploader.video import ZhihuVideo  # noqa: E402

HOME = Path.home() / ".social-auto-upload"
JOBS = HOME / "worker_jobs"
PID_FILE = HOME / "worker.pid"
PROFILES = {p: HOME / f"chrome-profile-{p}" for p in ("youtube", "tencent", "zhihu")}
TENCENT_LOGIN_URL = "https://channels.weixin.qq.com"
TENCENT_UPLOAD_URL = "https://channels.weixin.qq.com/platform/post/create"


async def _make_context(p, playwright, headless=False):
    """按平台 profile 启动持久化 Chrome。youtube 走代理；国内站彻底绕过系统代理（--no-proxy-server），
    不进 clash 链路（实测经 clash 反而慢/挂）。"""
    profile = PROFILES[p]
    profile.mkdir(parents=True, exist_ok=True)
    args = ["--no-first-run", "--no-default-browser-check",
            "--disable-session-crashed-bubble"]
    if p != "youtube":
        args.append("--no-proxy-server")
    return await playwright.chromium.launch_persistent_context(
        str(profile),
        channel="chrome",
        headless=headless,
        proxy={"server": YT_PROXY} if (YT_PROXY and p == "youtube") else None,
        args=args,
        viewport=None,
    )


async def get_context(playwright, contexts: dict, p: str, headless: bool = False):
    """拿平台浏览器实例；缓存的实例已死（窗口被关/进程被杀）时自动重建。"""
    ctx = contexts.get(p)
    if ctx is not None:
        try:
            _ = ctx.pages  # 已关闭的 context 访问属性会抛错
            return ctx
        except Exception:
            contexts.pop(p, None)
    ctx = await _make_context(p, playwright, headless=headless)
    contexts[p] = ctx
    return ctx


async def _dispatch(playwright, contexts: dict, job: dict, platform, action, result) -> None:
    if platform == "youtube":
        await _youtube(playwright, contexts, job, action, result)
    elif platform == "tencent":
        await _tencent(playwright, contexts, job, action, result)
    elif platform == "zhihu":
        await _zhihu(playwright, contexts, job, action, result)
    else:
        result["error"] = f"unknown platform: {platform}"


async def handle_job(playwright, contexts: dict, job_path: Path) -> None:
    job = json.loads(job_path.read_text())
    platform = job.get("platform")
    action = job.get("action")
    result_path = job_path.with_suffix(".result.json")
    result = {"done": True, "ok": False}
    try:
        await asyncio.wait_for(
            _dispatch(playwright, contexts, job, platform, action, result),
            timeout=job.get("job_timeout_s", 2400),  # 兕底防卡死；登录类自带长等待
        )
    except asyncio.TimeoutError:
        result["error"] = "任务处理超时（40 分钟兕底），下次运行再试"
    except Exception as exc:  # 任务失败不拖垮 worker
        result["error"] = str(exc)[:800]
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print("job done:", result_path.name, "ok:", result.get("ok"),
          str(result.get("error", ""))[:120], flush=True)
    job_path.unlink(missing_ok=True)


# ---------------- youtube ----------------

async def _youtube(playwright, contexts, job, action, result):
    if action == "check":
        if "youtube" in contexts:
            try:
                result["ok"] = bool(await _probe_context(contexts["youtube"]))
                return
            except Exception:
                contexts.pop("youtube", None)  # 缓存实例已死，下面用一次性 headless 重验
        # 一次性 headless context（不缓存，留给后续 upload 开 headed 实例）
        context = await _make_context("youtube", playwright, headless=True)
        try:
            result["ok"] = bool(await _probe_context(context))
        finally:
            await context.close()
        return
    if action == "upload":
        context = await get_context(playwright, contexts, "youtube")
        app = YouTubeVideo(
            job["title"], job["file"], job.get("tags", []), job.get("account_file", ""),
            description=job.get("desc", ""),
            thumbnail_path=job.get("thumbnail") or None,
            playlist=job.get("playlist"),
            visibility=job.get("visibility", "public"),
            debug=True, headless=False,
        )
        video_url = await app.upload(None, context=contexts["youtube"])
        result["ok"] = True
        result["video_url"] = video_url
        return
    result["error"] = f"unknown youtube action: {action}"


# ---------------- tencent（视频号） ----------------

async def _tencent(playwright, contexts, job, action, result):
    account_file = job.get("account_file", "")
    if action == "login":
        context = await get_context(playwright, contexts, "tencent")
        page = context.pages[0] if context.pages else await context.new_page()
        try:
            await page.goto(TENCENT_LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            # 首屏慢/超时不致命：轮询环节自己会等登录完成
            try:
                await page.goto(TENCENT_LOGIN_URL, wait_until="commit", timeout=120000)
            except Exception as exc:
                result["error"] = f"打开视频号登录页失败: {str(exc)[:200]}"
                return
        # 等主人扫码：完成 = 上传页可达且无扫码 iframe，最长 15 分钟
        for _ in range(300):
            await asyncio.sleep(3)
            if "/platform" in page.url:
                qr = any("open.weixin.qq.com/connect/qrconnect" in f.url for f in page.frames)
                if not qr and await _is_tencent_login_completed(page):
                    break
        await context.storage_state(path=account_file)
        ok = "/platform" in page.url
        result["ok"] = ok
        result["url"] = page.url
        if not ok:
            result["error"] = "等待扫码超时（15 分钟），下次运行再试"
        return
    if action == "check":
        context = await get_context(playwright, contexts, "tencent", headless=True)
        page = await context.new_page()
        try:
            await page.goto(TENCENT_UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
            redirected = False
            try:
                await page.wait_for_url("**/login.html**", timeout=8000)
                redirected = True
            except Exception:
                pass
            qr = any("open.weixin.qq.com/connect/qrconnect" in f.url for f in page.frames)
            result["ok"] = not redirected and not qr
        finally:
            await page.close()
        return
    if action == "upload":
        context = await get_context(playwright, contexts, "tencent")
        publish_date = job.get("publish_date", 0)
        if isinstance(publish_date, str) and publish_date:
            from datetime import datetime
            publish_date = datetime.fromisoformat(publish_date)
        app = TencentVideo(
            title=job["title"], file_path=job["file"], tags=job.get("tags", []),
            publish_date=publish_date, account_file=job.get("account_file", ""),
            category=job.get("category"), is_draft=job.get("draft", False),
            desc=job.get("desc", ""),
            thumbnail_path=job.get("thumbnail") or None,
            thumbnail_landscape_path=job.get("thumbnail_landscape") or None,
            thumbnail_portrait_path=job.get("thumbnail_portrait") or None,
            short_title=job.get("short_title"),
            collection_name=job.get("collection"),
            debug=True, headless=False,
        )
        await app.upload(None, context=contexts["tencent"])
        result["ok"] = True
        return
    result["error"] = f"unknown tencent action: {action}"


# ---------------- zhihu（知乎） ----------------

async def _zhihu(playwright, contexts, job, action, result):
    account_file = Path(job.get("account_file", ""))
    identity_file = account_file.with_suffix(".identity.json")
    if action == "login":
        context = await get_context(playwright, contexts, "zhihu")
        page = context.pages[0] if context.pages else await context.new_page()
        try:
            await page.goto(ZHIHU_CREATOR_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception:
            # 冷 profile 上 zhihu 的 domcontentloaded 会超时，降级 commit；
            # 登录与否由下面的 PROFILE_IMAGE 轮询判断，不依赖页面加载完成标志
            try:
                await page.goto(ZHIHU_CREATOR_URL, wait_until="commit", timeout=60000)
            except Exception as exc:
                result["error"] = f"打开知乎登录页失败: {str(exc)[:200]}"
                return
        # 等主人在窗口里完成登录（账号密码/验证码），默认 15 分钟，可用 login_timeout_ms 调
        try:
            await page.locator(PROFILE_IMAGE).first.wait_for(
                state="visible", timeout=job.get("login_timeout_ms", 900_000))
        except Exception:
            result["error"] = "等待知乎登录超时（15 分钟），下次运行再试"
            return
        identity = await read_zhihu_identity(page)
        account_file.parent.mkdir(parents=True, exist_ok=True)
        await context.storage_state(path=str(account_file))
        identity_file.write_text(json.dumps(identity, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        result["ok"] = True
        result["identity"] = identity
        return
    if action == "check":
        context = await get_context(playwright, contexts, "zhihu", headless=True)
        page = await context.new_page()
        try:
            await page.goto(ZHIHU_CREATOR_URL, wait_until="domcontentloaded", timeout=60000)
            path = page.url.split("zhihu.com")[-1]
            if path.startswith(("/signin", "/account/unlogin")):
                result["ok"] = False
                return
            identity_file_json = json.loads(identity_file.read_text()) if identity_file.exists() else {}
            actual = await read_zhihu_identity(page)
            result["ok"] = (identity_file_json.get("name") == actual.get("name"))
            if not result["ok"]:
                result["error"] = "知乎页头身份与本地绑定不一致"
        finally:
            await page.close()
        return
    if action == "upload":
        context = await get_context(playwright, contexts, "zhihu")
        app = ZhihuVideo(
            title=job["title"], file_path=job["file"], account_file=account_file,
            description=job.get("desc", ""), category=job.get("category"),
            topics=job.get("topics", []), video_mark=job.get("video_mark"),
            originality=job.get("originality"), schedule=None,
            show_options=job.get("show_options", False),
            headless=False, debug=True, prepare_only=job.get("prepare_only", False),
            upload_timeout=job.get("upload_timeout", 1200),
        )
        upload_result = await app.main(context=contexts["zhihu"])
        result["ok"] = bool(upload_result.get("success"))
        result["video_url"] = upload_result.get("url", "")
        result["status"] = upload_result.get("status")
        if not result["ok"]:
            result["error"] = upload_result.get("error", upload_result.get("status"))
        return
    result["error"] = f"unknown zhihu action: {action}"


def write_pid() -> None:
    PID_FILE.write_text(str(subprocess.os.getpid()))


async def main() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    JOBS.mkdir(parents=True, exist_ok=True)
    write_pid()
    contexts: dict = {}
    print("resident worker up (platforms:", ", ".join(PROFILES), ")", flush=True)
    try:
        async with async_playwright() as p:
            while True:
                try:
                    for job_path in sorted(JOBS.glob("*.job.json")):
                        await handle_job(p, contexts, job_path)
                except Exception as exc:
                    print("loop error (kept resident):", str(exc)[:200], flush=True)
                await asyncio.sleep(2)
    finally:
        PID_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    asyncio.run(main())
