from __future__ import annotations

import json
import time
from typing import Annotated, Any

import httpx
from pydantic import BaseModel, BeforeValidator, Field

from app.ai.interfaces import (
    AnalysisProviderRequest,
    AnalysisProviderResult,
    EmbeddingProviderRequest,
    EmbeddingProviderResult,
)
from app.models import DecisionType
from app.settings import require_openai_settings


ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "decision": {
            "type": "string",
            "enum": ["likely_allowed", "conditional", "restricted", "unknown"],
        },
        "summary": {"type": "string"},
        "required_permits": {"type": "array", "items": {"type": "string"}},
        "follow_up_questions": {"type": "array", "items": {"type": "string"}},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "matched_use_term": {"type": "string"},
        "unlisted_use_determination": {"type": "boolean"},
    },
    "required": [
        "decision",
        "summary",
        "required_permits",
        "follow_up_questions",
        "warnings",
    ],
}

# 429 is excluded: retrying rate-limit errors wastes quota and delays the deterministic fallback.
# Transient server errors (5xx) are still worth retrying.
_RETRYABLE_STATUS_CODES = {500, 502, 503, 504}
_MAX_ATTEMPTS = 3


# Tied to what the excerpts show, because a model asked only "how sure are you?" says 0.9 to everything.
CONFIDENCE_INSTRUCTIONS = (
    "confidence is a number from 0 to 1: how well the excerpts prove your decision, judged "
    "after you have decided. Never change the decision because of it.\n"
    "  0.90-1.00 — a list or table row names this exact use and gives its status for the identified district.\n"
    "  0.75-0.89 — a row or definition plainly covers the use without naming it, and its status for the district is clear.\n"
    "  0.60-0.74 — you had to interpret: a broader category, a definition that partly fits, or a rule split across excerpts.\n"
    "  0.30-0.59 — the district's own list or column is missing, cut off or hard to read, excerpts "
    "conflict, or you relied on something being absent from a list you may not have in full.\n"
    "  below 0.30 — the decision is 'unknown'."
)


def parse_confidence(value: Any) -> float:
    """The model's confidence, or 0.5 (shown as "Needs review") when it gives none we can read."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.5
    return number if 0 <= number <= 1 else 0.5


def _as_list(value: Any) -> Any:
    if value is None:
        return []
    return [value] if isinstance(value, str) else value


_Texts = Annotated[list[str], BeforeValidator(_as_list)]


class _ModelReply(BaseModel):
    decision: DecisionType
    summary: str = Field(min_length=1)
    required_permits: _Texts = []
    follow_up_questions: _Texts = []
    warnings: _Texts = []
    unlisted_use_determination: bool | None = None
    confidence: Any = None


_UNLISTED_USE_SUMMARY = (
    "The ordinance text we found does not list this use. Only the planning office can decide "
    "whether it is similar enough to a listed one, so we cannot say if it is allowed."
)


def parse_analysis_payload(payload: dict[str, Any]) -> AnalysisProviderResult:
    """Read a model's reply, or raise so that the next provider is asked."""
    reply = _ModelReply.model_validate(json.loads(payload["choices"][0]["message"]["content"]))
    # A use the model flags as unlisted cannot be classified under a broader row: a similar-use
    # determination is only the jurisdiction's to make. Its summary and permits go too, because
    # they argue for the decision that was dropped.
    if reply.unlisted_use_determination and reply.decision != "unknown":
        reply = reply.model_copy(
            update={
                "decision": "unknown",
                "summary": _UNLISTED_USE_SUMMARY,
                "required_permits": [],
                "warnings": [*reply.warnings, "The proposed use is not listed in the permitted-use text we found."],
            }
        )
    return AnalysisProviderResult(
        decision=reply.decision,
        summary=reply.summary,
        required_permits=reply.required_permits,
        follow_up_questions=reply.follow_up_questions,
        warnings=reply.warnings,
        confidence=parse_confidence(reply.confidence),
    )


# While a person waits, a provider that asks for a longer pause than this counts as down.
QUICK_ATTEMPTS = 2
QUICK_RETRY_WAIT = 10.0


def _post_with_retry(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
    *,
    extra_retry_statuses: set[int] | None = None,
    max_attempts: int = _MAX_ATTEMPTS,
    max_retry_wait: float = float("inf"),
) -> dict[str, Any]:
    # Analysis (user-facing) path keeps the default behaviour: 429 is NOT retried so
    # we fail fast to the deterministic fallback. Batch paths (e.g. embedding reindex)
    # can opt into retrying 429 by passing extra_retry_statuses={429}.
    retry_statuses = _RETRYABLE_STATUS_CODES | (extra_retry_statuses or set())
    last_exc: Exception = RuntimeError("No attempts made")
    retry_after_seconds = 0.0
    for attempt in range(max_attempts):
        if attempt > 0:
            time.sleep(max(2**attempt, retry_after_seconds))
        try:
            response = httpx.post(url, headers=headers, json=body, timeout=timeout)
            if response.status_code in retry_statuses:
                retry_after_seconds = _retry_after_seconds(response)
                last_exc = httpx.HTTPStatusError(
                    f"HTTP {response.status_code}: {_error_detail(response)}",
                    request=response.request,
                    response=response,
                )
                if retry_after_seconds > max_retry_wait:
                    break
                continue
            response.raise_for_status()
            return response.json()
        except httpx.TimeoutException as exc:
            last_exc = exc
            if timeout > max_retry_wait:
                break  # a person already waited that long: try the next provider (#550)
    raise RuntimeError(
        f"OpenAI request failed after {attempt + 1} attempts: {last_exc}"
    ) from last_exc


def _error_detail(response: httpx.Response) -> str:
    """Return a short human-readable reason from an error response body.

    Gemini/OpenAI 429s carry the exceeded quota name (e.g. per-minute vs per-day)
    in the body; surfacing it turns an opaque 'HTTP 429' into an actionable warning.
    """
    try:
        message = response.json().get("error", {}).get("message", "")
    except Exception:
        message = ""
    if not message:
        message = response.text
    return message.strip().replace("\n", " ")[:300]


def _retry_after_seconds(response: httpx.Response) -> float:
    """Seconds to wait before the next retry.

    Prefers the Retry-After header (delta-seconds); falls back to Gemini's
    `retryDelay` hint inside error.details (e.g. "27s"). Returns 0.0 if neither
    is present.
    """
    raw = response.headers.get("retry-after", "")
    try:
        header_seconds = max(0.0, float(raw))
    except (TypeError, ValueError):
        header_seconds = 0.0
    if header_seconds:
        return header_seconds

    try:
        details = response.json().get("error", {}).get("details", [])
    except Exception:
        return 0.0
    for detail in details:
        delay = detail.get("retryDelay") if isinstance(detail, dict) else None
        if isinstance(delay, str) and delay.endswith("s"):
            try:
                return max(0.0, float(delay[:-1]))
            except ValueError:
                continue
    return 0.0


class OpenAIEmbeddingProvider:
    name = "openai"

    def embed(self, request: EmbeddingProviderRequest) -> EmbeddingProviderResult:
        settings = require_openai_settings()
        if not request.texts:
            return EmbeddingProviderResult(embeddings=[])

        payload = _post_with_retry(
            url=f"{settings.openai_base_url}/embeddings",
            headers={
                "Authorization": f"Bearer {settings.openai_api_key}",
                "Content-Type": "application/json",
            },
            body={
                "model": settings.embedding_model,
                "input": request.texts,
                "encoding_format": "float",
            },
            timeout=settings.openai_timeout_seconds,
        )
        data = payload.get("data", [])
        embeddings = [
            item.get("embedding", [])
            for item in sorted(data, key=lambda item: item.get("index", 0))
        ]
        return EmbeddingProviderResult(embeddings=embeddings)
