"""systemone adapter: golden fixtures, local validation, retry matrix, budgeter."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from cfb_upset.adapters.systemone import (
    PayloadBudgeter,
    SystemOneClient,
    SystemOneQuestion,
    reset_semaphores,
)
from cfb_upset.adapters.transport import FixtureTransport, TransportResponse
from cfb_upset.errors import (
    ContractError,
    PermanentProviderError,
    SystemOneInputLimit,
    SystemOnePayloadTooLarge,
    SystemOneThrottled,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "systemone"


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _response(status: int, body: Any, headers: dict[str, str] | None = None) -> TransportResponse:
    return TransportResponse(
        status_code=status,
        content=json.dumps(body).encode("utf-8"),
        headers={"content-type": "application/json", **(headers or {})},
        url="https://example.test/systemone",
    )


class ScriptedTransport:
    def __init__(self, responses: list[TransportResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def post(
        self, url: str, *, payload: Any = None, headers: Any = None
    ) -> TransportResponse:
        self.calls.append(payload)
        if not self.responses:
            raise AssertionError("unexpected extra systemone call")
        await asyncio.sleep(0)
        return self.responses.pop(0)

    async def get(self, url: str, **kwargs: Any) -> TransportResponse:  # pragma: no cover
        raise AssertionError("systemone never issues GET")


@pytest.fixture(autouse=True)
def _fresh_semaphores():
    reset_semaphores()
    yield
    reset_semaphores()


def _noul_question() -> SystemOneQuestion:
    return SystemOneQuestion(
        name="upset_likely",
        type="noul",
        instructions="Will the underdog win outright?",
    )


async def test_golden_noul_fixture_parses() -> None:
    transport = FixtureTransport().add_json_file("/systemone", FIXTURES / "noul_response.json")
    client = SystemOneClient(transport=transport, base_url="https://example.test")

    result = await client.ask(state="A short state.", questions=[_noul_question()])

    assert result.model == "vllm-sr/d3-mini"
    assert result.noul("upset_likely") == pytest.approx(0.02825084428381916)
    assert result.usage["input_tokens"] == 134
    assert result.truncated is False


async def test_golden_choice_and_score_fixtures_parse() -> None:
    transport = ScriptedTransport(
        [
            _response(200, _fixture("choice_response")),
            _response(200, _fixture("score_response")),
        ]
    )
    client = SystemOneClient(transport=transport, base_url="https://example.test")

    choice = await client.ask(
        state="s",
        questions=[
            SystemOneQuestion(
                name="confirm",
                type="choice",
                instructions="Is the flag confirmed?",
                criteria={"confirmed": "yes", "contradicted": "no", "insufficient": "unclear"},
            )
        ],
    )
    score = await client.ask(
        state="s",
        questions=[
            SystemOneQuestion(
                name="risk",
                type="score",
                instructions="How likely?",
                criteria=["very unlikely", "unlikely", "possible", "likely"],
            )
        ],
    )

    assert choice.answer("confirm").choice == "insufficient"
    assert choice.answer("confirm").probabilities["insufficient"] == pytest.approx(0.6892, abs=1e-4)
    assert score.answer("risk").score == pytest.approx(1.2413, abs=1e-4)
    assert score.answer("risk").legend["0"] == "very unlikely"


@pytest.mark.parametrize(
    "question",
    [
        SystemOneQuestion(name="", type="noul", instructions="q"),
        SystemOneQuestion(name="q", type="noul", instructions=""),
        SystemOneQuestion(name="q", type="noul", instructions="q", criteria={"a": "b"}),
        SystemOneQuestion(name="q", type="choice", instructions="q"),
        SystemOneQuestion(name="q", type="score", instructions="q", criteria=["only one"]),
    ],
)
def test_question_builders_validate_locally(question: SystemOneQuestion) -> None:
    with pytest.raises(ContractError):
        question.validate()


async def test_empty_questions_fail_before_any_network_call() -> None:
    transport = ScriptedTransport([])
    client = SystemOneClient(transport=transport, base_url="https://example.test")

    with pytest.raises(ContractError):
        await client.ask(state="s", questions=[])

    assert transport.calls == []


async def test_http_400_is_permanent_and_not_retried() -> None:
    transport = ScriptedTransport([_response(400, _fixture("error_400_empty_questions_response"))])
    client = SystemOneClient(transport=transport, base_url="https://example.test")

    with pytest.raises(PermanentProviderError):
        await client.ask(state="s", questions=[_noul_question()])

    assert len(transport.calls) == 1


async def test_429_honours_retry_after_then_succeeds() -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    transport = ScriptedTransport(
        [
            _response(
                429,
                {"error": {"message": "user_concurrent", "retry_after_s": 2.5}},
            ),
            _response(200, _fixture("noul_response")),
        ]
    )
    client = SystemOneClient(transport=transport, base_url="https://example.test", sleep=fake_sleep)

    result = await client.ask(state="s", questions=[_noul_question()])

    assert result.noul("upset_likely") == pytest.approx(0.02825084428381916)
    assert sleeps == [2.5]
    assert len(transport.calls) == 2


async def test_503_gives_up_after_two_retries() -> None:
    async def fake_sleep(seconds: float) -> None:
        return None

    transport = ScriptedTransport(
        [_response(503, {"error": {"message": "queue_timeout", "retry_after_s": 1}})] * 3
    )
    client = SystemOneClient(transport=transport, base_url="https://example.test", sleep=fake_sleep)

    with pytest.raises(SystemOneThrottled):
        await client.ask(state="s", questions=[_noul_question()])

    assert len(transport.calls) == 3


async def test_502_backs_off_exponentially() -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    transport = ScriptedTransport(
        [
            _response(502, {"error": {"message": "replica_unavailable"}}),
            _response(200, _fixture("noul_response")),
        ]
    )
    client = SystemOneClient(
        transport=transport,
        base_url="https://example.test",
        sleep=fake_sleep,
        backoff_s=0.5,
    )

    await client.ask(state="s", questions=[_noul_question()])

    assert sleeps == [0.5]


async def test_413_shrinks_the_payload_once() -> None:
    transport = ScriptedTransport(
        [
            _fixture("limit_413_payload") and _response(413, {"detail": "too large"}),
            _response(200, _fixture("noul_response")),
        ]
    )
    client = SystemOneClient(transport=transport, base_url="https://example.test")

    await client.ask(state="x" * 20_000, questions=[_noul_question()])

    first_state = transport.calls[0]["state"]
    second_state = transport.calls[1]["state"]
    assert len(second_state) < len(first_state)
    assert len(second_state) <= max(1, len(first_state) // 2)


async def test_413_twice_is_a_payload_error() -> None:
    transport = ScriptedTransport(
        [_response(413, {"detail": "too large"}), _response(413, {"detail": "still too large"})]
    )
    client = SystemOneClient(transport=transport, base_url="https://example.test")

    with pytest.raises(SystemOnePayloadTooLarge):
        await client.ask(state="x" * 20_000, questions=[_noul_question()])


async def test_500_is_never_retried() -> None:
    transport = ScriptedTransport([_response(500, {"error": {"message": "input limit"}})])
    client = SystemOneClient(transport=transport, base_url="https://example.test")

    with pytest.raises(SystemOneInputLimit):
        await client.ask(state="s", questions=[_noul_question()])

    assert len(transport.calls) == 1


async def test_concurrency_never_exceeds_four() -> None:
    transport = ScriptedTransport([_response(200, _fixture("noul_response"))] * 8)
    client = SystemOneClient(
        transport=transport,
        base_url="https://example.test",
        max_concurrency=4,
    )

    await asyncio.gather(
        *(client.ask(state=f"s{index}", questions=[_noul_question()]) for index in range(8))
    )

    assert client.max_in_flight <= 4
    assert client.in_flight == 0


def test_budgeter_drops_evidence_and_records_ids() -> None:
    budgeter = PayloadBudgeter(max_tokens=300, max_bytes=1_000_000)
    evidence = [(f"ev{index}", "y" * 400) for index in range(10)]

    payload = budgeter.fit(
        model="decision.vllm-sr/d3-mini",
        preamble="Preview",
        evidence=evidence,
        questions=[_noul_question()],
    )

    assert payload.truncated is True
    assert payload.dropped_evidence_ids
    assert payload.estimated_tokens <= 300
    assert payload.body_bytes <= 1_000_000
    # Evidence is dropped from the tail, so the newest block goes first.
    assert payload.dropped_evidence_ids[0] == "ev9"


def test_budgeter_refuses_questions_that_cannot_fit() -> None:
    budgeter = PayloadBudgeter(max_tokens=5)

    with pytest.raises(SystemOnePayloadTooLarge):
        budgeter.fit(
            model="decision.vllm-sr/d3-mini",
            preamble="Preview " * 100,
            evidence=[],
            questions=[_noul_question()],
        )


async def test_snapshot_is_written_without_authorization(tmp_path: Path) -> None:
    transport = ScriptedTransport([_response(200, _fixture("noul_response"))])
    client = SystemOneClient(
        transport=transport,
        base_url="https://example.test",
        api_key="secret-key",
        snapshot_dir=tmp_path / "snapshots",
    )

    await client.ask(state="s", questions=[_noul_question()], snapshot_tag="game-1")

    files = list((tmp_path / "snapshots").glob("game-1*.json"))
    assert len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert "secret-key" not in body
    assert '"status": 200' in body
