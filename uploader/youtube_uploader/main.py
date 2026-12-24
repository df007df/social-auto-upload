# -*- coding: utf-8 -*-
"""YouTube uploader (browser automation via YouTube Studio).

Unlike the other platforms here, YouTube also offers an official Data API. We deliberately
use browser automation instead, because videos uploaded through an *unaudited* API project
are force-locked to private and cannot be made public without passing Google's compliance
audit (which is impractical for personal/single-channel use). Browser automation has no such
restriction and can publish public videos right away, and it matches the cookie-based pattern
used by every other uploader in this project.

Login is interactive (Google account, no QR code): the browser opens, the user signs in, and
the storage_state is saved. Reuse it afterwards for fully unattended uploads.
"""
import asyncio
import subprocess
import time
import urllib.request
from pathlib import Path

from patchright.async_api import Page, Playwright, async_playwright

from conf import DEBUG_MODE
from uploader.base_video import BaseVideoUploader
from utils.log import youtube_logger

# 专用 profile = 自动化固定身份：原生登录一次长期使用，不做 cookie 跨指纹重放
# （小红书已验证：重放到新指纹会触发会话-设备绑定风控，profile 常驻才能长期用）。
PROFILE = Path.home() / ".social-auto-upload" / "chrome-profile-youtube"
CDP_URL = "http://127.0.0.1:9222"  # 常驻浏览器调试端口（scripts/yt_resident_browser.py）

try:
    # 国内直连 youtube.com 会超时，且 patchright 启的 chromium 不吃系统代理。
    # 在 conf.py 设 YT_PROXY = "http://127.0.0.1:7890"（本地代理端口）即可；不设则不走代理。
    from conf import YT_PROXY
except Exception:
    YT_PROXY = None

STUDIO_URL = "https://studio.youtube.com"
UPLOAD_URL = "https://www.youtube.com/upload"
VISIBILITY = {"public": "PUBLIC", "unlisted": "UNLISTED", "private": "PRIVATE"}


def _msg(emoji: str, text: str) -> str:
    return f"{emoji} {text}"


def _build_login_result(success, status, message, account_file, current_url=""):
    return {
        "success": success,
        "status": status,
        "message": message,
        "account_file": str(account_file),
        "current_url": current_url,
    }


def _kill_stale_profile_processes() -> None:
    """只杀挂着本 profile user-data-dir 的残留 Chrome，不碰主人自己的窗口。
    （小红书踩实：上一个没退干净时 launch_persistent_context 会卡 profile 锁。）"""
    try:
        out = subprocess.run(
            ["pgrep", "-f", str(PROFILE)], capture_output=True, text=True,
        ).stdout.split()
        for pid in out:
            subprocess.run(["kill", "-9", pid], capture_output=True)
        if out:
            youtube_logger.warning(_msg("🔪", f"清理残留 profile 进程: {len(out)} 个"))
            import time; time.sleep(1)
    except Exception:
        pass


async def _launch_profile(playwright: Playwright, headless: bool = False):
    """以专用 profile 启动 Chrome（patchright 裸奔，不加 stealth 注入脚本）。"""
    _kill_stale_profile_processes()
    PROFILE.mkdir(parents=True, exist_ok=True)
    return await playwright.chromium.launch_persistent_context(
        str(PROFILE),
        channel="chrome",
        headless=headless,
        proxy={"server": YT_PROXY} if YT_PROXY else None,
        args=["--no-first-run", "--no-default-browser-check", "--disable-session-crashed-bubble"],
        viewport=None,
    )


def _cdp_alive() -> bool:
    try:
        with urllib.request.urlopen(CDP_URL + "/json/version", timeout=2):
            return True
    except Exception:
        return False


async def _acquire_context(playwright: Playwright, headless: bool = False):
    """冷启动专用 profile。返回 (context, 用完是否要关)。"""
    if _cdp_alive():
        raise RuntimeError(
            "常驻浏览器在 :9222，冷启动会与它争 profile 锁；"
            "请先关掉常驻窗口，或走 yt_resident_jobs 任务通道")
    context = await _launch_profile(playwright, headless=headless)
    return context, True


async def _release_context(context, should_close: bool, page=None) -> None:
    if should_close:
        await context.close()
    elif page is not None:
        # 常驻浏览器只关自己开的任务页；唯一页面时不关（避免把窗口带崩）
        try:
            if len(context.pages) > 1:
                await page.close()
        except Exception:
            pass


async def _probe_context(context) -> bool:
    """在给定 context 上做登录态探针：SAPISID cookie + feed/you 服务端重定向。"""
    cookies = {c["name"] for c in await context.cookies("https://studio.youtube.com")}
    if "SAPISID" not in cookies and "__Secure-1PAPISID" not in cookies:
        return False
    response = await context.request.get(
        "https://www.youtube.com/feed/you", max_redirects=5)
    final_url = response.url
    if "accounts.google.com" in final_url or "/signin" in final_url.lower():
        return False
    return response.ok


async def cookie_auth(account_file) -> bool:
    """登录态是否仍有效（headless，不开窗）：
    1) profile 里必须有 SAPISID 授权 cookie；
    2) 服务端探针：登录失效时 youtube.com/feed/you 会 302 到 accounts.google.com。
    不依赖 Studio SPA 的 /channel/ 跳转（headless 下它根本不跳）。"""
    async with async_playwright() as playwright:
        context, should_close = await _acquire_context(playwright, headless=True)
        try:
            return await _probe_context(context)
        except Exception:
            return False
        finally:
            await _release_context(context, should_close)


async def youtube_cookie_gen(account_file, headless: bool = False):
    """交互式登录：以专用 profile 开浏览器让用户登录 Google/YouTube，登录进频道页即完成。"""
    async with async_playwright() as playwright:
        # 登录必须显形，让用户输账号密码/二步验证（常驻窗口优先复用）
        context, should_close = await _acquire_context(playwright, headless=False)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(STUDIO_URL, wait_until="domcontentloaded", timeout=120000)
        youtube_logger.info(_msg("🔐", "请在弹出的浏览器里登录 Google / YouTube 账号（专用 profile，登录一次长期有效）"))
        ok = False
        for _ in range(600):  # 最多等 10 分钟
            if "/channel/" in page.url:
                await page.wait_for_timeout(2000)  # 让 cookie 落定
                ok = True
                break
            await asyncio.sleep(1)
        if ok:
            # storage_state 只作存在标记/备份，运行时一律走 profile，不重放
            try:
                await context.storage_state(path=account_file)
            except Exception:
                pass
            youtube_logger.success(_msg("✅", f"YouTube 登录态已保存在专用 profile: {PROFILE}"))
        else:
            youtube_logger.error(_msg("😵", "等待登录超时，未保存登录态"))
        await _release_context(context, should_close)
        return _build_login_result(ok, "logged_in" if ok else "timeout",
                                   "登录成功" if ok else "登录超时", account_file, page.url)


async def youtube_setup(account_file, handle: bool = False, return_detail: bool = False, headless: bool = False):
    """校验登录态，失效且 handle=True 时拉起交互式登录。登录态以专用 profile 为准。"""
    if not await cookie_auth(account_file):
        if not handle:
            result = _build_login_result(False, "cookie_invalid", "登录态不存在或已失效", account_file)
            return result if return_detail else False
        youtube_logger.info(_msg("🥹", "YouTube 登录态不存在或失效，准备打开浏览器登录"))
        result = await youtube_cookie_gen(account_file, headless=headless)
        return result if return_detail else result["success"]
    result = _build_login_result(True, "cookie_valid", "登录态有效", account_file)
    return result if return_detail else True


async def _dismiss_autocomplete(page: Page):
    """关掉 # 话题 / @ 提及 自动补全下拉浮层（会挡住后续“继续/发布”按钮）。

    先 blur 失焦；若浮层仍可见再补一次 Escape——仅在检测到浮层时才按，
    避免在没有浮层时误关掉整个上传对话框。"""
    try:
        await page.evaluate("() => { const a = document.activeElement; if (a && a.blur) a.blur(); }")
    except Exception:
        pass
    try:
        dropdown = page.locator("tp-yt-iron-dropdown:visible")
        if await dropdown.count() > 0:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(200)
    except Exception:
        pass


async def _open_upload_dialog(page: Page) -> bool:
    """在已加载的 Studio 页上打开上传对话框（走 SPA 内点击，不再整页冷加载）。
    成功返回 True。"""
    if await page.locator("ytcp-uploader-dialog").count():
        return True
    for sel in ("#create-button", "ytcp-button#create-button",
                "ytcp-text-dropdown-trigger:has-text('创建')", "ytcp-button:has-text('创建')",
                "ytcp-text-dropdown-trigger:has-text('Create')"):
        if await _click_if_present(page, sel, 4000):
            break
    await page.wait_for_timeout(1500)
    for sel in ("tp-yt-paper-item:has-text('上传视频'), tp-yt-paper-item:has-text('Upload videos')",
                "ytcp-text-dropdown-trigger:has-text('上传视频')"):
        if await _click_if_present(page, sel, 5000):
            break
    await page.wait_for_timeout(2000)
    return await page.locator("ytcp-uploader-dialog").count() > 0


async def _locate_file_input(page: Page):
    """找上传对话框里的文件输入框。Studio 页面里 input[type=file] 本来就存在，
    直接用即可（set_input_files 对隐藏的 file input 也有效）——不要去点「创建/上传视频」，
    那个路径在重 SPA 上每次点击都要等 actionability，实测白等 5 分钟。"""
    file_input = page.locator("input[type='file']").first
    for _ in range(12):  # 最多 ~60s
        if await file_input.count():
            return file_input
        try:
            btn = page.locator(
                "ytcp-button:has-text('选择文件'), ytcp-button:has-text('Select files')").first
            if await btn.count():
                await btn.click(timeout=5000, force=True)
        except Exception:
            pass
        await page.wait_for_timeout(2000)
    return file_input


async def _fill_editable(page: Page, selector: str, text: str):
    """填 YouTube Studio 的 contenteditable 富文本框（标题/简介），先清空再输入。

    用 fill() 一次性灌入而非逐字 type()：标题/简介里的 # 字符（如 #Shorts）会触发
    YouTube 的话题自动补全下拉浮层；逐字输入会让浮层持续跟随光标弹出、盖住输入框与
    后续“继续/发布”按钮，导致上传流程卡死。fill() 一次性写入不会逐字触发补全。"""
    box = page.locator(selector).first
    await box.wait_for(state="visible", timeout=30000)
    # 先直接 fill（最快）；失败再走点击/JS 聚焦（Studio 对话框入场动画会让 click 卡住）
    filled = False
    try:
        await box.fill(text, timeout=15000)
        filled = True
    except Exception:
        filled = False
    if not filled:
        try:
            await box.click(timeout=8000)
        except Exception:
            # 元素被浮层/动画挡住导致可交互性检查失败时，直接用 JS 聚焦并写入
            handle = await box.element_handle()
            await page.evaluate(
                """(el) => { if (el) { el.focus(); const sel = window.getSelection(); const range = document.createRange(); range.selectNodeContents(el); sel.removeAllRanges(); sel.addRange(range); } }""",
                handle,
            )
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Delete")
        try:
            await box.fill(text)            # 一次性灌入，不逐字触发 # 话题自动补全
        except Exception:
            await box.type(text, delay=6)   # 个别 contenteditable 不支持 fill 时退回逐字输入
    await page.wait_for_timeout(400)
    await _dismiss_autocomplete(page)   # 收尾关掉可能弹出的补全浮层


async def _click_if_present(page: Page, selector: str, timeout: int = 4000) -> bool:
    try:
        el = page.locator(selector).first
        await el.wait_for(state="visible", timeout=timeout)
        await el.click()
        return True
    except Exception:
        return False


async def _wait_upload_complete(page: Page, max_polls: int = 360) -> bool:
    """等网页上传从 X% 跑到 100% 再发布。浏览器上传靠窗口开着才传得完，
    若上传到一半就点发布并关闭浏览器，上传会被掐断卡在中途（如 76%）。
    出现“处理/检查/上传完成”或不再“正在上传”即视为传完。max_polls*5s=30min 上限。"""
    last = ""
    for _ in range(max_polls):
        txt = ""
        for sel in (".progress-label", "span.progress-label", "ytcp-video-upload-progress"):
            loc = page.locator(sel).first
            try:
                if await loc.count():
                    txt = (await loc.inner_text()).strip()
                    if txt:
                        break
            except Exception:
                pass
        if txt:
            if any(k in txt for k in ("处理", "检查", "上传完成", "已上传", "Processing", "complete", "Checks", "Finished")):
                youtube_logger.info(_msg("✅", f"上传完成: {txt[:40]}"))
                return True
            if txt != last:
                youtube_logger.info(_msg("⏳", f"上传中: {txt[:40]}"))
                last = txt
        await page.wait_for_timeout(5000)
    youtube_logger.warning(_msg("⚠️", "等上传超时(30min)，仍尝试发布"))
    return False


class YouTubeVideo(BaseVideoUploader):
    def __init__(self, title, file_path, tags, account_file, *,
                 description="", thumbnail_path=None, playlist=None,
                 visibility="public", debug=DEBUG_MODE, headless=False):
        self.title = title
        self.file_path = str(file_path)
        self.tags = tags or []
        self.account_file = str(account_file)
        self.description = description or ""
        self.thumbnail_path = str(thumbnail_path) if thumbnail_path else None
        self.playlist = playlist
        self.visibility = visibility if visibility in VISIBILITY else "public"
        self.debug = debug
        self.headless = headless

    async def upload(self, playwright: Playwright, context=None) -> str:
        """执行完整上传发布；context 为空时自己冷启动。返回视频链接（拿不到则空串）。"""
        if context is None:
            context, should_close = await _acquire_context(playwright, headless=self.headless)
            page = context.pages[0] if context.pages else await context.new_page()
        else:
            should_close = False  # 常驻浏览器传入，用完不关窗口，只关任务页
            # 复用常驻窗口里已经热着的 Studio 标签页，避免每次冷加载（实测省 ~10 分钟）
            warm = None
            for pg in context.pages:
                if "studio.youtube.com" in (pg.url or ""):
                    warm = pg
                    break
            page = warm or await context.new_page()
        video_url = ""
        page.set_default_timeout(60000)

        youtube_logger.info(_msg("🎬", f"开始上传: {Path(self.file_path).name}"))
        # 上传对话框：热页面直接用（别整页冷加载）；否则走一次导航
        if "studio.youtube.com" not in (page.url or ""):
            try:
                await page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                await page.goto(UPLOAD_URL, wait_until="commit", timeout=60000)
        await page.wait_for_timeout(3000)
        if "accounts.google.com" in page.url or "signin" in page.url.lower():
            await _release_context(context, should_close, page=page)
            raise RuntimeError("YouTube 登录态失效，请重新执行 login")

        # 1) 选择视频文件
        file_input = await _locate_file_input(page)
        await file_input.wait_for(state="attached", timeout=60000)
        await file_input.set_input_files(self.file_path)

        # 2) 等详情对话框
        await page.locator("#title-textarea").wait_for(state="visible", timeout=120000)

        # 3) 标题
        youtube_logger.info(_msg("✍️", "填写标题"))
        await _fill_editable(page, "#title-textarea #textbox", self.title[:100])

        # 4) 简介
        if self.description.strip():
            youtube_logger.info(_msg("✍️", "填写简介"))
            await _fill_editable(page, "#description-textarea #textbox", self.description)

        # 5) 封面（处理到一定进度才允许传，失败不致命）
        if self.thumbnail_path and Path(self.thumbnail_path).exists():
            try:
                thumb_input = page.locator(
                    "#file-loader input[type='file'], ytcp-thumbnail-uploader input[type='file']"
                ).first
                await thumb_input.wait_for(state="attached", timeout=20000)
                await thumb_input.set_input_files(self.thumbnail_path)
                await page.wait_for_timeout(2000)
                youtube_logger.info(_msg("🖼️", "封面已上传"))
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"封面上传跳过（不影响发布）: {exc}"))

        # 6) 加入播放列表（连载/系列追更）。弹窗务必关闭，否则挡住后续步骤。
        if self.playlist:
            try:
                await _click_if_present(
                    page, "#basics ytcp-text-dropdown-trigger, ytcp-video-metadata-playlists ytcp-dropdown-trigger", 8000)
                await page.wait_for_timeout(1200)
                existing = page.locator(
                    f"tp-yt-paper-checkbox:has-text('{self.playlist}'), "
                    f"ytcp-checkbox-group:has-text('{self.playlist}')").first
                if await existing.count():
                    await existing.click()
                else:
                    if await _click_if_present(page, "ytcp-button:has-text('New playlist'), ytcp-button:has-text('创建播放列表')", 4000):
                        await page.wait_for_timeout(800)
                        await _click_if_present(page, "tp-yt-paper-item:has-text('New playlist'), tp-yt-paper-item:has-text('新建播放列表')", 3000)
                        title_box = page.locator("ytcp-playlist-metadata-editor #textbox, #create-playlist-form #textbox").first
                        if await title_box.count():
                            await title_box.click()
                            await title_box.type(self.playlist, delay=6)
                            await _click_if_present(page, "ytcp-button#create-button, tp-yt-paper-dialog ytcp-button:has-text('Create'), tp-yt-paper-dialog ytcp-button:has-text('创建')", 4000)
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"播放列表处理跳过（不影响发布）: {exc}"))
            finally:
                await _click_if_present(page, "ytcp-playlist-dialog #save-button, ytcp-button:has-text('Done'), ytcp-button:has-text('完成')", 3000)
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(600)

        # 7) 受众：非儿童向（必填）
        if not await _click_if_present(page, "tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']", 10000):
            await _click_if_present(page, "tp-yt-paper-radio-button:has-text('not made for kids'), tp-yt-paper-radio-button:has-text('不是面向儿童')", 6000)

        # 8) 标签（“显示更多”里）
        if self.tags:
            try:
                await _click_if_present(page, "#toggle-button", 6000)
                await page.wait_for_timeout(800)
                tag_input = page.locator("#tags-container #text-input, ytcp-form-input-container#tags-container input").first
                await tag_input.click()
                await tag_input.type(",".join(self.tags)[:500] + ",", delay=4)
            except Exception as exc:
                youtube_logger.warning(_msg("⚠️", f"标签填写跳过（不影响发布）: {exc}"))

        # 9) 连点 Next 到“可见性”步骤
        for _ in range(5):
            vis = page.locator("tp-yt-paper-radio-button[name='PUBLIC']")
            if await vis.count() and await vis.first.is_visible():
                break
            if not await _click_if_present(page, "#next-button", 6000):
                await page.wait_for_timeout(1200)
            await page.wait_for_timeout(1000)

        # 10) 可见性
        youtube_logger.info(_msg("🌐", f"设置可见性 = {self.visibility}"))
        await _click_if_present(page, f"tp-yt-paper-radio-button[name='{VISIBILITY[self.visibility]}']", 10000)

        # 10.5) 关键：等上传真正传完再发布。浏览器上传靠窗口开着传，
        #       传到一半就点发布+关浏览器 = 上传被掐断卡在中途（如 76%）。
        youtube_logger.info(_msg("📤", "等待上传完成（传完才发布）…"))
        await _wait_upload_complete(page)

        # 11) 发布
        await page.wait_for_timeout(1200)
        if not await _click_if_present(page, "#done-button", 15000):
            youtube_logger.warning(_msg("🤔", "未找到发布按钮，可能上传未到可发布进度；请在窗口里手动发布"))
        else:
            await page.wait_for_timeout(4000)
            try:
                link = page.locator("a[href*='youtu.be'], a[href*='watch?v=']").first
                if await link.count():
                    video_url = await link.get_attribute("href") or ""
            except Exception:
                pass
            await _click_if_present(page, "ytcp-button:has-text('Close'), ytcp-button:has-text('关闭'), #close-button", 8000)
            youtube_logger.success(_msg("🥳", f"发布完成（{self.visibility}）{(' ' + video_url) if video_url else ''}"))

        # 刷新 cookie（profile 常驻即登录态，storage_state 仅作存在标记）
        try:
            await context.storage_state(path=self.account_file)
        except Exception:
            pass
        await page.wait_for_timeout(2000)
        await _release_context(context, should_close, page=page)
        return video_url

    async def main(self):
        async with async_playwright() as playwright:
            await self.upload(playwright)
