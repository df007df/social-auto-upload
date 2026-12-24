"""环境自检：打印平台 → profile → 账号文件 → cookie 域名的绑定关系与登录态线索。

用法:
    .venv/bin/python scripts/doctor.py            # 只读本地文件，不开浏览器
    .venv/bin/python scripts/doctor.py --live     # 顺带跑各平台 check（会起 worker/浏览器）

绑定关系说明（防"用错 profile / 用错账号"）：
- 平台 → profile 目录：resident_worker.py 的 PROFILES，唯一映射表；
- 平台+账号 → 账号文件：sau_commands/arguments.py 的 resolve_account_file，
  路径固定为 cookies/<platform>_<account>.json，平台名在路径里，天然隔离；
- 账号文件里的 cookie 域名必须命中该平台期望域名，否则视为绑定错配（直接报出来）。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HOME = Path.home() / ".social-auto-upload"


def _find_repo() -> Path:
    """定位仓库根：环境变量 SAU_REPO > 脚本所在目录（仓库内）。

    都找不到时报错退出（不在技能文档里写死任何机器路径）。"""
    env = os.environ.get("SAU_REPO")
    if env and Path(env).is_dir():
        return Path(env)
    here = Path(__file__).resolve().parent.parent
    if (here / "pyproject.toml").is_file():
        return here
    print("❌ 无法定位 sau 仓库根：请设置 SAU_REPO=<sau 仓库根>，或在仓库内运行本脚本")
    raise SystemExit(1)


REPO = _find_repo()
COOKIES = REPO / "cookies"

# 平台 → (profile 目录名, 账号文件前缀, 期望出现的 cookie 域名片段)
BINDINGS: dict[str, tuple[str, str, str]] = {
    "xiaohongshu": ("chrome-profile-xiaohongshu", "xiaohongshu", "xiaohongshu.com"),
    "bilibili": ("chrome-profile-bilibili", "bilibili", "bilibili.com"),
    "tencent": ("chrome-profile-tencent", "tencent", "weixin.qq.com"),
    "zhihu": ("chrome-profile-zhihu", "zhihu", "zhihu.com"),
    "youtube": ("chrome-profile-youtube", "youtube", "youtube.com"),
    # 公众号没有持久 profile（storage_state 会话），profile 列显示 "-"
    "wechat": ("-", "wechat", "mp.weixin.qq.com"),
}


def human_size(path: Path) -> str:
    if not path.exists():
        return "-"
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return f"{total / 1024 / 1024:.0f}M"


def cookie_domains(account_file: Path) -> list[str]:
    try:
        data = json.loads(account_file.read_text(encoding="utf-8"))
    except Exception:
        return []
    cookies = data if isinstance(data, list) else data.get("cookies", [])
    return sorted({c.get("domain", "") for c in cookies if c.get("domain")})


def main() -> int:
    live = "--live" in sys.argv
    print(f"仓库: {REPO}")
    print(f"home: {HOME}\n")
    header = f"{'平台':<13}{'profile':<28}{'体积':>7}  {'账号文件':<30}{'cookie 域名':<30}绑定"
    print(header)
    print("-" * len(header))
    problems: list[str] = []
    for platform, (profile_name, prefix, expect) in BINDINGS.items():
        profile = HOME / profile_name
        accounts = sorted(COOKIES.glob(f"{prefix}_*.json"))
        account_text = ", ".join(a.name.replace(".json", "").replace(".identity", "*") for a in accounts) or "-"
        doms: list[str] = []
        for a in accounts:
            if a.name.endswith(".identity.json"):
                continue
            doms.extend(cookie_domains(a))
        doms = sorted(set(doms))
        dom_text = ", ".join(doms[:2]) or "-"
        if len(doms) > 2:
            dom_text += f" +{len(doms) - 2}"
        if doms:
            ok = any(expect in d for d in doms)
        else:
            ok = None  # biliup 自有格式等，取不到域名
        mark = "✅" if ok else ("—" if ok is None else "❌域名不符")
        if ok is False:
            problems.append(f"{platform}: 账号文件里的 cookie 域名 {doms} 不含 {expect}")
        print(f"{platform:<13}{profile_name:<28}{human_size(profile):>7}  {account_text:<30}{dom_text:<30}{mark}")

    print()
    worker_pid = HOME / "worker.pid"
    if worker_pid.exists():
        pid = worker_pid.read_text().strip()
        alive = True
        try:
            import os

            os.kill(int(pid), 0)
        except Exception:
            alive = False
        print(f"常驻 worker: {'运行中 pid=' + pid if alive else 'pid 文件残留（worker 已死）'}")
    else:
        print("常驻 worker: 未启动（sau 会自动拉起）")
    pending = sorted((HOME / "worker_jobs").glob("*.job.json"))
    print(f"待处理任务: {len(pending)}" + ("" if not pending else " → " + ", ".join(p.name for p in pending)))

    if problems:
        print("\n⚠️ 绑定异常:")
        for p in problems:
            print("  - " + p)
        return 1
    if live:
        print("\n--live: 逐平台跑 check（会起浏览器，可能需要人工扫码）")
        from sau_commands import worker_client

        for platform in BINDINGS:
            try:
                r = worker_client.submit_job(platform, "check", {"account": "main"}, timeout_s=180)
                print(f"  {platform:<13} {r.get('ok')} {str(r.get('error', ''))[:80]}")
            except Exception as exc:
                print(f"  {platform:<13} 异常 {str(exc)[:80]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
