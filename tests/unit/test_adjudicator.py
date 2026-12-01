"""P6.6: blinded adjudicator prompt and quote enforcement."""

from __future__ import annotations

import json

from cfb_upset.adapters.llm import LlmClient
from cfb_upset.adapters.transport import FixtureTransport
from cfb_upset.agents.adjudicator import (
    Adjudicator,
    anonymise_passages,
    build_adjudication_prompt,
)
from cfb_upset.contracts import Adjudication


def _response(content: str) -> dict[str, object]:
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }


def _client(transport: FixtureTransport) -> LlmClient:
    return LlmClient(transport, base_url="https://arc.example", api_key="k")


def test_anonymise_passages_drops_blanks_and_is_deterministic() -> None:
    first = anonymise_passages(["  alpha  ", "", "beta", "gamma"], seed=7)
    second = anonymise_passages(["  alpha  ", "", "beta", "gamma"], seed=7)

    assert first == second
    assert set(first) == {"alpha", "beta", "gamma"}


def test_prompt_contains_only_anonymised_lettered_passages() -> None:
    prompt = build_adjudication_prompt(
        claim="Away teams on short rest",
        rule_text="rest_days_away le 5",
        passages=["first passage", "second passage"],
    )

    assert "Passage A:" in prompt
    assert "Passage B:" in prompt
    assert "first passage" in prompt and "second passage" in prompt
    # No source/agent identifiers are present because the builder never gets them.
    assert "spec-" not in prompt
    assert "evidence" not in prompt.lower()


async def test_adjudicator_call_is_blinded_and_maps_hold() -> None:
    transport = FixtureTransport().add(
        "/chat/completions",
        _response(json.dumps({"choice": "HOLD", "quote": None, "reasoning": "supported"})),
    )
    adjudicator = Adjudicator(_client(transport))

    result = await adjudicator.adjudicate(
        claim="Away teams on short rest",
        rule_text="rest_days_away le 5",
        passages=["Short rest reduces recovery time."],
    )

    assert result.adjudication is Adjudication.HOLD
    messages = json.dumps(transport.calls[0].payload["messages"])
    assert "spec-" not in messages
    assert "GLM" not in messages and "gpt-oss" not in messages
    assert "Short rest reduces recovery time." in messages


async def test_not_hold_without_quote_is_downgraded_to_unknown() -> None:
    transport = FixtureTransport().add(
        "/chat/completions",
        _response(json.dumps({"choice": "NOT_HOLD", "quote": None})),
    )
    adjudicator = Adjudicator(_client(transport))

    result = await adjudicator.adjudicate(
        claim="claim",
        rule_text="rule",
        passages=["passage"],
    )

    assert result.adjudication is Adjudication.UNKNOWN
    assert result.quote is None
    assert "no contradicting quote" in (result.rationale or "")


async def test_not_hold_with_quote_is_kept() -> None:
    quote = "The away team had a full bye week before the game."
    transport = FixtureTransport().add(
        "/chat/completions",
        _response(json.dumps({"choice": "NOT_HOLD", "quote": quote})),
    )
    adjudicator = Adjudicator(_client(transport))

    result = await adjudicator.adjudicate(
        claim="claim",
        rule_text="rule",
        passages=[quote],
    )

    assert result.adjudication is Adjudication.NOT_HOLD
    assert result.quote == quote


async def test_unknown_maps_through() -> None:
    transport = FixtureTransport().add(
        "/chat/completions",
        _response(json.dumps({"choice": "UNKNOWN"})),
    )
    adjudicator = Adjudicator(_client(transport))

    result = await adjudicator.adjudicate(claim="c", rule_text="r", passages=[])

    assert result.adjudication is Adjudication.UNKNOWN
