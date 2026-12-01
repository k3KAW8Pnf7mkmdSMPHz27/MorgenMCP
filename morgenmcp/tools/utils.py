"""Utility functions for MCP tools."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable, Coroutine, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any

from fastmcp.exceptions import ToolError
from pydantic import MISSING

from morgenmcp.models import (
    Alert,
    Location,
    MorgenAPIError,
    NDay,
    OffsetTrigger,
    Participant,
    ParticipantRoles,
    RecurrenceRule,
)
from morgenmcp.tools.id_registry import IDNotFoundError, resolve_id
from morgenmcp.validators import (
    ValidationError,
    validate_alert_offset,
    validate_recurrence_rule,
)

# Cap concurrent Morgen API calls issued by a single tool invocation. Batch
# tools fan out one request per item; unbounded gather would fire them all at
# once and trip Morgen's rate limiter on large batches.
#
# Re-audited against rate-limits.mdx (API key: 300 points / 15 min; `/list`
# endpoints cost 10, everything else 1) and kept at 8. Concurrency bounds how
# many requests are in flight at once (below the client's 10-connection pool);
# it does not change point spend — a batch of N single-item calls costs N
# points at any concurrency — so the tripled budget only adds headroom.
BATCH_CONCURRENCY = 8


def resolve_virtual_id(virtual_id: str, *, parameter: str, not_found: str) -> str:
    """Validate a virtual ID and report a tool-specific lookup error."""
    if not virtual_id or not virtual_id.strip():
        raise ToolError(f"{parameter} cannot be empty")
    try:
        return resolve_id(virtual_id)
    except IDNotFoundError as e:
        raise ToolError(not_found) from e


def resolve_virtual_ids(
    virtual_ids: Iterable[str],
    *,
    parameter: str,
    not_found: Callable[[str], str],
) -> list[str]:
    """Resolve several virtual IDs, reporting the first bad one by its own ID."""
    return [
        resolve_virtual_id(vid, parameter=parameter, not_found=not_found(vid))
        for vid in virtual_ids
    ]


def calendar_not_found(virtual_id: str) -> str:
    return (
        f"Calendar with ID '{virtual_id}' not found. Call morgen_list_calendars first."
    )


def tag_not_found(virtual_id: str) -> str:
    return f"Tag with ID '{virtual_id}' not found"


def account_not_found(virtual_id: str) -> str:
    return f"Account with ID '{virtual_id}' not found. Call morgen_list_accounts first."


def is_not_found(exc: BaseException) -> bool:
    """True when ``exc`` is an upstream HTTP 404 from the Morgen API.

    What a 404 means is endpoint-specific (events: authoritative absence;
    tags: does not exist; tasks never return one), so callers decide how to
    translate it rather than ``MorgenClient._handle_error``.
    """
    return isinstance(exc, MorgenAPIError) and exc.status_code == 404


@dataclass
class ResponseCacheControl:
    """Per-request flag letting read handlers opt out of response caching."""

    cacheable: bool = True


_ACTIVE_CACHE_CONTROL: ContextVar[ResponseCacheControl | None] = ContextVar(
    "_ACTIVE_CACHE_CONTROL", default=None
)


def disable_response_caching() -> None:
    """Mark the active read response non-cacheable (e.g. partial upstream failure)."""
    control = _ACTIVE_CACHE_CONTROL.get()
    if control is not None:
        control.cacheable = False


async def gather_bounded(
    coros: Iterable[Coroutine[Any, Any, Any]],
    *,
    limit: int = BATCH_CONCURRENCY,
) -> list[Any]:
    """``asyncio.gather(*coros, return_exceptions=True)`` with at most
    ``limit`` coroutines running at once.

    Per-item exceptions are returned in-place (never raised), matching the
    batch tools' partial-result contract.
    """
    semaphore = asyncio.Semaphore(limit)

    async def _run(coro: Coroutine[Any, Any, Any]) -> Any:
        async with semaphore:
            return await coro

    return await asyncio.gather(*(_run(c) for c in coros), return_exceptions=True)


def omit_none[T](value: T | None) -> T | MISSING:
    """Convert an absent wire value to an omitted output field."""
    return MISSING if value is None else value


def filter_none_values(d: dict[str, Any]) -> dict[str, Any]:
    """Remove keys with None values or empty lists from a dict.

    Args:
        d: Dictionary to filter.

    Returns:
        New dictionary with None values and empty lists removed.
    """
    return {k: v for k, v in d.items() if v is not None and v != []}


def handle_tool_errors(func: Callable) -> Callable:
    """Decorator to handle common tool errors consistently.

    Catches ValidationError, MorgenAPIError, and unexpected exceptions,
    raising ToolError so messages are always visible to LLMs.
    """

    @wraps(func)
    async def wrapper(*args, **kwargs) -> dict:
        try:
            return await func(*args, **kwargs)
        except ToolError:
            raise
        except ValidationError as e:
            raise ToolError(f"Validation error: {e}") from e
        except MorgenAPIError as e:
            raise ToolError(f"API error (HTTP {e.status_code}): {e}") from e
        except Exception as e:
            raise ToolError(f"Unexpected error: {e}") from e

    return wrapper


def build_locations_dict(
    location: str | None, allow_empty: bool = False
) -> dict[str, Location] | None:
    """Build locations dict from a location string.

    Args:
        location: The location name, or None/empty string.
        allow_empty: If True, empty string returns {} (for removal).
                    If False, empty string returns None.

    Returns:
        Dict with location, empty dict for removal, or None.
    """
    if location is None:
        return None
    if not isinstance(location, str):
        raise ValidationError('location must be a string (pass "" to remove)')
    if not location:
        return {} if allow_empty else None
    return {"1": Location(name=location)}


def build_participants_dict(
    emails: list[str] | None,
) -> dict[str, Participant] | None:
    """Build participants dict from a list of email addresses.

    Args:
        emails: List of participant email addresses, or None.

    Returns:
        Dict mapping emails to Participant objects, or None.
    """
    if not emails:
        return None
    return {
        email: Participant(
            name=email.split("@")[0],
            email=email,
            roles=ParticipantRoles(attendee=True),
            participation_status="needs-action",
        )
        for email in emails
    }


def _alert_id(offset: str, action: str = "display") -> str:
    """Compute the canonical alert ID: base64(JSON.stringify({a, to}, sorted keys))."""
    payload = json.dumps(
        {"a": action, "to": offset}, sort_keys=True, separators=(",", ":")
    )
    return base64.b64encode(payload.encode()).decode()


def build_alerts_dict(
    offsets: list[str] | None,
) -> dict[str, Alert | None] | None:
    """Build an alerts dict from a list of negative ISO 8601 offsets.

    Each entry becomes an Alert keyed by base64(JSON({a:'display',to:offset})),
    matching Morgen's deterministic alert-ID encoding.

    The return type uses `Alert | None` to match `EventUpdateRequest.alerts`,
    which permits None values for the patch-style "remove this alert" pattern.
    This builder never produces None values — only the broader signature.

    Args:
        offsets: List of negative duration strings (e.g., ['-PT15M', '-PT1H']).

    Returns:
        Dict mapping alert IDs to Alert objects, or None if offsets is None/empty.
    """
    if offsets is None:
        return None
    if not isinstance(offsets, list):
        raise ValidationError(
            "alerts must be a list of negative ISO 8601 offsets (e.g., ['-PT15M'])"
        )
    if not offsets:
        return None
    alerts: dict[str, Alert | None] = {}
    for offset in offsets:
        validate_alert_offset(offset)
        alerts[_alert_id(offset)] = Alert(
            trigger=OffsetTrigger(offset=offset, relative_to="start"),
            action="display",
        )
    return alerts


def build_recurrence_rules(
    rules: list[dict[str, Any]] | None,
) -> list[RecurrenceRule] | None:
    """Convert simplified recurrence rule dicts into RecurrenceRule objects.

    Accepts dicts with keys: `frequency` (required), `interval` (default 1),
    `by_day` / `byDay` (optional list of two-letter weekday codes).

    Args:
        rules: List of rule dicts, or None.

    Returns:
        List of RecurrenceRule objects, or None.
    """
    if rules is None:
        return None
    if not isinstance(rules, list):
        raise ValidationError(
            "recurrence_rules must be a list of rule dicts (pass [] to clear)"
        )
    if not rules:
        return []

    out: list[RecurrenceRule] = []
    for rule in rules:
        validate_recurrence_rule(rule)
        by_day_input = rule.get("by_day") or rule.get("byDay")
        by_day_objs: list[NDay] | None = None
        if by_day_input:
            by_day_objs = [
                NDay(day=d) if isinstance(d, str) else NDay(day=d["day"])
                for d in by_day_input
            ]
        out.append(
            RecurrenceRule(
                frequency=rule["frequency"],
                interval=rule.get("interval", 1),
                by_day=by_day_objs,
            )
        )
    return out
