"""Restart one T1 service: kill the process on its port, start a fresh one, wait for it.

Used by scripts/scenarios.py (scenario 3) while scripts/run_t1.py keeps the others up.

    uv run python scripts/restart_t1_service.py tutor
"""

from __future__ import annotations

import argparse
import os
import platform
import signal
import subprocess
import sys
import time
import urllib.request

from nachi.core.config import load_topology


def pids_on(port: int) -> list[int]:
    if platform.system() == "Windows":
        cmd = [
            "powershell", "-NoProfile", "-Command",
            f"(Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue)"
            ".OwningProcess",
        ]  # fmt: skip
    else:
        cmd = ["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    return sorted({int(x) for x in out.split() if x.strip().isdigit()})


def healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=1) as resp:  # noqa: S310
            return resp.status == 200
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("service")
    parser.add_argument("--topology", default="topologies/t1-ports.toml")
    args = parser.parse_args()

    service = load_topology(args.topology).service(args.service)
    if not service.module:
        raise SystemExit(f"{args.service} has no module to run")
    for pid in pids_on(service.port):
        if platform.system() == "Windows":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        else:
            os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 10
    while pids_on(service.port) and time.monotonic() < deadline:
        time.sleep(0.1)

    flags: dict[str, object] = {}
    if platform.system() == "Windows":
        flags["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        flags["start_new_session"] = True
    subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", service.module, "--topology", args.topology],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **flags,  # type: ignore[arg-type]
    )
    deadline = time.monotonic() + 60
    while not healthy(service.url):
        if time.monotonic() > deadline:
            raise SystemExit(f"{args.service} did not come back on {service.url}")
        time.sleep(0.1)
    print(f"restarted {args.service} on {service.url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
