"""把 Chrome 里的 .xiaohongshu.com cookie 导出为 playwright storage-state JSON."""
import sys
import time
from pathlib import Path

import browser_cookie3

OUT = Path.home() / "work/social-auto-upload/cookies/xiaohongshu_creator.json"

SAME_SITE = {0: "Lax", 1: "Strict", 2: "None", -1: "Lax"}


def main() -> None:
    cj = browser_cookie3.chrome(domain_name="xiaohongshu.com")
    cookies = []
    for c in cj:
        cookies.append(
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path or "/",
                "expires": c.expires if c.expires else -1,
                "httpOnly": bool(c.has_nonstandard_attr("HttpOnly")),
                "secure": bool(c.secure),
                "sameSite": SAME_SITE.get(getattr(c, "same_site", -1), "Lax"),
            }
        )
    if not cookies:
        print("NO_COOKIES: Chrome 里没有 .xiaohongshu.com 的 cookie，请先登录")
        sys.exit(2)
    names = {c["name"] for c in cookies}
    has_session = "web_session" in names
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        '{"cookies": ' + __import__("json").dumps(cookies, ensure_ascii=False) + ', "origins": []}',
        encoding="utf-8",
    )
    print(f"EXPORTED {len(cookies)} cookies -> {OUT}")
    print("web_session:", "present" if has_session else "MISSING（可能未登录）")


if __name__ == "__main__":
    main()
