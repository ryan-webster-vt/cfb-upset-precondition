"""VT ARC ``systemone`` decision-model adapter (P8.2).

The d3-mini model is a *decision* model, not a chat model: it accepts a state
plus a mapping of typed questions and returns probabilities. The wire contract
is frozen in ``tests/fixtures/systemone`` (captured 2026-11-22), so this adapter
is tested entirely offline against those fixtures.

Operating envelope enforced here:

* a process-wide semaphore of four in-flight requests (the service's per-user
  limit; a fifth concurrent request returns ``429 user_concurrent``);
* a deterministic payload budgeter (8,192 tokens per question, 8 MiB body);
* local validation before any network call;
* the §4.9.1 retry matrix: 429/503 honour ``retry_after_s``, 502 backs off
  exponentially, 413 shrinks exactly once, 500 is never retried.
"""

from __future__ import annotations

import asyncio
import json
import threading
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from cfb_upset.adapters.transport import HttpTransport, Transport, TransportResponse
from cfb_upset.config import get_settings
from cfb_upset.errors import (
    ContractError,
    PermanentProviderError,
    SystemOneError,
    SystemOneInputLimit,
    SystemOneOverloaded,
    SystemOnePayloadTooLarge,
    SystemOneThrottled,
    TransientProviderError,
)
from cfb_upset.ids import Clock, SystemClock
from cfb_upset.observability.budget import Budget

QuestionType = Literal["noul", "choice", "score"]

#: Conservative English ratio. The probe measured ~6,091 tokens for a
#: 30,000-character state (~4.9 chars/token); 4.0 rounds in the safe direction.
CHARS_PER_TOKEN = 4.0
#: Room reserved for the JSON envelope (model, question names, instructions).
BODY_OVERHEAD_BYTES = 4096

_SEMAPHORES: weakref.WeakKeyDictionary[Any, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _loop_semaphore(limit: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _SEMAPHORES.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(limit)
        _SEMAPHORES[loop] = semaphore
    return semaphore


def reset_semaphores() -> None:
    """Test hook: forget per-loop semaphores between isolated runs."""

    _SEMAPHORES.clear()


@dataclass(frozen=True)
class SystemOneQuestion:
    name: str
    type: QuestionType
    instructions: str
    criteria: Mapping[str, str] | Sequence[str] | None = None

    def validate(self) -> None:
        if not self.name.strip():
            raise ContractError("a question name must not be empty")
        if not self.instructions.strip():
            raise ContractError(f"question {self.name!r} needs instructions")
        if self.type == "noul":
            if self.criteria is not None:
                raise ContractError("a 'noul' question does not take criteria")
        elif self.type == "choice":
            if not isinstance(self.criteria, Mapping) or not self.criteria:
                raise ContractError("a 'choice' question needs a criteria mapping")
        elif self.type == "score":
            if (
                not isinstance(self.criteria, Sequence)
                or isinstance(self.criteria, str)
                or len(self.criteria) < 2
                or len(self.criteria) > 10
            ):
                raise ContractError("a 'score' question needs 2-10 ordered criteria")
        else:  # pragma: no cover - Literal is enforced by pydantic/dataclass users
            raise ContractError(f"unknown question type {self.type!r}")

    def to_payload(self) -> dict[str, Any]:
        self.validate()
        payload: dict[str, Any] = {"type": self.type, "instructions": self.instructions}
        if self.criteria is not None:
            payload["criteria"] = (
                dict(self.criteria) if isinstance(self.criteria, Mapping) else list(self.criteria)
            )
        return payload


@dataclass(frozen=True)
class SystemOneAnswer:
    name: str
    type: str
    noul: float | None = None
    choice: str | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None
    score: float | None = None
    legend: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AttemptRecord:
    attempt: int
    status_code: int
    reason: str
    wait_s: float = 0.0
    outcome: str = "retry"


@dataclass(frozen=True)
class BudgetedPayload:
    model: str
    state: str
    questions: dict[str, dict[str, Any]]
    truncated: bool
    dropped_evidence_ids: tuple[str, ...]
    estimated_tokens: int
    body_bytes: int


@dataclass(frozen=True)
class SystemOneResult:
    model: str
    answers: dict[str, SystemOneAnswer]
    usage: dict[str, int]
    request_payload: dict[str, Any]
    response_body: dict[str, Any]
    attempts: tuple[AttemptRecord, ...] = ()
    truncated: bool = False
    dropped_evidence_ids: tuple[str, ...] = ()

    def answer(self, name: str) -> SystemOneAnswer:
        try:
            return self.answers[name]
        except KeyError as exc:
            raise ContractError(f"systemone response is missing answer {name!r}") from exc

    def noul(self, name: str) -> float:
        value = self.answer(name).noul
        if value is None:
            raise ContractError(f"answer {name!r} is not a 'noul' probability")
        return value


class PayloadBudgeter:
    """Deterministically fit a state and its questions inside the envelope."""

    def __init__(
        self,
        *,
        max_tokens: int = 8192,
        max_bytes: int = 8_388_608,
        chars_per_token: float = CHARS_PER_TOKEN,
    ) -> None:
        self.max_tokens = max_tokens
        self.max_bytes = max_bytes
        self.chars_per_token = chars_per_token

    def fit(
        self,
        *,
        model: str,
        preamble: str,
        evidence: Sequence[tuple[str, str]] = (),
        questions: Sequence[SystemOneQuestion],
    ) -> BudgetedPayload:
        for question in questions:
            question.validate()
        if not questions:
            raise ContractError("at least one question is required")
        question_payload = {question.name: question.to_payload() for question in questions}
        question_chars = len(json.dumps(question_payload, separators=(",", ":")))

        blocks = list(evidence)
        dropped: list[str] = []
        truncated = False
        while True:
            state = _compose_state(preamble, blocks)
            body = {"model": model, "state": state, "questions": question_payload}
            encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
            tokens = int((len(state) + question_chars) / self.chars_per_token) + 1
            if tokens <= self.max_tokens and len(encoded) <= self.max_bytes:
                return BudgetedPayload(
                    model=model,
                    state=state,
                    questions=question_payload,
                    truncated=truncated,
                    dropped_evidence_ids=tuple(dropped),
                    estimated_tokens=tokens,
                    body_bytes=len(encoded),
                )
            if blocks:
                _evidence_id, _ = blocks.pop()
                dropped.append(_evidence_id)
                truncated = True
                continue
            # No evidence left: shrink the preamble itself.
            target_chars = min(
                int(self.max_tokens * self.chars_per_token),
                self.max_bytes - BODY_OVERHEAD_BYTES - question_chars,
            )
            if target_chars <= 0:
                raise SystemOnePayloadTooLarge(
                    "questions alone exceed the systemone payload budget",
                    provider="systemone",
                )
            shortened = _shorten(preamble, target_chars)
            if shortened == state:
                raise SystemOnePayloadTooLarge(
                    "state cannot be reduced below the systemone payload budget",
                    provider="systemone",
                )
            preamble = shortened
            truncated = True


def _compose_state(preamble: str, evidence: Sequence[tuple[str, str]]) -> str:
    if not evidence:
        return preamble.strip()
    lines = [preamble.strip(), ""]
    for evidence_id, text in evidence:
        lines.append(f"[{evidence_id}] {text.strip()}")
    return "\n".join(lines).strip()


def _shorten(text: str, target_chars: int) -> str:
    if len(text) <= target_chars:
        return text
    cut = text[:target_chars]
    boundary = max(cut.rfind("\n"), cut.rfind(" "))
    if boundary > target_chars // 2:
        cut = cut[:boundary]
    return cut.rstrip()


class SystemOneClient:
    """Async client with one process-wide concurrency cap and no secrets in logs."""

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        endpoint: str | None = None,
        clock: Clock | None = None,
        timeout_s: float = 45.0,
        max_concurrency: int = 4,
        budgeter: PayloadBudgeter | None = None,
        budget: Budget | None = None,
        snapshot_dir: str | Path | None = None,
        max_retries: int = 2,
        backoff_s: float = 0.5,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.vt_arc_base_url).rstrip("/")
        self.api_key = (
            api_key
            if api_key is not None
            else (settings.vt_arc_api_key.get_secret_value() if settings.vt_arc_api_key else None)
        )
        self.model = model or settings.vt_arc_decision_model
        self.endpoint = endpoint or settings.vt_arc_decision_endpoint
        self.clock = clock or SystemClock()
        self.timeout_s = timeout_s
        self.max_concurrency = max(1, max_concurrency)
        self.budgeter = budgeter or PayloadBudgeter(
            max_tokens=settings.systemone_max_input_tokens,
            max_bytes=settings.systemone_max_request_bytes,
        )
        self.budget = budget
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else None
        self.max_retries = max(0, max_retries)
        self.backoff_s = backoff_s
        self._sleep = sleep or asyncio.sleep
        self._transport = transport
        self._lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0

    # -- public ------------------------------------------------------------
    async def ask(
        self,
        *,
        state: str,
        questions: Sequence[SystemOneQuestion],
        preamble: str = "",
        evidence: Sequence[tuple[str, str]] = (),
        snapshot_tag: str | None = None,
    ) -> SystemOneResult:
        if self.budget is not None:
            self.budget.check("scoring")
        payload = self.budgeter.fit(
            model=self.model,
            preamble=preamble or state,
            evidence=evidence,
            questions=questions,
        )
        attempts: list[AttemptRecord] = []
        shrunk = False
        index = 0
        while True:
            status, body, headers = await self._post(payload, snapshot_tag, attempt=index)
            reason = _error_message(body)
            if status == 200:
                answer_map = self._validate_response(body)
                usage = _usage(body)
                if self.budget is not None and sum(usage.values()):
                    self.budget.consume_tokens(sum(usage.values()), phase="scoring")
                attempts.append(AttemptRecord(index, status, reason, outcome="ok"))
                return SystemOneResult(
                    model=str(body.get("model") or self.model),
                    answers=answer_map,
                    usage=usage,
                    request_payload=_request_body(payload),
                    response_body=body,
                    attempts=tuple(attempts),
                    truncated=payload.truncated,
                    dropped_evidence_ids=payload.dropped_evidence_ids,
                )
            if status == 413:
                if not shrunk:
                    payload = self._shrink(payload)
                    shrunk = True
                    attempts.append(AttemptRecord(index, status, reason, outcome="shrink"))
                    continue
                raise SystemOnePayloadTooLarge(
                    f"systemone rejected the payload twice: {reason}", provider="systemone"
                )
            if status in {429, 503}:
                wait_s = _retry_after(body, headers, default=1.0)
                if index >= self.max_retries:
                    attempts.append(AttemptRecord(index, status, reason, wait_s, "give_up"))
                    raise SystemOneThrottled(
                        f"systemone {'throttled' if status == 429 else 'queue_timeout'}: {reason}",
                        retry_after_s=wait_s,
                        status_code=status,
                    )
                attempts.append(AttemptRecord(index, status, reason, wait_s, "retry"))
                await self._sleep(wait_s)
                index += 1
                continue
            if status == 502:
                wait_s = self.backoff_s * (2**index)
                if index >= self.max_retries:
                    attempts.append(AttemptRecord(index, status, reason, wait_s, "give_up"))
                    raise SystemOneOverloaded(
                        f"systemone replica_unavailable: {reason}", provider="systemone"
                    )
                attempts.append(AttemptRecord(index, status, reason, wait_s, "retry"))
                await self._sleep(wait_s)
                index += 1
                continue
            if status == 500:
                attempts.append(AttemptRecord(index, status, reason, outcome="input_limit"))
                raise SystemOneInputLimit(
                    f"systemone input limit: {reason}", status_code=500, provider="systemone"
                )
            if status == 400:
                attempts.append(AttemptRecord(index, status, reason, outcome="contract"))
                raise PermanentProviderError(
                    f"systemone rejected the request: {reason}",
                    status_code=400,
                    provider="systemone",
                )
            attempts.append(AttemptRecord(index, status, reason, outcome="transient"))
            if status >= 500 and index < self.max_retries:
                wait_s = self.backoff_s * (2**index)
                await self._sleep(wait_s)
                index += 1
                continue
            raise TransientProviderError(
                f"systemone returned HTTP {status}: {reason}",
                status_code=status,
                provider="systemone",
            )

    async def noul(
        self,
        *,
        instructions: str,
        state: str = "",
        preamble: str = "",
        evidence: Sequence[tuple[str, str]] = (),
        name: str = "upset_likely",
        snapshot_tag: str | None = None,
    ) -> float:
        result = await self.ask(
            state=state,
            questions=[SystemOneQuestion(name=name, type="noul", instructions=instructions)],
            preamble=preamble,
            evidence=evidence,
            snapshot_tag=snapshot_tag,
        )
        return result.noul(name)

    # -- internals ---------------------------------------------------------
    async def _post(
        self,
        payload: BudgetedPayload,
        snapshot_tag: str | None,
        *,
        attempt: int,
    ) -> tuple[int, dict[str, Any], Mapping[str, str]]:
        body = _request_body(payload)
        semaphore = _loop_semaphore(self.max_concurrency)
        async with semaphore:
            with self._lock:
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                response = await self._transport_or_default().post(
                    f"{self.base_url}{self.endpoint}",
                    payload=body,
                    headers=self._headers(),
                )
            finally:
                with self._lock:
                    self.in_flight -= 1
        parsed = _json_body(response)
        self._snapshot(
            snapshot_tag=snapshot_tag,
            attempt=attempt,
            request=body,
            response=_json_body(response),
            status=response.status_code,
        )
        return response.status_code, parsed, response.headers

    def _shrink(self, payload: BudgetedPayload) -> BudgetedPayload:
        shortened = _shorten(payload.state, max(1, len(payload.state) // 2))
        body = {
            "model": self.model,
            "state": shortened,
            "questions": payload.questions,
        }
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        return BudgetedPayload(
            model=payload.model,
            state=shortened,
            questions=payload.questions,
            truncated=True,
            dropped_evidence_ids=payload.dropped_evidence_ids,
            estimated_tokens=max(1, int(len(shortened) / self.budgeter.chars_per_token) + 1),
            body_bytes=len(encoded),
        )

    def _validate_response(self, body: Mapping[str, Any]) -> dict[str, SystemOneAnswer]:
        answers = body.get("answers")
        if not isinstance(answers, Mapping) or not answers:
            raise SystemOneError("systemone response has no answers", provider="systemone")
        parsed: dict[str, SystemOneAnswer] = {}
        for name, raw in answers.items():
            if not isinstance(raw, Mapping):
                raise SystemOneError(f"answer {name!r} is not an object", provider="systemone")
            answer_type = str(raw.get("type") or "")
            if answer_type == "noul":
                value = _probability(raw.get("noul"), f"answers.{name}.noul")
                parsed[name] = SystemOneAnswer(name=name, type=answer_type, noul=value)
            elif answer_type == "choice":
                choice = raw.get("choice")
                if not isinstance(choice, str) or not choice:
                    raise SystemOneError(f"answer {name!r} has no choice", provider="systemone")
                probabilities = _probabilities(raw.get("probabilities"), name)
                parsed[name] = SystemOneAnswer(
                    name=name,
                    type=answer_type,
                    choice=choice,
                    probabilities=probabilities,
                    confidence=_optional_probability(raw.get("confidence")),
                )
            elif answer_type == "score":
                score = raw.get("score")
                try:
                    score_value = float(score)
                except (TypeError, ValueError) as exc:
                    raise SystemOneError(
                        f"answer {name!r} has a non-numeric score", provider="systemone"
                    ) from exc
                legend_raw = raw.get("legend") or {}
                legend = {str(key): str(value) for key, value in legend_raw.items()}
                parsed[name] = SystemOneAnswer(
                    name=name,
                    type=answer_type,
                    score=score_value,
                    legend=legend,
                    probabilities=_probabilities(raw.get("probabilities"), name),
                    confidence=_optional_probability(raw.get("confidence")),
                )
            else:
                raise SystemOneError(
                    f"answer {name!r} has unknown type {answer_type!r}", provider="systemone"
                )
        return parsed

    def _snapshot(
        self,
        *,
        snapshot_tag: str | None,
        attempt: int,
        request: Mapping[str, Any],
        response: Mapping[str, Any],
        status: int,
    ) -> None:
        if self.snapshot_dir is None:
            return
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        tag = (snapshot_tag or self.clock.now().strftime("%Y%m%dT%H%M%S%f")).replace("/", "-")
        path = self.snapshot_dir / f"{tag}.attempt{attempt}.json"
        path.write_text(
            json.dumps(
                {"status": status, "request": request, "response": response},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    def _transport_or_default(self) -> Transport:
        if self._transport is None:
            self._transport = HttpTransport(base_url=self.base_url, provider="systemone")
        return self._transport

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            return {}
        return {"Authorization": f"Bearer {self.api_key}"}

    def redacted_summary(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "api_key_configured": bool(self.api_key),
            "max_concurrency": self.max_concurrency,
            "max_in_flight": self.max_in_flight,
        }


# -- helpers ---------------------------------------------------------------
def _request_body(payload: BudgetedPayload) -> dict[str, Any]:
    return {"model": payload.model, "state": payload.state, "questions": payload.questions}


def _json_body(response: TransportResponse) -> dict[str, Any]:
    try:
        body = json.loads(response.content.decode("utf-8"))
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _usage(body: Mapping[str, Any]) -> dict[str, int]:
    usage = body.get("usage") or {}
    return {
        str(key): int(value)
        for key, value in usage.items()
        if isinstance(value, int | float) and not isinstance(value, bool)
    }


def _error_message(body: Mapping[str, Any]) -> str:
    error = body.get("error")
    if isinstance(error, Mapping):
        return str(error.get("message") or error.get("code") or "systemone error")
    if isinstance(error, str):
        return error
    return ""


def _retry_after(body: Mapping[str, Any], headers: Mapping[str, str], *, default: float) -> float:
    error = body.get("error")
    if isinstance(error, Mapping) and error.get("retry_after_s") is not None:
        try:
            return max(0.0, float(error["retry_after_s"]))
        except (TypeError, ValueError):
            pass
    for key, value in (headers or {}).items():
        if key.lower() == "retry-after":
            try:
                return max(0.0, float(value))
            except (TypeError, ValueError):
                break
    return default


def _probability(value: Any, label: str) -> float:
    try:
        probability = float(value)
    except (TypeError, ValueError) as exc:
        raise SystemOneError(f"{label} is not numeric", provider="systemone") from exc
    if not 0.0 <= probability <= 1.0:
        raise SystemOneError(f"{label} is outside [0, 1]", provider="systemone")
    return probability


def _optional_probability(value: Any) -> float | None:
    if value is None:
        return None
    return _probability(value, "confidence")


def _probabilities(value: Any, name: str) -> dict[str, float]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(key): _probability(item, f"answers.{name}.probabilities.{key}")
        for key, item in value.items()
    }


__all__ = [
    "AttemptRecord",
    "BudgetedPayload",
    "CHARS_PER_TOKEN",
    "PayloadBudgeter",
    "QuestionType",
    "SystemOneAnswer",
    "SystemOneClient",
    "SystemOneQuestion",
    "SystemOneResult",
    "reset_semaphores",
]
