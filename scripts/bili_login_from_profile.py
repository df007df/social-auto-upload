"""从 B 站专用 profile 导出网页 cookie，兑换成 biliup 完整凭证并写入账号文件。

用法: .venv/bin/python scripts/bili_login_from_profile.py --account <name>

前提：主人已在 chrome-profile-bilibili 窗口内原生登录 B 站，且该窗口已关闭
（脚本会以 headless 打开同一 profile 读取 cookie，窗口开着会卡 profile 锁）。

兑换流程 = biliup 源码 login_by_web_cookies 的 Python 复刻：
1. 用 SESSDATA+bili_jct 调 TV 扫码 auth_code 接口拿 auth_code；
2. 用网页 cookie 自动确认该扫码（scanning_type=3）；
3. 轮询 poll 拿到带 access_token/refresh_token 的完整 LoginInfo（platform=BiliTV）；
4. 写 cookies/bilibili_<account>.json（biliup 标准格式）。
之后 `sau bilibili check --account <name>` 走 biliup renew 验证。
"""
import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests
from patchright.async_api import async_playwright

PROFILE = Path.home() / ".social-auto-upload" / "chrome-profile-bilibili"
APP_KEY = "4409e2ce8ffd12b8"  # BiliTV
APPSEC = "59b43e04ad6965f34319062b478f83dd"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BASE = Path(__file__).resolve().parent.parent


def kill_stale_profile_processes() -> None:
    out = subprocess.run(["pgrep", "-f", str(PROFILE)], capture_output=True, text=True).stdout.split()
    for pid in out:
        subprocess.run(["kill", "-9", pid], capture_output=True)
    if out:
        print(f"killed {len(out)} stale profile process(es)")
        time.sleep(1)


def sign(params: dict) -> dict:
    query = "&".join(f"{k}={v}" for k, v in params.items())
    params["sign"] = hashlib.md5((query + APPSEC).encode()).hexdigest()
    return params


async def export_web_cookies() -> dict:
    """从专用 profile 读 bilibili.com cookie（不起页面、不导航，纯读 storage_state）。"""
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            str(PROFILE), channel="chrome", headless=True,
            args=["--no-first-run", "--no-default-browser-check"],
        )
        try:
            state = await ctx.storage_state()
        finally:
            await ctx.close()
    cookies = {}
    for c in state.get("cookies", []):
        if "bilibili.com" in c.get("domain", ""):
            cookies[c["name"]] = c["value"]
    return cookies


def mint_credentials(sessdata: str, bili_jct: str) -> dict:
    """网页 cookie 换带 token 的完整 biliup 凭证（biliup login_by_web_cookies 复刻）。"""
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Referer": "https://passport.bilibili.com/"})

    # 1) 申请 TV 扫码 auth_code
    r = session.post(
        "https://passport.bilibili.com/x/passport-tv-login/qrcode/auth_code",
        data=sign({"appkey": APP_KEY, "local_id": "0", "ts": int(time.time())}),
        timeout=30,
    ).json()
    if r.get("code") != 0:
        raise RuntimeError(f"auth_code failed: {r}")
    auth_code = r["data"]["auth_code"]

    # 2) 网页 cookie 自动确认扫码
    r = session.post(
        "https://passport.bilibili.com/x/passport-tv-login/h5/qrcode/confirm",
        data={"auth_code": auth_code, "csrf": bili_jct, "scanning_type": 3},
        cookies={"SESSDATA": sessdata, "bili_jct": bili_jct},
        headers={"Origin": "https://passport.bilibili.com"},
        timeout=30,
    ).json()
    if r.get("code") != 0:
        raise RuntimeError(f"web confirm failed: {r}")

    # 3) 轮询拿完整 LoginInfo
    for _ in range(30):
        time.sleep(1)
        r = session.post(
            "https://passport.bilibili.com/x/passport-tv-login/qrcode/poll",
            data=sign({"appkey": APP_KEY, "auth_code": auth_code, "local_id": "0", "ts": int(time.time())}),
            timeout=30,
        ).json()
        code = r.get("code")
        if code == 0:
            data = r["data"]
            return {
                "cookie_info": data["cookie_info"],
                "sso": data.get("sso", []),
                "token_info": data["token_info"],
                "platform": "BiliTV",
            }
        if code == 86039:  # 二维码尚未确认
            continue
        raise RuntimeError(f"poll failed: {r}")
    raise RuntimeError("poll timeout")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--account", required=True)
    args = parser.parse_args()

    kill_stale_profile_processes()
    cookies = asyncio.run(export_web_cookies())
    sessdata, bili_jct = cookies.get("SESSDATA"), cookies.get("bili_jct")
    if not sessdata or not bili_jct:
        print("profile 里没有 B 站登录 cookie，请先在专用窗口原生登录", file=sys.stderr)
        sys.exit(1)
    mid = cookies.get("DedeUserID", "?")
    print(f"profile cookie ok (DedeUserID={mid})")

    info = mint_credentials(sessdata, bili_jct)
    account_file = BASE / "cookies" / f"bilibili_{args.account}.json"
    account_file.parent.mkdir(exist_ok=True)
    tmp = account_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(account_file)
    print(f"credential saved: {account_file}")
    print(f"next: sau bilibili check --account {args.account}")


if __name__ == "__main__":
    main()
