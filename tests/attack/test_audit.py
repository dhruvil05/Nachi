"""The nexus-a2a 2.0 security audit, replayed against Nachi's real agent servers.

Each test is one audit finding that 2.0 fixed. If a later nexus-a2a release (or a Nachi
change) regresses, the build fails here instead of waiting for the next audit. The
canary CI job runs these against nexus-a2a ``master`` every night.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import httpx
import jwt
import pytest
from nexus_a2a import (
    A2AServer,
    AgentCredentialConfig,
    AgentRefusedError,
    AuthError,
    AuthManager,
    AuthScheme,
    RateLimitConfig,
    RemoteAgentError,
    TrustBoundary,
    WebhookUrlError,
    resolve_webhook_url,
)

from nachi.agents.grader import Grader
from nachi.core.config import Topology
from nachi.core.identity import build_security
from nachi.core.llm.fake import FakeLLM
from nachi.core.messages import result_of, user_message
from nachi.core.schemas import Grade, GradeRequest, Question, QuestionType
from nachi.core.serve import MAX_AGENT_BODY_BYTES, build_server
from tests.support import client_as, make_keys, make_topology, running_agent

pytestmark = pytest.mark.attack

CALLER_HEADER = "X-Nexus-Caller"


def _rpc(method: str = "tasks/get", **params: object) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": method,
        "params": params or {"taskId": "nope"},
    }


def _grade_request() -> GradeRequest:
    question = Question(
        concept_id="lists",
        type=QuestionType.MCQ,
        prompt="What is [1, 2, 3][1]?",
        options=["1", "2", "3", "IndexError"],
        answer="2",
        justification="Indexes start at 0.",
    )
    return GradeRequest(question=question, answer="2")


@pytest.fixture
def topology() -> Topology:
    return make_topology("grader", "tutor")


@pytest.fixture
def keys(topology: Topology) -> dict[str, str]:
    return make_keys(topology)


@pytest.fixture
async def grader(topology: Topology, keys: dict[str, str]) -> AsyncIterator[A2AServer]:
    async with running_agent(Grader(FakeLLM()), "grader", topology, keys) as server:
        yield server


# ── Rate limiting: buckets were keyed on a header anyone can set ─────────────


async def test_spoofed_caller_headers_share_one_rate_limit_bucket(
    topology: Topology, keys: dict[str, str]
) -> None:
    service = topology.service("grader")
    security = build_security(
        "grader", topology, keys, rate_limit=RateLimitConfig(rate=0.1, burst=3)
    )
    server = A2AServer(
        Grader(FakeLLM()),
        host=service.host,
        port=service.port,
        public_url=service.url,
        security=security,
    )
    async with server, httpx.AsyncClient(base_url=service.url, timeout=10) as http:
        codes = []
        for i in range(8):  # a fresh, unverified caller identity every time
            res = await http.post(
                "/", json=_rpc(), headers={CALLER_HEADER: f"http://evil-{i}.test"}
            )
            codes.append(res.status_code)
    assert codes[0] == 401
    assert 429 in codes, f"rotating the caller header bought fresh buckets: {codes}"


# ── Task ownership: anyone holding a task id could act on the task ───────────


async def test_a_second_verified_caller_cannot_read_the_gateways_task(
    grader: A2AServer, topology: Topology, keys: dict[str, str]
) -> None:
    async with client_as("gateway", "grader", topology, keys) as gateway:
        task = await gateway.send_message(user_message(_grade_request()), skill_id="grade")
        assert result_of(task, Grade).score == 1.0
        assert (await gateway.get_task(task.id)).id == task.id

    # The tutor is also allowed to call the grader, but this task is the gateway's.
    async with client_as("tutor", "grader", topology, keys) as tutor:
        with pytest.raises(RemoteAgentError):
            await tutor.get_task(task.id)
        with pytest.raises(RemoteAgentError):
            await tutor.cancel_task(task.id)


# ── Trust rules: a wildcard crossed '.', '/' and '@' ─────────────────────────


@pytest.mark.parametrize(
    ("caller", "allowed"),
    [
        ("http://gateway-eu", True),
        ("http://gateway-x.attacker.example", False),
        ("http://gateway-x@attacker.example", False),
        ("http://gateway-x/../attacker", False),
    ],
)
def test_wildcard_trust_rules_stay_within_one_host_label(caller: str, allowed: bool) -> None:
    trust = TrustBoundary()
    trust.allow("http://gateway-*", "http://grader:8000")
    assert trust.is_allowed(caller, "http://grader:8000") is allowed


# ── JWTs: no expiry, short HS256 secrets ─────────────────────────────────────


def test_short_hs256_secrets_are_rejected() -> None:
    with pytest.raises(ValueError):
        AuthManager().register_agent(
            "http://tutor:8000",
            AgentCredentialConfig(scheme=AuthScheme.JWT, jwt_secret="too-short"),
        )


async def test_jwts_without_an_expiry_are_rejected() -> None:
    secret = "s" * 48
    caller = "http://tutor:8000"
    auth = AuthManager()
    auth.register_agent(caller, AgentCredentialConfig(scheme=AuthScheme.JWT, jwt_secret=secret))
    forever = jwt.encode({"sub": caller}, secret, algorithm="HS256")
    with pytest.raises(AuthError):
        await auth.verify(caller, {"Authorization": f"Bearer {forever}"})
    valid = auth.issue_jwt(caller, subject=caller)
    assert await auth.verify(caller, {"Authorization": f"Bearer {valid}"})


# ── Webhooks: SSRF to metadata services and internal addresses ───────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data",  # AWS/GCP/Azure metadata
        "http://100.100.100.200/latest",  # Alibaba metadata (100.64.0.0/10)
        "http://127.0.0.1:8000/hook",
        "http://10.0.0.5/hook",
        "http://[::ffff:169.254.169.254]/x",  # IPv4-mapped IPv6
    ],
)
async def test_webhooks_to_internal_addresses_are_refused(url: str) -> None:
    with pytest.raises(WebhookUrlError):
        await resolve_webhook_url(url)


# ── Request bodies: read in full before the size check ───────────────────────


async def test_oversized_bodies_are_refused(grader: A2AServer, topology: Topology) -> None:
    padding = "x" * (MAX_AGENT_BODY_BYTES + 1024)
    async with httpx.AsyncClient(base_url=topology.url("grader"), timeout=10) as http:
        res = await http.post("/", json={**_rpc(), "padding": padding})
    assert res.status_code == 413


# ── Error responses: internal exception text reached clients ─────────────────


@pytest.mark.parametrize("body", [b"{not json", b'{"jsonrpc": "2.0", "id": 1, "method": 42}'])
async def test_protocol_errors_do_not_leak_internals(
    grader: A2AServer, topology: Topology, keys: dict[str, str], body: bytes
) -> None:
    headers = {CALLER_HEADER: topology.url("gateway"), "X-API-Key": keys["gateway"]}
    async with httpx.AsyncClient(base_url=topology.url("grader"), timeout=10) as http:
        res = await http.post(
            "/", content=body, headers={**headers, "Content-Type": "application/json"}
        )
    text = res.text
    for leak in ("Traceback", 'File "', "site-packages", "nexus_a2a/", "nachi/"):
        assert leak not in text, f"{leak!r} in error response: {text[:300]}"


async def test_unknown_skill_is_refused_even_for_a_trusted_caller(
    grader: A2AServer, topology: Topology, keys: dict[str, str]
) -> None:
    async with client_as("gateway", "grader", topology, keys) as gateway:
        with pytest.raises(AgentRefusedError) as refused:
            await gateway.send_message(user_message(_grade_request()), skill_id="explain")
    assert refused.value.status_code == 403


def test_build_server_caps_agent_bodies(topology: Topology, keys: dict[str, str]) -> None:
    server = build_server(Grader(FakeLLM()), "grader", topology, keys)
    assert server.max_body_bytes == MAX_AGENT_BODY_BYTES
