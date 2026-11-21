"""Run the design doc's scenarios against a running Nachi and record scorecard results.

Talks only to the gateway's public HTTP API, so the same run works on every setup:

    uv run python scripts/scenarios.py --setup T1 --gateway http://127.0.0.1:8000 \\
        --restart "{python} scripts/restart_t1_service.py {service}"
    uv run python scripts/scenarios.py --setup T2 \\
        --restart "docker compose -f deploy/t2-compose.yml restart {service}"

Needs the demo LLM (NACHI_LLM=demo) on the services: answers follow its rules.
Writes scorecard/results/<setup>.json; scripts/scorecard_report.py turns the results
into SCORECARD.md.

Scorecard v1 runs scenario 1 (full session, with latency of every answer, which crosses
gateway -> tutor -> grader) and scenario 3 (restart the Tutor mid-session, with recovery
time). The other scenarios are listed as not yet run.
"""

from __future__ import annotations

import argparse
import json
import platform
import shlex
import statistics
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

RESULTS = Path("scorecard/results")
NOT_YET = {
    "2-move-agent": "needs topology reload in running callers (phase 2)",
    "4-two-graders": "needs a second Grader instance per setup (phase 2)",
    "5-network-delay": "needs Toxiproxy (phase 2, T3)",
    "6-two-gateways": "needs Redis rate limiter + shared DB (phase 2)",
    "7-agent-trust": "covered by tests/attack and tests/contract in CI, not by this runner",
    "8-mixed-versions": "needs two tagged releases (after phase 2)",
}


@dataclass
class Scenario:
    name: str
    passed: bool = False
    detail: str = ""
    metrics: dict[str, float] = field(default_factory=dict)


def answer_for(view: dict[str, Any], *, right: bool = True) -> str:
    question = view["question"]
    if not right:
        return "B" if question["options"] else "wrong"
    if question["options"]:
        return "A"
    return "true" if question["type"] == "tf" else "demo"


class Gateway:
    def __init__(self, url: str) -> None:
        self.http = httpx.Client(base_url=url, timeout=120)
        self.latencies_ms: list[float] = []

    def student(self, name: str) -> None:
        res = self.http.post("/api/students", json={"display_name": name})
        res.raise_for_status()
        self.http.headers["X-Student-Id"] = res.json()["student_id"]

    def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        res = self.http.post(path, json=body or {})
        res.raise_for_status()
        return res.json()  # type: ignore[no-any-return]

    def answer(self, view: dict[str, Any], text: str) -> dict[str, Any]:
        start = time.perf_counter()
        out = self.post(f"/api/sessions/{view['session_id']}/answer", {"answer": text})
        self.latencies_ms.append((time.perf_counter() - start) * 1000)
        return out

    def finish(self, view: dict[str, Any]) -> dict[str, Any]:
        for _ in range(20):
            if view["done"]:
                return view
            view = self.answer(view, answer_for(view))
        raise RuntimeError("session did not finish")


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 1)


def full_session(gw: Gateway) -> Scenario:
    sc = Scenario("1-full-session")
    gw.student("Scenario 1")
    view = gw.post("/api/diagnosis")
    for text in ["A", "A", "B", "B"]:
        view = gw.answer(view, text)
    tutor = gw.post("/api/tutoring", {})
    tutor = gw.answer(tutor, answer_for(tutor, right=False))  # a hint: Tutor -> Grader + LLM
    done = gw.finish(tutor)
    sc.passed = bool(view["done"] and done["done"] and done["result"]["mastered"])
    lat = gw.latencies_ms
    sc.metrics = {
        "answers": len(lat),
        "answer_p50_ms": pct(lat, 0.5),
        "answer_p95_ms": pct(lat, 0.95),
        "answer_max_ms": round(max(lat), 1),
        "answer_mean_ms": round(statistics.mean(lat), 1),
    }
    sc.detail = f"placement + tutoring to mastery, {len(lat)} answers"
    return sc


def restart_mid_session(gw: Gateway, restart: str) -> Scenario:
    sc = Scenario("3-restart-tutor")
    gw.student("Scenario 3")
    view = gw.post("/api/tutoring", {})
    view = gw.answer(view, answer_for(view))
    before = view["text"]
    start = time.perf_counter()
    # Split first, then fill placeholders, so Windows paths keep their backslashes.
    cmd = [part.format(service="tutor", python=sys.executable) for part in shlex.split(restart)]
    subprocess.run(cmd, check=True)
    restarted = time.perf_counter()
    while True:  # recovered = the session can be read again, unchanged
        try:
            res = gw.http.get(f"/api/sessions/{view['session_id']}")
            if res.status_code == 200 and res.json()["state"] == "input_required":
                break
        except httpx.HTTPError:
            pass
        if time.perf_counter() - start > 120:
            sc.detail = "session not readable 120 s after restart"
            return sc
        time.sleep(0.2)
    recovered = time.perf_counter()
    after = res.json()
    done = gw.finish(after)
    sc.passed = after["text"] == before and done["result"]["mastered"]
    sc.metrics = {
        "restart_command_s": round(restarted - start, 2),
        "recovery_s": round(recovered - start, 2),
    }
    sc.detail = "same question after restart; session finished" if sc.passed else "state lost"
    return sc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--setup", required=True, help="T0, T1, T2, ...")
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--restart", help="command that restarts one service; {service} and {python} are filled in"
    )
    parser.add_argument("--note", default="", help="free text for the scorecard")
    args = parser.parse_args()

    gw = Gateway(args.gateway)
    scenarios = [full_session(gw)]
    if args.restart:
        scenarios.append(restart_mid_session(Gateway(args.gateway), args.restart))
    else:
        scenarios.append(Scenario("3-restart-tutor", detail="no --restart command for this setup"))

    result = {
        "setup": args.setup,
        "ran_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "platform": f"{platform.system()} {platform.release()}, Python {platform.python_version()}",
        "note": args.note,
        "scenarios": [asdict(s) for s in scenarios],
        "not_yet": NOT_YET,
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"{args.setup.lower()}.json"
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for s in scenarios:
        print(f"{'PASS' if s.passed else 'FAIL'} {s.name}: {s.detail} {s.metrics}")
    print(f"wrote {out}")
    return (
        0
        if all(s.passed for s in scenarios if s.detail != "no --restart command for this setup")
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
