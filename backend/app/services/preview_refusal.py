"""Tells an answer that refuses to draw from one that only failed."""

import re

BLOCKED_FINISH_REASONS = frozenset(
    ("SAFETY", "IMAGE_SAFETY", "PROHIBITED_CONTENT", "IMAGE_PROHIBITED_CONTENT")
)
REFUSAL_MARK = "REFUSED:"
REASON_LENGTH = 300


class PreviewRefused(Exception):
    """The model will not draw what the note asks."""


def _given_reason(payload: dict, note: str | None) -> str | None:
    feedback = payload.get("promptFeedback")
    blocked = feedback.get("blockReason") if isinstance(feedback, dict) else None
    candidates = payload.get("candidates")
    candidate = candidates[0] if isinstance(candidates, list) and candidates else None
    candidate = candidate if isinstance(candidate, dict) else {}
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    parts = [part for part in parts if isinstance(part, dict)] if isinstance(parts, list) else []
    if any(
        isinstance(part.get("inlineData"), dict) and part["inlineData"].get("data")
        for part in parts
    ):
        return None
    if isinstance(blocked, str) and blocked:
        return blocked
    if candidate.get("finishReason") in BLOCKED_FINISH_REASONS:
        return candidate["finishReason"]
    answer = "".join(part["text"] for part in parts if isinstance(part.get("text"), str)).strip()
    if note and answer.startswith(REFUSAL_MARK):
        return answer.removeprefix(REFUSAL_MARK).strip() or REFUSAL_MARK
    return None


def refusal_reason(payload: object, note: str | None) -> str | None:
    """The reason to keep with the call, or None.

    It is the model's text and can quote part of the note: only an exact copy of the
    whole note, in any letter case, is replaced.
    """
    reason = _given_reason(payload, note) if isinstance(payload, dict) else None
    if reason is None:
        return None
    if note:
        reason = re.sub(re.escape(note), "[note]", reason, flags=re.IGNORECASE)
    return reason[:REASON_LENGTH]
