"""youtube 的命令参数与执行逻辑。"""
from __future__ import annotations
import json
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uploader.youtube_uploader.main import YouTubeVideo, cookie_auth as youtube_cookie_auth, youtube_setup
from sau_commands.arguments import (
    SCHEDULE_FORMAT,
    add_runtime_flags,
    existing_file_path,
    parse_tags,
    resolve_account_file,
    schedule_value,
)

RESIDENT_CDP = "http://127.0.0.1:9222"
RESIDENT_JOBS = Path.home() / ".social-auto-upload" / "yt_resident_jobs"


def resident_alive() -> bool:
    try:
        with urllib.request.urlopen(RESIDENT_CDP + "/json/version", timeout=2):
            return True
    except Exception:
        return False


def run_resident_job(job: dict, timeout_s: float = 3000) -> dict:
    """投递任务给常驻 worker（scripts/yt_resident_browser.py）并等结果。"""
    RESIDENT_JOBS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%H%M%S")
    job_path = RESIDENT_JOBS / f"{stamp}_{job['action']}.job.json"
    result_path = job_path.with_suffix(".result.json")
    job_path.write_text(json.dumps(job, ensure_ascii=False))
    print(f"job submitted to resident browser: {job_path.name}")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(3)
        if result_path.exists():
            return json.loads(result_path.read_text())
    return {"done": True, "ok": False, "error": "等待常驻 worker 超时"}


def register(platform_parsers):
    """声明本平台命令、参数及合法选项。"""
    schedule_help = SCHEDULE_FORMAT.replace("%", "%%")
    youtube_parser = platform_parsers.add_parser("youtube", help="YouTube operations")
    youtube_actions = youtube_parser.add_subparsers(dest="action", required=True)

    for action_name in ("login", "check"):
        action_parser = youtube_actions.add_parser(action_name, help=f"YouTube {action_name}")
        action_parser.add_argument("--account", required=True, help="YouTube user-defined account_name")
        if action_name == "login":
            add_runtime_flags(action_parser)

    youtube_upload_video_parser = youtube_actions.add_parser("upload-video", help="Upload one video to YouTube")
    youtube_upload_video_parser.add_argument("--account", required=True, help="YouTube user-defined account_name")
    youtube_upload_video_parser.add_argument("--file", required=True, type=existing_file_path, help="Video file path")
    youtube_upload_video_parser.add_argument("--title", required=True, help="Video title (<=100 chars)")
    youtube_upload_video_parser.add_argument("--desc", default="", help="Optional video description")
    youtube_upload_video_parser.add_argument("--tags", default="", help="Comma-separated tags, such as tag1,tag2")
    youtube_upload_video_parser.add_argument("--thumbnail", type=existing_file_path, help="Optional thumbnail image path")
    youtube_upload_video_parser.add_argument("--playlist", help="Optional playlist name to add the video to (for series)")
    youtube_upload_video_parser.add_argument(
        "--visibility", default="public", choices=["public", "unlisted", "private"], help="Video visibility")
    youtube_upload_video_parser.add_argument("--schedule", type=schedule_value, help=f"Schedule time in {schedule_help}")
    add_runtime_flags(youtube_upload_video_parser)


@dataclass(slots=True)
class YouTubeVideoUploadRequest:
    account_name: str
    video_file: Path
    title: str
    description: str
    tags: list[str]
    thumbnail_file: Path | None = None
    playlist: str | None = None
    visibility: str = "public"
    schedule: datetime | int = 0
    debug: bool = True
    headless: bool = False


async def login_youtube_account(account_name: str, headless: bool = False) -> dict:
    account_file = resolve_account_file("youtube", account_name)
    return await youtube_setup(str(account_file), handle=True, return_detail=True, headless=headless)


async def check_youtube_account(account_name: str) -> bool:
    account_file = resolve_account_file("youtube", account_name)
    if resident_alive():
        result = run_resident_job({"action": "check"}, timeout_s=120)
        return bool(result.get("ok"))
    return await youtube_cookie_auth(str(account_file))


async def upload_youtube_video(request: YouTubeVideoUploadRequest) -> Path:
    account_file = resolve_account_file("youtube", request.account_name)

    # 常驻浏览器模式下：整条上传走任务通道，不在本进程开关浏览器
    if resident_alive():
        result = run_resident_job({
            "action": "upload",
            "title": request.title,
            "file": str(request.video_file),
            "desc": request.description,
            "tags": request.tags,
            "thumbnail": str(request.thumbnail_file) if request.thumbnail_file else "",
            "playlist": request.playlist,
            "visibility": request.visibility,
            "account_file": str(account_file),
        })
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "resident upload failed")
        if result.get("video_url"):
            print(f"video url: {result['video_url']}")
        return account_file

    is_ready = await youtube_setup(str(account_file), handle=False)
    if not is_ready:
        raise RuntimeError(
            f"YouTube cookie is missing or expired: {account_file}. Run `sau youtube login --account {request.account_name}` first."
        )

    app = YouTubeVideo(
        request.title,
        str(request.video_file),
        request.tags,
        str(account_file),
        description=request.description,
        thumbnail_path=str(request.thumbnail_file) if request.thumbnail_file else None,
        playlist=request.playlist,
        visibility=request.visibility,
        debug=request.debug,
        headless=request.headless,
    )
    if request.schedule:
        raise RuntimeError("YouTube 定时发布暂未实现，请用立即发布")
    await app.main()
    return account_file


async def run(args):
    """执行本平台命令；发布结果由平台实现核验。"""
    if args.action == "login":
        result = await login_youtube_account(args.account, headless=args.headless)
        if not result["success"]:
            raise RuntimeError(result["message"])
        print(f"YouTube login flow completed: {result['account_file']}")
        return 0

    if args.action == "check":
        is_valid = await check_youtube_account(args.account)
        print("valid" if is_valid else "invalid")
        return 0 if is_valid else 1

    if args.action == "upload-video":
        request = YouTubeVideoUploadRequest(
            account_name=args.account,
            video_file=args.file,
            title=args.title,
            description=args.desc,
            tags=parse_tags(args.tags),
            thumbnail_file=args.thumbnail,
            playlist=args.playlist,
            visibility=args.visibility,
            schedule=args.schedule or 0,
            debug=args.debug,
            headless=args.headless,
        )
        await upload_youtube_video(request)
        print(f"YouTube video upload submitted: {request.video_file}")
        return 0

    raise RuntimeError(f"Unsupported YouTube action: {args.action}")
