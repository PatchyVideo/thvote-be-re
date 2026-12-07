"""Boundary normalization for optional, client-controlled telemetry."""

import json


def _text(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    # PostgreSQL text cannot store NUL or unpaired surrogate code points.
    if "\x00" in value:
        return None
    value = value[:limit]
    try:
        value.encode("utf-8")
    except UnicodeError:
        return None
    return value


def normalize_device_id(value: object) -> str | None:
    # Preserve the existing raw-submit VARCHAR(1024) bound.
    if not isinstance(value, str) or len(value) > 1024:
        return None
    return _text(value, 1024)


def normalize_fill_duration(value: object) -> int | None:
    # Milliseconds are stored as a signed PostgreSQL INTEGER.
    if type(value) is int and 0 <= value <= 2**31 - 1:
        return value
    return None


def build_client_env(raw: object, user_agent: str | None) -> dict[str, str] | None:
    """Record bounded telemetry; only take UA from the actual request."""
    env: dict[str, str] = {}
    ua = _text(user_agent, 512)
    if ua:
        env["ua"] = ua

    try:
        if (
            isinstance(raw, str)
            and len(raw) <= 2048
            and len(raw.encode("utf-8")) <= 2048
        ):
            raw = json.loads(raw)
        if (
            isinstance(raw, dict)
            and len(
                json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
            ) <= 2048
        ):
            for key in ("tz", "screen", "lang"):
                value = _text(raw.get(key), 128)
                if value:
                    env[key] = value
    except (ValueError, TypeError, RecursionError):
        pass  # Optional malformed telemetry is ignored, not a ballot gate.
    return env or None
