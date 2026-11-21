"""Setup T0: every Nachi service in ONE process (the baseline for the scorecard).

Same ports, keys and security as T1 (topologies/t1-ports.toml); the only difference
is that nothing crosses a process boundary. nexus-a2a's own `nexus dev` cannot build
Nachi's agents, which need an LLM and peer clients (FINDINGS.md #7), so this is the
one-process setup.

    NACHI_LLM=demo uv run python scripts/run_t0.py
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import logging
import sys

import uvicorn

from nachi.core.config import load_keys, load_topology
from nachi.core.peers import Peers
from nachi.core.serve import run_agent
from nachi.curriculum import load_curriculum
from nachi.gateway.app import create_app
from nachi.gateway.service import Learning
from nachi.learner.db import database_url, make_engine, make_sessionmaker
from nachi.learner.migrate import prepare

AGENT_MODULES = {
    "diagnostician": "nachi.agents.diagnostician",
    "tutor": "nachi.agents.tutor",
    "explainer": "nachi.agents.explainer",
    "quizmaker": "nachi.agents.quizmaker",
    "grader": "nachi.agents.grader",
    "scheduler": "nachi.agents.scheduler",
}


async def serve(topology_path: str) -> None:
    topology = load_topology(topology_path)
    keys = load_keys(topology)
    tasks = [
        asyncio.create_task(
            run_agent(importlib.import_module(module).build, name, topology, keys), name=name
        )
        for name, module in AGENT_MODULES.items()
        if name in topology
    ]
    curriculum = load_curriculum("python")
    url = database_url()
    await prepare(url, curriculum)
    engine = make_engine(url)
    learning = Learning(Peers("gateway", topology, keys), make_sessionmaker(engine), curriculum)
    gateway = topology.service("gateway")
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(learning), host=gateway.host, port=gateway.port, log_level="warning"
        )
    )
    print(f"Nachi T0 (one process) on {gateway.url}", flush=True)
    try:
        await server.serve()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--topology", default="topologies/t1-ports.toml")
    args = parser.parse_args()
    logging.basicConfig(level="WARNING")
    try:
        asyncio.run(serve(args.topology))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
