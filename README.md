# Nachi

An adaptive Socratic tutor for self-learners, built as a network of A2A agents on
[nexus-a2a](https://github.com/dhruvil05/nexus-a2a). Named after Nachiketa, the boy in
the Katha Upanishad who kept questioning Yama until he got real answers.

Nachi has a second job: it is nexus-a2a's first real user. Every agent runs as its own
service on its own port or machine, so the library is tested on a real network. Library
problems found along the way are logged in [FINDINGS.md](FINDINGS.md).

**Status:** Phase 1.5 (hardening and containers). Intro Python, English, one learner at a
time. How nexus-a2a holds up in each setup: [SCORECARD.md](SCORECARD.md).

## How it works

```
browser ──HTTP──▶ gateway ──A2A──▶ Diagnostician   placement check (multi-turn)
                     │      ──A2A──▶ Socratic Tutor ──A2A──▶ Grader
                     │                               └─A2A──▶ Explainer
                     │      ──A2A──▶ Review Scheduler (SM-2)
                     └── learner DB (students, mastery, attempts, cards, sessions)
```

| Service | Port (T1) | Skill | What it does |
|---|---|---|---|
| gateway | 8000 | | Web page + API; the only thing learners talk to |
| diagnostician | 8101 | `diagnose` | Binary-searches the curriculum with multiple-choice probes |
| tutor | 8102 | `tutor` | Guiding questions, hints, re-teaching; streams feedback |
| explainer | 8103 | `explain` | Short explanation, optionally aimed at a misconception |
| quizmaker | 8104 | `quiz` | Questions of one type about one concept |
| grader | 8105 | `grade` | Exact grading for objective answers, rubric + LLM otherwise |
| scheduler | 8106 | `schedule_review` | SM-2 spaced repetition, no LLM |

Every call between services is authenticated with the caller's own API key and checked
against the trust rules in `src/nachi/core/identity.py`. Multi-turn agents keep all state
in the task history and their tasks in a SQLite store, so restarting an agent mid-session
loses nothing.

## Setup

Nachi expects the nexus-a2a checkout next to it (`../nexus-a2a`).

```bash
uv sync                  # uses the local ../nexus-a2a checkout
uv sync --no-sources     # uses the published nexus-a2a release from PyPI instead
uv run python scripts/gen_keys.py topologies/t1-ports.toml   # one API key per service
```

## Run it (setup T1: every service its own process)

```bash
NACHI_LLM=demo uv run python scripts/run_t1.py    # no API key, canned content
uv run python scripts/run_t1.py                   # real Claude (needs ANTHROPIC_API_KEY)
```

Open http://127.0.0.1:8000. With `NACHI_LLM=demo`, the right multiple-choice answer is
always the concept's title (option A) and every other answer is `demo`.

Any service can also run alone, e.g. `uv run python -m nachi.agents.tutor --topology
topologies/t1-ports.toml`. Stop one while `run_t1.py` is running and the rest keep going,
which is how to try the fault scenarios by hand.

Models: the Tutor uses Claude Sonnet 5.5 (with server-side refusal fallbacks); everything
else uses Claude Haiku 5.5. Override with `NACHI_MODEL_DEEP` / `NACHI_MODEL_FAST`.

## Other setups

```bash
NACHI_LLM=demo uv run python scripts/run_t0.py     # T0: everything in one process
uv run python scripts/gen_keys.py topologies/t2-compose.toml
docker compose -f deploy/t2-compose.yml up -d --build --wait   # T2: one container each
```

In T2 every agent has its own hostname and binds `0.0.0.0`, so nexus-a2a's refusal to
start an unsecured agent applies; only the gateway is published (on 127.0.0.1:8000).

## Scenarios and the scorecard

`scripts/scenarios.py` runs the design doc's scenarios against any running setup through
the gateway's API (demo LLM), and writes `scorecard/results/<setup>.json`;
`scripts/scorecard_report.py` turns those into [SCORECARD.md](SCORECARD.md).

```bash
uv run python scripts/scenarios.py --setup T1 --restart "{python} scripts/restart_t1_service.py {service}"
uv run python scripts/scenarios.py --setup T2 --restart "docker compose -f deploy/t2-compose.yml restart {service}"
uv run python scripts/scorecard_report.py
```

## Tests

```bash
uv run pytest                                          # everything (no API calls)
uv run pytest -m "not contract and not flow and not fault"   # unit only
uv run pytest -m "flow or fault"                       # whole network, restarts
uv run pytest -m attack                                # the 2.0 security audit, replayed
uv run python evals/run_grader_eval.py                 # real-model grader eval (costs money)
```

CI never calls a real model: tests use a scripted `FakeLLM` or the deterministic `DemoLLM`.

| Workflow | When | What |
|---|---|---|
| `release` | every PR and push to `master` | lint, mypy, unit, contract, flow, fault and attack tests against nexus-a2a from PyPI (Python 3.11 and 3.13) |
| `t2` | every PR and push to `master` | builds the image, runs every service in its own container, runs the scenarios, posts the T2 scorecard row |
| `canary` | nightly, on demand, or when nexus-a2a sends `nexus-a2a-changed` | all tests against nexus-a2a `master` |
| `evals` | nightly, on demand | grader agreement on real models (needs the `ANTHROPIC_API_KEY` secret) |

To run Nachi's canary on every nexus-a2a pull request, add a step to nexus-a2a's CI
that sends a `repository_dispatch` with a token allowed to dispatch on this repo:

```yaml
- run: >
    curl -sf -X POST -H "Authorization: Bearer ${{ secrets.NACHI_DISPATCH_TOKEN }}"
    https://api.github.com/repos/dhruvil05/Nachi/dispatches
    -d '{"event_type": "nexus-a2a-changed", "client_payload": {"ref": "${{ github.head_ref || github.ref_name }}"}}'
```

## Rules for working on Nachi

- **Public nexus-a2a API only.** Import from `nexus_a2a` itself, never from its
  submodules or private names. `tests/unit/test_public_api.py` enforces this. If Nachi
  needs something that is not exported, that is a finding: log it in `FINDINGS.md`.
- **Real security everywhere.** Never pass `allow_insecure=True`, even locally.
- **Agents find each other by skill and topology, never by hard-coded URL.**
- **Learners never see answers.** Agents put answers in JSON; the gateway forwards only
  the agent's text and the public form of a question.
