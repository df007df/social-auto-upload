"""统一常驻 worker 的 CLI 侧客户端：存活探针、自动拉起、任务投递与结果轮询。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home() / ".social-auto-upload"
JOBS = HOME / "worker_jobs"
PID_FILE = HOME / "worker.pid"
REPO = Path(__file__).resolve().parent.parent.parent  # sau_commands/ 的上一级


def worker_alive() -> bool:
    """worker.pid 存在且进程活着。"""
    try:
        pid = int(PID_FILE.read_text().strip())
    except Exception:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def ensure_worker(timeout_s: float = 20) -> bool:
    """worker 不在就拉起（nohup 等价：start_new_session 脱离本进程），等 pid 文件出现。"""
    if worker_alive():
        return True
    JOBS.mkdir(parents=True, exist_ok=True)
    log = open("/tmp/sau_worker.log", "ab")
    subprocess.Popen(
        [sys.executable, str(REPO / "scripts" / "resident_worker.py")],
        stdout=log, stderr=log, start_new_session=True,
    )
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(1)
        if worker_alive():
            return True
    return False


def submit_job(platform: str, action: str, payload: dict, timeout_s: float = 3000) -> dict:
    """投递任务并等待结果；worker 不在会自动拉起。"""
    if not ensure_worker():
        return {"done": True, "ok": False, "error": "常驻 worker 拉起失败，看 /tmp/sau_worker.log"}
    JOBS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%H%M%S")
    job_path = JOBS / f"{stamp}_{platform}_{action}.job.json"
    result_path = job_path.with_suffix(".result.json")
    payload = {"platform": platform, "action": action, **payload}
    job_path.write_text(json.dumps(payload, ensure_ascii=False))
    print(f"job submitted to resident worker: {job_path.name}")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(3)
        if result_path.exists():
            return json.loads(result_path.read_text())
    return {"done": True, "ok": False, "error": "等待常驻 worker 超时"}
