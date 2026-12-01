"""Unit tests for MCP tools."""

import asyncio
import base64
import json
import re
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastmcp.exceptions import ToolError

from morgenmcp.models import (
    Account,
    Calendar,
    CalendarMetadata,
    CalendarRights,
    CreatedEventInfo,
    Event,
    EventCreateResponse,
    EventDerived,
    Location,
    MorgenAPIError,
    Participant,
    ParticipantRoles,
    VirtualRoom,
)
from morgenmcp.tools.accounts import list_accounts
from morgenmcp.tools.calendars import list_calendars, update_calendar_metadata
from morgenmcp.tools.events import (
    _format_compact_event,
    _resolve_display_tz,
    batch_delete_events,
    batch_update_events,
    create_event,
    delete_event,
    list_events,
    update_event,
)
from morgenmcp.tools.id_registry import clear_registry, register_id


def make_calendar_id(account_id: str, calendar_email: str) -> str:
    """Create a Morgen-style calendar ID: base64([accountId, calendarEmail])."""
    return (
        base64.b64encode(
            json.dumps([account_id, calendar_email], separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )


def make_event_id(calendar_email: str, event_uid: str, account_id: str) -> str:
    """Create a Morgen-style event ID: base64([calendarEmail, eventUid, accountId])."""
    return (
        base64.b64encode(
            json.dumps(
                [calendar_email, event_uid, account_id], separators=(",", ":")
            ).encode()
        )
        .decode()
        .rstrip("=")
    )


@pytest.fixture(autouse=True)
def clear_id_registry():
    """Clear the ID registry before and after each test."""
    clear_registry()
    yield
    clear_registry()


@pytest.fixture
def mock_morgen_client():
    """Create a mock Morgen client."""
    with (
        patch("morgenmcp.tools.accounts.get_client") as acc_mock,
        patch("morgenmcp.tools.calendars.get_client") as cal_mock,
        patch("morgenmcp.tools.events.get_client") as evt_mock,
    ):
        client = AsyncMock()
        acc_mock.return_value = client
        cal_mock.return_value = client
        evt_mock.return_value = client
        yield client


@pytest.fixture
def sample_account_id():
    """Real account ID (MongoDB ObjectId style)."""
    return "6954a6179c9d703795f281ce"


@pytest.fixture
def sample_calendar_email():
    """Sample calendar email."""
    return "test@example.com"


@pytest.fixture
def sample_calendar_id(sample_account_id, sample_calendar_email):
    """Morgen-style calendar ID."""
    return make_calendar_id(sample_account_id, sample_calendar_email)


@pytest.fixture
def sample_event_uid():
    """Sample event UID."""
    return "abc123eventuid"


@pytest.fixture
def sample_event_id(sample_calendar_email, sample_event_uid, sample_account_id):
    """Morgen-style event ID."""
    return make_event_id(sample_calendar_email, sample_event_uid, sample_account_id)


@pytest.fixture
def sample_calendar(sample_calendar_id, sample_account_id):
    """Create a sample calendar for testing."""
    return Calendar(
        id=sample_calendar_id,
        account_id=sample_account_id,
        integration_id="google",
        name="Work Calendar",
        color="#4285f4",
        sort_order=0,
        my_rights=CalendarRights(
            may_read_free_busy=True,
            may_read_items=True,
            may_write_all=True,
            may_write_own=True,
            may_update_private=True,
            may_rsvp=True,
            may_admin=True,
            may_delete=True,
        ),
        metadata=CalendarMetadata(
            busy=True,
            override_color="#ff0000",
            override_name="My Work",
        ),
    )


@pytest.fixture
def sample_event(sample_event_id, sample_calendar_id, sample_account_id):
    """Create a sample event for testing."""
    return Event(
        id=sample_event_id,
        calendar_id=sample_calendar_id,
        account_id=sample_account_id,
        integration_id="google",
        title="Team Meeting",
        description="Weekly sync meeting",
        start="2023-03-01T10:00:00",
        duration="PT1H",
        time_zone="Europe/Berlin",
        show_without_time=False,
        free_busy_status="busy",
        privacy="public",
        locations={"1": Location(name="Conference Room A")},
        participants={
            "john@example.com": Participant(
                name="John Doe",
                email="john@example.com",
                roles=ParticipantRoles(attendee=True, owner=True),
                participation_status="accepted",
            ),
            "jane@example.com": Participant(
                name="Jane Smith",
                email="jane@example.com",
                roles=ParticipantRoles(attendee=True, owner=False),
                participation_status="needs-action",
            ),
        },
        derived=EventDerived(
            virtual_room=VirtualRoom(url="https://meet.google.com/abc-defg-hij")
        ),
    )


@pytest.fixture
def sample_account(sample_account_id):
    """Create a sample account for testing."""
    return Account(
        id=sample_account_id,
        provider_id="provider-uuid-456",
        integration_id="google",
        provider_user_id="user@gmail.com",
        provider_user_display_name="Test User",
    )


class TestFormatCompactEvent:
    """Tests for _format_compact_event edge cases."""

    def test_format_all_day_with_malformed_start(
        self, sample_calendar_id, sample_account_id
    ):
        """Test compact format for all-day event with unparseable start value."""
        event_id = make_event_id("test@example.com", "bad_uid", sample_account_id)
        event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Bad Date",
            start="not-a-date",
            duration="P1D",
            show_without_time=True,
        )

        result = _format_compact_event(event, ZoneInfo("UTC"))

        assert "(all-day)" in result
        assert "Bad Date" in result
        # Falls back to raw start value
        assert "not-a-date" in result

    def test_format_timed_with_malformed_start(
        self, sample_calendar_id, sample_account_id
    ):
        """Test compact format for timed event with unparseable start value."""
        event_id = make_event_id("test@example.com", "bad_uid2", sample_account_id)
        event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Bad Time",
            start="not-a-datetime",
            duration="PT1H",
            show_without_time=False,
        )

        result = _format_compact_event(event, ZoneInfo("UTC"))

        assert "Bad Time" in result
        # Falls back to raw start value
        assert "not-a-datetime" in result

    def test_format_converts_berlin_to_chicago(
        self, sample_calendar_id, sample_account_id
    ):
        """The bug scenario: 16:15 Europe/Berlin should render as 09:15 CDT."""
        event_id = make_event_id("test@example.com", "stand_uid", sample_account_id)
        event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Daily Standup",
            start="2026-07-15T16:15:00",
            duration="PT45M",
            time_zone="Europe/Berlin",
            show_without_time=False,
        )

        result = _format_compact_event(event, ZoneInfo("America/Chicago"))

        # July 15 → CDT (UTC-5), Berlin is CEST (UTC+2) → 7-hour shift
        assert "Jul 15 09:15-10:00 CDT (America/Chicago)" in result
        assert "Daily Standup" in result

    def test_format_floating_event_no_conversion(
        self, sample_calendar_id, sample_account_id
    ):
        """Floating events (time_zone=None) keep their times and get a (floating) tag."""
        event_id = make_event_id("test@example.com", "float_uid", sample_account_id)
        event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Floating Block",
            start="2026-07-15T16:15:00",
            duration="PT45M",
            time_zone=None,
            show_without_time=False,
        )

        result = _format_compact_event(event, ZoneInfo("America/Chicago"))

        assert "Jul 15 16:15-17:00 (floating)" in result
        assert "Floating Block" in result
        assert "CDT" not in result

    def test_format_all_day_unchanged_by_display_tz(
        self, sample_calendar_id, sample_account_id
    ):
        """All-day events have no time, so display_tz must not add a tz tag."""
        event_id = make_event_id("test@example.com", "allday_uid", sample_account_id)
        event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Holiday",
            start="2026-07-15T00:00:00",
            duration="P1D",
            time_zone="Europe/Berlin",
            show_without_time=True,
        )

        result = _format_compact_event(event, ZoneInfo("America/Chicago"))

        assert "(all-day)" in result
        assert "Holiday" in result
        assert "CDT" not in result
        assert "(America/Chicago)" not in result
        assert "(floating)" not in result

    def test_format_cross_midnight_after_conversion(
        self, sample_calendar_id, sample_account_id
    ):
        """A 23:00 start that runs 2h crosses midnight; end side shows the date."""
        event_id = make_event_id("test@example.com", "cross_uid", sample_account_id)
        event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Late Night Sync",
            start="2026-01-01T23:00:00",
            duration="PT2H",
            time_zone="America/Chicago",
            show_without_time=False,
        )

        result = _format_compact_event(event, ZoneInfo("America/Chicago"))

        assert "Jan 01 23:00-Jan 02 01:00 CST" in result
        assert "Late Night Sync" in result

    def test_format_unknown_timezone_string(
        self, sample_calendar_id, sample_account_id
    ):
        """An invalid IANA zone falls back to raw start + raw zone, no crash."""
        event_id = make_event_id("test@example.com", "weird_uid", sample_account_id)
        event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Mystery Meeting",
            start="2026-07-15T10:00:00",
            duration="PT1H",
            time_zone="Mars/Olympus_Mons",
            show_without_time=False,
        )

        result = _format_compact_event(event, ZoneInfo("America/Chicago"))

        assert "Mars/Olympus_Mons" in result
        assert "2026-07-15T10:00:00" in result
        assert "Mystery Meeting" in result


class TestClassifyCompactEvent:
    """The ``{kind}`` tag on compact lines (issue #5).

    Tags mark items a client should NOT treat as a hard commitment. An ordinary
    busy event is deliberately left untagged -- it is the large majority of any
    listing, and compact output exists to save tokens.

    Assertions here anchor on the END of the line rather than asserting
    ``"{" not in result``: a title may legitimately contain braces (see
    ``test_braces_in_title_do_not_create_a_false_tag``), so only the final
    ``{...}`` before the trailing ``" [id]"`` is the tag.
    """

    TAG_RE = re.compile(r"\[[A-Za-z0-9_-]{7} [a-z,]+\]$")

    def _event(self, sample_calendar_id, sample_account_id, uid, **kwargs):
        kwargs.setdefault("title", "Thing")
        kwargs.setdefault("start", "2026-07-15T09:00:00")
        kwargs.setdefault("duration", "PT1H")
        kwargs.setdefault("time_zone", "America/Chicago")
        return Event(
            id=make_event_id("test@example.com", uid, sample_account_id),
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            **kwargs,
        )

    def test_task_id_renders_task_tag(self, sample_calendar_id, sample_account_id):
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "task_uid",
            metadata=EventMetadata(task_id="task-uuid"),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} task\]$", result)

    def test_can_be_completed_renders_routine_tag(
        self, sample_calendar_id, sample_account_id
    ):
        """A Morgen Routine: check-off-able, but carries no taskId."""
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "routine_uid",
            metadata=EventMetadata(can_be_completed=True),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} routine\]$", result)

    def test_auto_scheduled_renders_flexible_tag(
        self, sample_calendar_id, sample_account_id
    ):
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "flex_uid",
            metadata=EventMetadata(is_auto_scheduled=True),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} flexible\]$", result)

    def test_task_wins_over_routine(self, sample_calendar_id, sample_account_id):
        """Morgen rejects create with both, but be deterministic if both appear."""
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "both_uid",
            metadata=EventMetadata(task_id="task-uuid", can_be_completed=True),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} task\]$", result)
        assert "routine" not in result

    def test_routine_wins_over_flexible(self, sample_calendar_id, sample_account_id):
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "rf_uid",
            metadata=EventMetadata(can_be_completed=True, is_auto_scheduled=True),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} routine\]$", result)
        assert "flexible" not in result

    def test_free_busy_status_free_renders_free_tag(
        self, sample_calendar_id, sample_account_id
    ):
        event = self._event(
            sample_calendar_id, sample_account_id, "free_uid", free_busy_status="free"
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} free\]$", result)

    def test_task_and_free_combine_without_space(
        self, sample_calendar_id, sample_account_id
    ):
        """No space after the comma: the tag must stay ONE whitespace token."""
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "tf_uid",
            free_busy_status="free",
            metadata=EventMetadata(task_id="task-uuid"),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} task,free\]$", result)
        assert "task, free" not in result  # no space after the comma
        assert result.endswith(" task,free]")

    def test_plain_busy_event_has_no_tag(self, sample_calendar_id, sample_account_id):
        """The common case stays byte-identical to pre-tag output."""
        event = self._event(sample_calendar_id, sample_account_id, "plain_uid")
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert not self.TAG_RE.search(result)
        assert result.endswith("Thing [" + register_id(event.id) + "]")

    def test_can_be_completed_false_is_not_tagged(
        self, sample_calendar_id, sample_account_id
    ):
        """False is not absent: it must not classify as a routine."""
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "cbcfalse_uid",
            metadata=EventMetadata(can_be_completed=False, is_auto_scheduled=False),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert not self.TAG_RE.search(result)

    def test_braces_in_title_do_not_create_a_false_tag(
        self, sample_calendar_id, sample_account_id
    ):
        """A title may contain braces; only the final {...} before [id] is a tag."""
        from morgenmcp.models import EventMetadata

        untagged = self._event(
            sample_calendar_id,
            sample_account_id,
            "brace1_uid",
            title="Fix {config} bug",
        )
        result = _format_compact_event(untagged, ZoneInfo("America/Chicago"))
        assert "Fix {config} bug" in result
        assert not self.TAG_RE.search(result)

        tagged = self._event(
            sample_calendar_id,
            sample_account_id,
            "brace2_uid",
            title="Fix {config} bug",
            metadata=EventMetadata(task_id="task-uuid"),
        )
        result = _format_compact_event(tagged, ZoneInfo("America/Chicago"))
        assert "Fix {config} bug" in result
        assert re.search(r"\[[A-Za-z0-9_-]{7} task\]$", result)

    def test_title_ending_in_brace_word_is_not_mistaken_for_a_tag(
        self, sample_calendar_id, sample_account_id
    ):
        """A busy event whose TITLE ends in a brace-word must not read as tagged.

        Regression for the spoof found in review: when the tag lived outside the
        ID brackets, `"Board meeting {free}"` on a busy event rendered
        byte-identically to a genuinely-free event, so a client would treat a
        hard conflict as schedulable. The tag now lives INSIDE the brackets, so
        spoofing would require forging the 7-char virtual ID.

        Note the mid-title case (``Fix {config} bug``) was always safe; it is
        specifically the brace-group-adjacent-to-ID position that broke.
        """
        for title in ("Board meeting {free}", "Retro {task,free}", "Sync {routine}"):
            event = self._event(
                sample_calendar_id,
                sample_account_id,
                f"spoof_{len(title)}",
                title=title,
            )
            result = _format_compact_event(event, ZoneInfo("America/Chicago"))
            assert title in result, "title must survive verbatim"
            assert not self.TAG_RE.search(result), f"{title!r} spoofed a tag: {result}"

    def test_metadata_parses_from_live_wire_aliases(
        self, sample_calendar_id, sample_account_id
    ):
        """The camelCase aliases are the ONLY path live Morgen JSON takes.

        Every other test builds EventMetadata by snake_case field name, so a
        typo'd alias would leave the feature dead in production while the whole
        suite stayed green (verified by mutation: breaking the canBeCompleted
        alias kept all 366 tests passing). This test validates from the wire
        shape instead.
        """
        from morgenmcp.models import Event as WireEvent

        wire = {
            "id": make_event_id("test@example.com", "wire_uid", sample_account_id),
            "calendarId": sample_calendar_id,
            "accountId": sample_account_id,
            "integrationId": "google",
            "title": "Morning walk",
            "start": "2026-07-15T05:00:00",
            "duration": "PT30M",
            "timeZone": "America/Chicago",
            "showWithoutTime": False,
            "freeBusyStatus": "busy",
            "morgen.so:metadata": {
                "canBeCompleted": True,
                "isAutoScheduled": False,
                "isFlexible": False,
                "progress": "needs-action",
            },
        }
        event = WireEvent.model_validate(wire)
        assert event.metadata is not None
        assert event.metadata.can_be_completed is True
        assert event.metadata.is_auto_scheduled is False
        assert event.metadata.is_flexible is False

        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} routine\]$", result)

    def test_auto_scheduled_parses_from_wire_alias(
        self, sample_calendar_id, sample_account_id
    ):
        """Same alias guard for isAutoScheduled -> {flexible}."""
        from morgenmcp.models import Event as WireEvent

        wire = {
            "id": make_event_id("test@example.com", "wire2_uid", sample_account_id),
            "calendarId": sample_calendar_id,
            "accountId": sample_account_id,
            "integrationId": "google",
            "title": "Auto block",
            "start": "2026-07-15T09:00:00",
            "duration": "PT1H",
            "timeZone": "America/Chicago",
            "showWithoutTime": False,
            "freeBusyStatus": "busy",
            "morgen.so:metadata": {"isAutoScheduled": True, "canBeCompleted": False},
        }
        event = WireEvent.model_validate(wire)
        assert event.metadata is not None
        assert event.metadata.is_auto_scheduled is True
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} flexible\]$", result)

    def test_task_id_parses_from_wire_alias(
        self, sample_calendar_id, sample_account_id
    ):
        """Same alias guard for taskId -> {task}."""
        from morgenmcp.models import Event as WireEvent

        wire = {
            "id": make_event_id("test@example.com", "wire3_uid", sample_account_id),
            "calendarId": sample_calendar_id,
            "accountId": sample_account_id,
            "integrationId": "google",
            "title": "Deep work",
            "start": "2026-07-15T09:00:00",
            "duration": "PT1H",
            "timeZone": "America/Chicago",
            "showWithoutTime": False,
            "freeBusyStatus": "busy",
            "morgen.so:metadata": {"taskId": "task-uuid", "canBeCompleted": False},
        }
        event = WireEvent.model_validate(wire)
        assert event.metadata is not None
        assert event.metadata.task_id == "task-uuid"
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} task\]$", result)

    def test_completed_routine_still_tags_routine(
        self, sample_calendar_id, sample_account_id
    ):
        """Checking a routine off must NOT drop the tag.

        Verified against the live API: completing a routine sets
        progress="completed" but leaves canBeCompleted=True. The tag marks what
        the item IS, not whether it is done -- progress carries done-ness.
        """
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "donecls_uid",
            metadata=EventMetadata(can_be_completed=True, progress="completed"),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} routine\]$", result)

    def test_routine_and_free_combine(self, sample_calendar_id, sample_account_id):
        """Verified live: a free routine renders {routine,free}."""
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "rfree_uid",
            free_busy_status="free",
            metadata=EventMetadata(can_be_completed=True),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert re.search(r"\[[A-Za-z0-9_-]{7} routine,free\]$", result)
        assert result.endswith(" routine,free]")

    def test_all_day_routine_tags_routine(self, sample_calendar_id, sample_account_id):
        """Verified live: 'Aug 12 (all-day): ... {routine} [id]'."""
        from morgenmcp.models import EventMetadata

        event = self._event(
            sample_calendar_id,
            sample_account_id,
            "adr_uid",
            show_without_time=True,
            metadata=EventMetadata(can_be_completed=True),
        )
        result = _format_compact_event(event, ZoneInfo("America/Chicago"))
        assert "(all-day)" in result
        assert re.search(r"\[[A-Za-z0-9_-]{7} routine\]$", result)

    def test_tag_appears_on_all_day_floating_and_bad_tz_lines(
        self, sample_calendar_id, sample_account_id
    ):
        """Every fallback return site carries the tag, so the format is uniform."""
        from morgenmcp.models import EventMetadata

        meta = EventMetadata(task_id="task-uuid")
        tz = ZoneInfo("America/Chicago")

        all_day = self._event(
            sample_calendar_id,
            sample_account_id,
            "ad_uid",
            show_without_time=True,
            metadata=meta,
        )
        assert re.search(
            r"\[[A-Za-z0-9_-]{7} task\]$", _format_compact_event(all_day, tz)
        )

        floating = self._event(
            sample_calendar_id,
            sample_account_id,
            "fl_uid",
            time_zone=None,
            metadata=meta,
        )
        assert re.search(
            r"\[[A-Za-z0-9_-]{7} task\]$", _format_compact_event(floating, tz)
        )

        bad_tz = self._event(
            sample_calendar_id,
            sample_account_id,
            "bad_uid",
            time_zone="Mars/Olympus_Mons",
            metadata=meta,
        )
        assert re.search(
            r"\[[A-Za-z0-9_-]{7} task\]$", _format_compact_event(bad_tz, tz)
        )

        bad_start = self._event(
            sample_calendar_id,
            sample_account_id,
            "bs_uid",
            start="not-a-date",
            metadata=meta,
        )
        assert re.search(
            r"\[[A-Za-z0-9_-]{7} task\]$", _format_compact_event(bad_start, tz)
        )


class TestResolveDisplayTz:
    """Tests for _resolve_display_tz precedence."""

    def test_explicit_arg_wins(self, monkeypatch):
        monkeypatch.setenv("MORGENMCP_DISPLAY_TZ", "UTC")
        result = _resolve_display_tz("Europe/London")
        assert isinstance(result, ZoneInfo)
        assert result.key == "Europe/London"

    def test_env_var_when_no_arg(self, monkeypatch):
        monkeypatch.setenv("MORGENMCP_DISPLAY_TZ", "Asia/Tokyo")
        result = _resolve_display_tz(None)
        assert isinstance(result, ZoneInfo)
        assert result.key == "Asia/Tokyo"

    def test_invalid_env_falls_back_to_system(self, monkeypatch):
        monkeypatch.setenv("MORGENMCP_DISPLAY_TZ", "Mars/Phobos")
        result = _resolve_display_tz(None)
        assert result is not None  # falls through to system tz; don't pin its identity

    def test_no_input_returns_system(self, monkeypatch):
        monkeypatch.delenv("MORGENMCP_DISPLAY_TZ", raising=False)
        result = _resolve_display_tz(None)
        assert result is not None


class TestListAccounts:
    """Tests for list_accounts tool."""

    async def test_list_accounts_success(self, mock_morgen_client, sample_account):
        """Test successful account listing."""
        mock_morgen_client.list_accounts.return_value = [sample_account]

        result = await list_accounts()

        assert "accounts" in result
        assert result["count"] == 1
        # IDs are now virtualized (7-char Base64url)
        assert len(result["accounts"][0]["id"]) == 7
        assert result["accounts"][0]["integrationId"] == "google"
        assert result["accounts"][0]["email"] == "user@gmail.com"
        assert result["accounts"][0]["displayName"] == "Test User"

    async def test_list_accounts_empty(self, mock_morgen_client):
        """Test account listing with no accounts."""
        mock_morgen_client.list_accounts.return_value = []

        result = await list_accounts()

        assert result["accounts"] == []
        assert result["count"] == 0

    async def test_list_accounts_api_error(self, mock_morgen_client):
        """Test account listing with API error."""
        mock_morgen_client.list_accounts.side_effect = MorgenAPIError(
            "Authentication failed", status_code=401
        )

        with pytest.raises(ToolError, match="API error.*401"):
            await list_accounts()

    async def test_list_accounts_multiple(self, mock_morgen_client):
        """Test listing multiple accounts."""
        accounts = [
            Account(
                id="acc1",
                provider_id="p1",
                integration_id="google",
                provider_user_id="user1@gmail.com",
                provider_user_display_name="User One",
            ),
            Account(
                id="acc2",
                provider_id="p2",
                integration_id="o365",
                provider_user_id="user2@outlook.com",
                provider_user_display_name="User Two",
            ),
        ]
        mock_morgen_client.list_accounts.return_value = accounts

        result = await list_accounts()

        assert result["count"] == 2
        assert result["accounts"][0]["integrationId"] == "google"
        assert result["accounts"][1]["integrationId"] == "o365"


class TestListCalendars:
    """Tests for list_calendars tool."""

    async def test_list_calendars_success(self, mock_morgen_client, sample_calendar):
        """Test successful calendar listing."""
        mock_morgen_client.list_calendars.return_value = [sample_calendar]

        result = await list_calendars()

        assert "calendars" in result
        assert result["count"] == 1
        # IDs are now virtualized (7-char Base64url)
        assert len(result["calendars"][0]["id"]) == 7
        assert result["calendars"][0]["name"] == "Work Calendar"
        assert result["calendars"][0]["permissions"]["canWrite"] is True

    async def test_list_calendars_empty(self, mock_morgen_client):
        """Test calendar listing with no calendars."""
        mock_morgen_client.list_calendars.return_value = []

        result = await list_calendars()

        assert result["calendars"] == []
        assert result["count"] == 0

    async def test_list_calendars_api_error(self, mock_morgen_client):
        """Test calendar listing with API error."""
        mock_morgen_client.list_calendars.side_effect = MorgenAPIError(
            "Rate limit exceeded", status_code=429
        )

        with pytest.raises(ToolError, match="API error.*429"):
            await list_calendars()

    async def test_list_calendars_with_no_metadata(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        """Test calendar listing with calendar that has no metadata."""
        calendar = Calendar(
            id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="caldav",
        )
        mock_morgen_client.list_calendars.return_value = [calendar]

        result = await list_calendars()

        # Null fields are omitted from response
        assert "metadata" not in result["calendars"][0]
        assert "permissions" not in result["calendars"][0]


class TestUpdateCalendarMetadata:
    """Tests for update_calendar_metadata tool."""

    async def test_update_calendar_metadata_success(
        self, mock_morgen_client, sample_calendar_id
    ):
        """Test successful calendar metadata update."""
        mock_morgen_client.update_calendar_metadata.return_value = None

        # Register calendar ID first (simulating list_calendars was called)
        virtual_cal = register_id(sample_calendar_id)

        result = await update_calendar_metadata(
            calendar_id=virtual_cal,
            busy=False,
            override_color="#00ff00",
        )

        assert result["success"] is True
        assert result["updated"]["calendarId"] == virtual_cal
        assert result["updated"]["busy"] is False

    async def test_update_calendar_metadata_no_fields(
        self, mock_morgen_client, sample_calendar_id
    ):
        """Test update with no fields provided."""
        virtual_cal = register_id(sample_calendar_id)

        with pytest.raises(ToolError, match="At least one"):
            await update_calendar_metadata(
                calendar_id=virtual_cal,
            )

    async def test_update_calendar_metadata_api_error(
        self, mock_morgen_client, sample_calendar_id
    ):
        """Test update with API error."""
        mock_morgen_client.update_calendar_metadata.side_effect = MorgenAPIError(
            "Calendar not found", status_code=404
        )

        virtual_cal = register_id(sample_calendar_id)

        with pytest.raises(ToolError, match="API error.*404"):
            await update_calendar_metadata(
                calendar_id=virtual_cal,
                busy=True,
            )


class TestListEvents:
    """Tests for list_events tool."""

    async def test_list_events_success(
        self, mock_morgen_client, sample_event, sample_calendar_id
    ):
        """Test successful event listing with explicit calendars."""
        mock_morgen_client.list_events.return_value = [sample_event]

        # Register calendar ID first (simulating list_calendars was called)
        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2023-03-01T00:00:00",
            end="2023-03-02T00:00:00",
            calendar_ids=[virtual_cal],
        )
        result = result.model_dump()

        assert "events" in result
        assert result["count"] == 1
        # IDs are now virtualized (7-char Base64url)
        assert len(result["events"][0]["id"]) == 7
        assert result["events"][0]["title"] == "Team Meeting"
        assert (
            result["events"][0]["virtualRoomUrl"]
            == "https://meet.google.com/abc-defg-hij"
        )
        assert len(result["events"][0]["participants"]) == 2

    async def test_list_events_empty(self, mock_morgen_client, sample_calendar_id):
        """Test event listing with no events."""
        mock_morgen_client.list_events.return_value = []

        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2023-03-01T00:00:00",
            end="2023-03-02T00:00:00",
            calendar_ids=[virtual_cal],
        )
        result = result.model_dump()

        assert result["events"] == []
        assert result["count"] == 0

    async def test_list_events_api_error(self, mock_morgen_client, sample_calendar_id):
        """Test event listing with API error."""
        mock_morgen_client.list_events.side_effect = MorgenAPIError(
            "Invalid date range", status_code=400
        )

        virtual_cal = register_id(sample_calendar_id)

        with pytest.raises(ToolError, match="API error.*400"):
            await list_events(
                start="2023-03-01T00:00:00",
                end="2023-03-02T00:00:00",
                calendar_ids=[virtual_cal],
            )

    @pytest.mark.parametrize(
        ("start", "end", "time_zone"),
        [
            ("2023-03-01T00:00:00Z", "2023-03-02T00:00:00", None),
            ("2023-03-01T00:00:00", "2023-03-02T00:00:00-06:00", None),
            (
                "2023-03-01T00:00:00-06:00",
                "2023-03-02T00:00:00-06:00",
                "America/Chicago",
            ),
            ("2023-03-01", "2023-03-02T00:00:00", None),
        ],
    )
    async def test_list_events_validation_error(
        self, mock_morgen_client, sample_calendar_id, start, end, time_zone
    ):
        virtual_cal = register_id(sample_calendar_id)

        with pytest.raises(ToolError, match="Validation error") as error:
            await list_events(
                start=start,
                end=end,
                calendar_ids=[virtual_cal],
                time_zone=time_zone,
            )

        assert "timeZone" not in str(error.value)
        mock_morgen_client.list_events.assert_not_awaited()

    @pytest.mark.parametrize(
        ("start", "end", "time_zone", "expected_start", "expected_end"),
        [
            (
                "2026-11-14T18:00:00Z",
                "2026-11-14T22:00:00Z",
                None,
                "2026-11-14T18:00:00Z",
                "2026-11-14T22:00:00Z",
            ),
            (
                "2026-11-14T12:00:00-06:00",
                "2026-11-14T16:00:00-06:00",
                None,
                "2026-11-14T18:00:00Z",
                "2026-11-14T22:00:00Z",
            ),
            (
                "2026-11-14T12:00:00",
                "2026-11-14T16:00:00",
                "America/Chicago",
                "2026-11-14T18:00:00Z",
                "2026-11-14T22:00:00Z",
            ),
        ],
    )
    async def test_list_events_converts_window_to_utc(
        self,
        mock_morgen_client,
        sample_calendar_id,
        start,
        end,
        time_zone,
        expected_start,
        expected_end,
    ):
        mock_morgen_client.list_events.return_value = []
        virtual_cal = register_id(sample_calendar_id)

        await list_events(
            start=start,
            end=end,
            calendar_ids=[virtual_cal],
            time_zone=time_zone,
        )

        call_kwargs = mock_morgen_client.list_events.call_args.kwargs
        assert call_kwargs["start"] == expected_start
        assert call_kwargs["end"] == expected_end

    async def test_list_events_time_zone_defaults_compact_display_timezone(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        event_id = make_event_id("test@example.com", "job_uid", sample_account_id)
        evt = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Job search",
            start="2026-11-14T13:00:00",
            duration="PT45M",
            time_zone="America/Chicago",
            show_without_time=False,
        )
        mock_morgen_client.list_events.return_value = [evt]
        virtual_cal = register_id(sample_calendar_id)

        result = (
            await list_events(
                start="2026-11-14T12:00:00",
                end="2026-11-14T16:00:00",
                calendar_ids=[virtual_cal],
                compact=True,
                time_zone="America/Chicago",
            )
        ).model_dump()

        assert (
            "Nov 14 13:00-13:45 CST (America/Chicago): Job search"
            in result["events"][0]
        )

    async def test_list_events_multi_account_calendar_ids(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        other_account_id = "bbbb00000000000000000002"
        other_cal_id = make_calendar_id(other_account_id, "other@test.com")
        vcal1 = register_id(sample_calendar_id)
        vcal2 = register_id(other_cal_id)
        mock_morgen_client.list_events.return_value = []

        await list_events(
            start="2026-11-14T12:00:00-06:00",
            end="2026-11-14T16:00:00-06:00",
            calendar_ids=[vcal1, vcal2],
        )

        assert mock_morgen_client.list_events.await_count == 2
        seen = {
            call.kwargs["account_id"]: call.kwargs["calendar_ids"]
            for call in mock_morgen_client.list_events.call_args_list
        }
        assert seen == {
            sample_account_id: [sample_calendar_id],
            other_account_id: [other_cal_id],
        }

    async def test_list_events_raises_when_all_accounts_fail(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        other_account_id = "bbbb00000000000000000002"
        other_cal_id = make_calendar_id(other_account_id, "other@test.com")
        vcal1 = register_id(sample_calendar_id)
        vcal2 = register_id(other_cal_id)
        mock_morgen_client.list_events.side_effect = MorgenAPIError(
            "Service Unavailable", status_code=503
        )

        with pytest.raises(ToolError, match="all accounts") as exc_info:
            await list_events(
                start="2026-11-14T12:00:00-06:00",
                end="2026-11-14T16:00:00-06:00",
                calendar_ids=[vcal1, vcal2],
            )

        msg = str(exc_info.value)
        assert register_id(sample_account_id) in msg
        assert register_id(other_account_id) in msg
        assert sample_account_id not in msg
        assert other_account_id not in msg

    async def test_list_events_all_calendars(
        self, mock_morgen_client, sample_event, sample_calendar
    ):
        """Test event listing without calendar_ids queries all calendars."""
        mock_morgen_client.list_calendars.return_value = [sample_calendar]
        mock_morgen_client.list_events.return_value = [sample_event]

        result = await list_events(
            start="2023-03-01T00:00:00",
            end="2023-03-02T00:00:00",
        )
        result = result.model_dump()

        assert result["count"] == 1
        # Verify list_calendars was called
        mock_morgen_client.list_calendars.assert_called_once()

    async def test_list_events_compact_mode(
        self, mock_morgen_client, sample_event, sample_calendar_id
    ):
        """Test event listing with compact mode."""
        mock_morgen_client.list_events.return_value = [sample_event]

        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2023-03-01T00:00:00",
            end="2023-03-02T00:00:00",
            calendar_ids=[virtual_cal],
            compact=True,
        )
        result = result.model_dump()

        assert result["count"] == 1
        # Compact format should be a string
        assert isinstance(result["events"][0], str)
        assert "Team Meeting" in result["events"][0]
        # Event ID is now a 7-char Base64url in brackets
        assert "[" in result["events"][0] and "]" in result["events"][0]

    async def test_list_events_compact_all_day(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        """Test compact mode with all-day event."""
        all_day_event_id = make_event_id(
            "test@example.com", "allday_uid", sample_account_id
        )
        all_day_event = Event(
            id=all_day_event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Holiday",
            start="2023-03-15T00:00:00",
            duration="P1D",
            show_without_time=True,
        )
        mock_morgen_client.list_events.return_value = [all_day_event]

        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2023-03-01T00:00:00",
            end="2023-03-31T00:00:00",
            calendar_ids=[virtual_cal],
            compact=True,
        )
        result = result.model_dump()

        assert "(all-day)" in result["events"][0]
        assert "Holiday" in result["events"][0]

    async def test_list_events_compact_uses_display_timezone(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        """display_timezone kwarg shifts compact times into the target zone."""
        event_id = make_event_id("test@example.com", "berlin_uid", sample_account_id)
        berlin_event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Berlin Meeting",
            start="2026-07-15T16:15:00",
            duration="PT45M",
            time_zone="Europe/Berlin",
            show_without_time=False,
        )
        mock_morgen_client.list_events.return_value = [berlin_event]
        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2026-07-15T00:00:00",
            end="2026-07-16T00:00:00",
            calendar_ids=[virtual_cal],
            compact=True,
            display_timezone="America/Chicago",
        )
        result = result.model_dump()

        assert "Jul 15 09:15-10:00 CDT (America/Chicago)" in result["events"][0]

    async def test_list_events_compact_uses_env_var(
        self,
        monkeypatch,
        mock_morgen_client,
        sample_calendar_id,
        sample_account_id,
    ):
        """MORGENMCP_DISPLAY_TZ is honored when no display_timezone kwarg is given."""
        monkeypatch.setenv("MORGENMCP_DISPLAY_TZ", "UTC")
        event_id = make_event_id("test@example.com", "env_uid", sample_account_id)
        berlin_event = Event(
            id=event_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Berlin Meeting",
            start="2026-07-15T16:15:00",
            duration="PT45M",
            time_zone="Europe/Berlin",
            show_without_time=False,
        )
        mock_morgen_client.list_events.return_value = [berlin_event]
        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2026-07-15T00:00:00",
            end="2026-07-16T00:00:00",
            calendar_ids=[virtual_cal],
            compact=True,
        )
        result = result.model_dump()

        # Berlin in July is CEST (UTC+2), so 16:15 CEST = 14:15 UTC
        assert "Jul 15 14:15-15:00 UTC" in result["events"][0]

    async def test_list_events_compact_rejects_invalid_display_timezone(
        self, mock_morgen_client, sample_calendar_id
    ):
        """Invalid IANA names are rejected at the validation layer."""
        virtual_cal = register_id(sample_calendar_id)
        with pytest.raises(ToolError):
            await list_events(
                start="2026-07-15T00:00:00",
                end="2026-07-16T00:00:00",
                calendar_ids=[virtual_cal],
                compact=True,
                display_timezone="Mars/Phobos",
            )


class TestCreateEvent:
    """Tests for create_event tool."""

    async def test_create_event_success(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        """Test successful event creation."""
        new_event_id = make_event_id(
            "test@example.com", "new_evt_123", sample_account_id
        )
        mock_morgen_client.create_event.return_value = EventCreateResponse(
            event=CreatedEventInfo(
                id=new_event_id,
                calendar_id=sample_calendar_id,
                account_id=sample_account_id,
            )
        )

        # Register calendar ID first (simulating list_calendars was called)
        virtual_cal = register_id(sample_calendar_id)

        result = await create_event(
            calendar_id=virtual_cal,
            title="New Meeting",
            start="2023-03-15T14:00:00",
            duration="PT1H",
            time_zone="Europe/Berlin",
        )

        assert result["success"] is True
        # Event ID is now virtualized (7-char Base64url)
        assert len(result["event"]["id"]) == 7

    async def test_create_event_empty_title_rejected(
        self, mock_morgen_client, sample_calendar_id
    ):
        """Empty/whitespace titles are rejected (parity with tasks and tags)."""
        virtual_cal = register_id(sample_calendar_id)

        for bad_title in ("", "   "):
            with pytest.raises(ToolError, match="title cannot be empty"):
                await create_event(
                    calendar_id=virtual_cal,
                    title=bad_title,
                    start="2023-03-15T14:00:00",
                    duration="PT1H",
                    time_zone="Europe/Berlin",
                )
        mock_morgen_client.create_event.assert_not_awaited()

    async def test_create_event_with_location(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        """Test event creation with location."""
        new_event_id = make_event_id(
            "test@example.com", "new_evt_123", sample_account_id
        )
        mock_morgen_client.create_event.return_value = EventCreateResponse(
            event=CreatedEventInfo(
                id=new_event_id,
                calendar_id=sample_calendar_id,
                account_id=sample_account_id,
            )
        )

        virtual_cal = register_id(sample_calendar_id)

        result = await create_event(
            calendar_id=virtual_cal,
            title="Office Meeting",
            start="2023-03-15T14:00:00",
            duration="PT1H",
            time_zone="Europe/Berlin",
            location="Conference Room B",
        )

        assert result["success"] is True
        # Verify the request was made with location
        call_args = mock_morgen_client.create_event.call_args
        request = call_args[0][0]
        assert request.locations is not None

    async def test_create_event_with_participants(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        """Test event creation with participants."""
        new_event_id = make_event_id(
            "test@example.com", "new_evt_123", sample_account_id
        )
        mock_morgen_client.create_event.return_value = EventCreateResponse(
            event=CreatedEventInfo(
                id=new_event_id,
                calendar_id=sample_calendar_id,
                account_id=sample_account_id,
            )
        )

        virtual_cal = register_id(sample_calendar_id)

        result = await create_event(
            calendar_id=virtual_cal,
            title="Team Sync",
            start="2023-03-15T14:00:00",
            duration="PT30M",
            time_zone="Europe/Berlin",
            participants=["alice@example.com", "bob@example.com"],
        )

        assert result["success"] is True
        # Verify participants were included
        call_args = mock_morgen_client.create_event.call_args
        request = call_args[0][0]
        assert request.participants is not None
        assert "alice@example.com" in request.participants

    async def test_create_event_api_error(self, mock_morgen_client, sample_calendar_id):
        """Test event creation with API error."""
        mock_morgen_client.create_event.side_effect = MorgenAPIError(
            "Calendar not found", status_code=404
        )

        virtual_cal = register_id(sample_calendar_id)

        with pytest.raises(ToolError, match="API error.*404"):
            await create_event(
                calendar_id=virtual_cal,
                title="Bad Event",
                start="2023-03-15T14:00:00",
                duration="PT1H",
                time_zone="Europe/Berlin",
            )

    async def test_create_event_validation_error(
        self, mock_morgen_client, sample_calendar_id
    ):
        """Test event creation with validation error (invalid duration)."""
        virtual_cal = register_id(sample_calendar_id)

        with pytest.raises(ToolError, match="Validation error.*duration"):
            await create_event(
                calendar_id=virtual_cal,
                title="Bad Event",
                start="2023-03-15T14:00:00",
                duration="invalid",
                time_zone="Europe/Berlin",
            )


class TestUpdateEvent:
    """Tests for update_event tool."""

    async def test_update_event_success(self, mock_morgen_client, sample_event_id):
        """Test successful event update."""
        mock_morgen_client.update_event.return_value = None

        # Register event ID first
        virtual_evt = register_id(sample_event_id)

        result = await update_event(
            event_id=virtual_evt,
            title="Updated Title",
        )

        assert result["success"] is True
        assert result["eventId"] == virtual_evt

    async def test_update_event_timing_fields_incomplete(
        self, mock_morgen_client, sample_event_id
    ):
        """Test update with incomplete timing fields."""
        virtual_evt = register_id(sample_event_id)

        with pytest.raises(ToolError, match="all four must be provided"):
            await update_event(
                event_id=virtual_evt,
                start="2023-03-15T14:00:00",
                # Missing duration, time_zone, is_all_day
            )

    async def test_update_event_timing_fields_complete(
        self, mock_morgen_client, sample_event_id
    ):
        """Test update with complete timing fields."""
        mock_morgen_client.update_event.return_value = None

        virtual_evt = register_id(sample_event_id)

        result = await update_event(
            event_id=virtual_evt,
            start="2023-03-15T14:00:00",
            duration="PT2H",
            time_zone="America/New_York",
            is_all_day=False,
        )

        assert result["success"] is True

    async def test_update_event_series_mode(self, mock_morgen_client, sample_event_id):
        """Test update with series update mode."""
        mock_morgen_client.update_event.return_value = None

        virtual_evt = register_id(sample_event_id)

        result = await update_event(
            event_id=virtual_evt,
            title="Updated Recurring",
            series_update_mode="all",
        )

        assert result["success"] is True
        assert result["seriesUpdateMode"] == "all"
        mock_morgen_client.update_event.assert_called_once()
        call_kwargs = mock_morgen_client.update_event.call_args[1]
        assert call_kwargs["series_update_mode"] == "all"

    async def test_update_event_not_found_upstream(
        self, mock_morgen_client, sample_event_id
    ):
        """An upstream 404 means the event is gone (events.mdx), not a generic error."""
        mock_morgen_client.update_event.side_effect = MorgenAPIError(
            "Cancelled events cannot be retrieved from Google", status_code=404
        )

        virtual_evt = register_id(sample_event_id)

        with pytest.raises(
            ToolError, match=f"Event with ID '{virtual_evt}' no longer exists"
        ):
            await update_event(
                event_id=virtual_evt,
                title="Updated",
            )

    async def test_update_event_api_error(self, mock_morgen_client, sample_event_id):
        """Non-404 API errors keep the generic error path."""
        mock_morgen_client.update_event.side_effect = MorgenAPIError(
            "Provider unavailable", status_code=503
        )

        virtual_evt = register_id(sample_event_id)

        with pytest.raises(ToolError, match=r"API error \(HTTP 503\)"):
            await update_event(
                event_id=virtual_evt,
                title="Updated",
            )

    @pytest.mark.parametrize("bad_id", ["", "   "])
    async def test_update_event_empty_id(self, mock_morgen_client, bad_id):
        with pytest.raises(ToolError, match="event_id cannot be empty"):
            await update_event(event_id=bad_id, start="2023-03-15T14:00:00")
        mock_morgen_client.update_event.assert_not_called()

    async def test_update_event_unknown_id(self, mock_morgen_client):
        with pytest.raises(
            ToolError,
            match="Event with ID 'nonexist' not found. Call morgen_list_events",
        ):
            await update_event(event_id="nonexist", start="2023-03-15T14:00:00")
        mock_morgen_client.update_event.assert_not_called()


class TestDeleteEvent:
    """Tests for delete_event tool."""

    async def test_delete_event_success(self, mock_morgen_client, sample_event_id):
        """Test successful event deletion."""
        mock_morgen_client.delete_event.return_value = None

        virtual_evt = register_id(sample_event_id)

        result = await delete_event(event_id=virtual_evt)

        assert result["success"] is True
        assert result["eventId"] == virtual_evt

    async def test_delete_event_series_mode(self, mock_morgen_client, sample_event_id):
        """Test deletion with series update mode."""
        mock_morgen_client.delete_event.return_value = None

        virtual_evt = register_id(sample_event_id)

        result = await delete_event(
            event_id=virtual_evt,
            series_update_mode="future",
        )

        assert result["success"] is True
        assert result["seriesUpdateMode"] == "future"

    async def test_delete_event_success_has_no_already_gone(
        self, mock_morgen_client, sample_event_id
    ):
        mock_morgen_client.delete_event.return_value = None
        result = await delete_event(event_id=register_id(sample_event_id))
        assert result["message"] == "Event deleted successfully."
        assert "alreadyGone" not in result

    async def test_delete_event_already_gone(self, mock_morgen_client, sample_event_id):
        """A single-event delete treats an upstream 404 as idempotent success."""
        mock_morgen_client.delete_event.side_effect = MorgenAPIError(
            "Event not found", status_code=404
        )

        virtual_evt = register_id(sample_event_id)
        result = await delete_event(event_id=virtual_evt)

        assert result["success"] is True
        assert result["alreadyGone"] is True
        assert result["eventId"] == virtual_evt
        assert result["seriesUpdateMode"] == "single"
        assert result["message"].endswith("Nothing was removed.")

    @pytest.mark.parametrize("mode", ["future", "all"])
    async def test_delete_event_series_missing_anchor_is_error(
        self, mock_morgen_client, sample_event_id, mode
    ):
        """A 404 on the anchor occurrence does not prove the series is gone:
        a cancelled occurrence 404s while its siblings survive."""
        mock_morgen_client.delete_event.side_effect = MorgenAPIError(
            "Event not found", status_code=404
        )
        virtual_evt = register_id(sample_event_id)

        with pytest.raises(ToolError) as exc_info:
            await delete_event(event_id=virtual_evt, series_update_mode=mode)

        message = str(exc_info.value)
        assert f"Event with ID '{virtual_evt}' no longer exists" in message
        assert f"'{mode}' series delete was not applied" in message
        # "future" must not invite a retry from an earlier occurrence.
        if mode == "future":
            assert "at or after the original one" in message
        else:
            assert "any surviving occurrence of the same series" in message
        assert sample_event_id not in message

    async def test_delete_event_api_error(self, mock_morgen_client, sample_event_id):
        """Non-404 API errors still fail."""
        mock_morgen_client.delete_event.side_effect = MorgenAPIError(
            "Server error", status_code=500
        )

        virtual_evt = register_id(sample_event_id)

        with pytest.raises(ToolError, match=r"API error \(HTTP 500\)"):
            await delete_event(event_id=virtual_evt)

    @pytest.mark.parametrize("bad_id", ["", "   "])
    async def test_delete_event_empty_id(self, mock_morgen_client, bad_id):
        with pytest.raises(ToolError, match="event_id cannot be empty"):
            await delete_event(event_id=bad_id)
        mock_morgen_client.delete_event.assert_not_called()

    async def test_delete_event_unknown_id(self, mock_morgen_client):
        with pytest.raises(ToolError, match="Event with ID 'nonexist' not found"):
            await delete_event(event_id="nonexist")
        mock_morgen_client.delete_event.assert_not_called()


class TestToolOutputFormat:
    """Tests for consistent tool output format."""

    async def test_success_response_has_success_key(
        self, mock_morgen_client, sample_calendar_id
    ):
        """Test that success responses include success key."""
        mock_morgen_client.update_calendar_metadata.return_value = None

        virtual_cal = register_id(sample_calendar_id)

        result = await update_calendar_metadata(
            calendar_id=virtual_cal,
            busy=True,
        )

        assert "success" in result
        assert result["success"] is True

    async def test_error_raises_tool_error(self, mock_morgen_client):
        """Test that errors raise ToolError."""
        mock_morgen_client.list_calendars.side_effect = MorgenAPIError(
            "Test error", status_code=500
        )

        with pytest.raises(ToolError, match="API error.*500"):
            await list_calendars()

    async def test_list_response_has_count(self, mock_morgen_client):
        """Test that list responses include count."""
        mock_morgen_client.list_calendars.return_value = []

        result = await list_calendars()

        assert "count" in result
        assert result["count"] == 0


class TestBatchDeleteEvents:
    """Tests for batch_delete_events tool."""

    async def test_batch_delete_success(self, mock_morgen_client, sample_account_id):
        """Test successful batch deletion."""
        # Create two event IDs with proper Morgen structure
        evt_id1 = make_event_id("test@example.com", "uid1", sample_account_id)
        evt_id2 = make_event_id("test@example.com", "uid2", sample_account_id)
        virtual_evt1 = register_id(evt_id1)
        virtual_evt2 = register_id(evt_id2)
        mock_morgen_client.delete_event.return_value = None

        result = await batch_delete_events(event_ids=[virtual_evt1, virtual_evt2])

        assert result["deleted"] == [virtual_evt1, virtual_evt2]
        assert result["failed"] == []
        assert "Deleted 2" in result["summary"]

    async def test_batch_delete_unregistered_id(
        self, mock_morgen_client, sample_account_id
    ):
        """Test batch deletion with unregistered event ID."""
        evt_id1 = make_event_id("test@example.com", "uid1", sample_account_id)
        virtual_evt1 = register_id(evt_id1)
        mock_morgen_client.delete_event.return_value = None

        result = await batch_delete_events(event_ids=[virtual_evt1, "unregistered"])

        assert result["deleted"] == [virtual_evt1]
        assert len(result["failed"]) == 1
        assert result["failed"][0]["id"] == "unregistered"
        assert result["failed"][0]["error"] == (
            "Event with ID 'unregistered' not found. Call morgen_list_events first."
        )

    async def test_batch_delete_partial_failure(
        self, mock_morgen_client, sample_account_id
    ):
        """A 404 item is already gone, a 500 item fails, a 204 item is deleted."""
        evt_id1 = make_event_id("test@example.com", "uid1", sample_account_id)
        evt_id2 = make_event_id("test@example.com", "uid2", sample_account_id)
        evt_id3 = make_event_id("test@example.com", "uid3", sample_account_id)
        virtual_evt1 = register_id(evt_id1)
        virtual_evt2 = register_id(evt_id2)
        virtual_evt3 = register_id(evt_id3)

        outcomes = {
            evt_id1: None,
            evt_id2: MorgenAPIError("Event not found", status_code=404),
            evt_id3: MorgenAPIError("Server error", status_code=500),
        }

        async def fake_delete(request, series_update_mode):
            outcome = outcomes[request.id]
            if outcome is not None:
                raise outcome

        mock_morgen_client.delete_event.side_effect = fake_delete

        ctx = AsyncMock()
        result = await batch_delete_events(
            event_ids=[virtual_evt1, virtual_evt2, virtual_evt3], ctx=ctx
        )

        assert result["deleted"] == [virtual_evt1]
        assert result["alreadyGone"] == [virtual_evt2]
        assert [f["id"] for f in result["failed"]] == [virtual_evt3]
        assert result["summary"] == "Deleted 1, failed 1, already gone 1"
        # Only the genuine failure warns.
        ctx.warning.assert_awaited_once()
        assert virtual_evt3 in ctx.warning.call_args[0][0]

    async def test_batch_delete_all_already_gone(
        self, mock_morgen_client, sample_account_id
    ):
        event_ids = [
            register_id(make_event_id("test@example.com", uid, sample_account_id))
            for uid in ("uid1", "uid2")
        ]
        mock_morgen_client.delete_event.side_effect = MorgenAPIError(
            "Event not found", status_code=404
        )
        ctx = AsyncMock()

        result = await batch_delete_events(event_ids=event_ids, ctx=ctx)

        assert result == {
            "deleted": [],
            "failed": [],
            "alreadyGone": event_ids,
            "summary": "Deleted 0, failed 0, already gone 2",
        }
        ctx.warning.assert_not_awaited()

    async def test_batch_delete_cancelled_item_fails(
        self, mock_morgen_client, sample_event_id
    ):
        virtual_id = register_id(sample_event_id)
        mock_morgen_client.delete_event.side_effect = asyncio.CancelledError()

        result = await batch_delete_events(event_ids=[virtual_id])

        assert result["deleted"] == []
        assert result["failed"] == [{"id": virtual_id, "error": "CancelledError"}]

    @pytest.mark.parametrize("mode", ["future", "all"])
    async def test_batch_delete_series_missing_anchor_fails(
        self, mock_morgen_client, sample_account_id, mode
    ):
        """Under future/all a 404 anchor is a failure, never alreadyGone."""
        evt_id1 = make_event_id("test@example.com", "uid1", sample_account_id)
        evt_id2 = make_event_id("test@example.com", "uid2", sample_account_id)
        virtual_evt1 = register_id(evt_id1)
        virtual_evt2 = register_id(evt_id2)

        async def fake_delete(request, series_update_mode):
            if request.id == evt_id2:
                raise MorgenAPIError("Event not found", status_code=404)

        mock_morgen_client.delete_event.side_effect = fake_delete

        ctx = AsyncMock()
        result = await batch_delete_events(
            event_ids=[virtual_evt1, virtual_evt2],
            series_update_mode=mode,
            ctx=ctx,
        )

        assert result["deleted"] == [virtual_evt1]
        assert "alreadyGone" not in result
        assert [f["id"] for f in result["failed"]] == [virtual_evt2]
        assert f"'{mode}' series delete was not applied" in result["failed"][0]["error"]
        assert result["summary"] == "Deleted 1, failed 1"
        ctx.warning.assert_awaited_once()

    async def test_batch_delete_all_success_omits_already_gone(
        self, mock_morgen_client, sample_account_id
    ):
        evt_id = make_event_id("test@example.com", "uid1", sample_account_id)
        mock_morgen_client.delete_event.return_value = None
        result = await batch_delete_events(event_ids=[register_id(evt_id)])
        assert "alreadyGone" not in result
        assert result["summary"] == "Deleted 1, failed 0"

    async def test_batch_delete_empty_item_id(self, mock_morgen_client):
        result = await batch_delete_events(event_ids=[""])
        assert result["failed"] == [{"id": "", "error": "event_id cannot be empty"}]
        mock_morgen_client.delete_event.assert_not_called()

    async def test_batch_delete_empty_list(self, mock_morgen_client):
        """Test batch deletion with empty list."""
        result = await batch_delete_events(event_ids=[])

        assert result["deleted"] == []
        assert result["failed"] == []
        assert "No events" in result["message"]


class TestBatchUpdateEvents:
    """Tests for batch_update_events tool."""

    async def test_batch_update_success(self, mock_morgen_client, sample_account_id):
        """Test successful batch update."""
        evt_id1 = make_event_id("test@example.com", "uid1", sample_account_id)
        evt_id2 = make_event_id("test@example.com", "uid2", sample_account_id)
        virtual_evt1 = register_id(evt_id1)
        virtual_evt2 = register_id(evt_id2)
        mock_morgen_client.update_event.return_value = None

        result = await batch_update_events(
            updates=[
                {"event_id": virtual_evt1, "title": "New Title 1"},
                {"event_id": virtual_evt2, "title": "New Title 2"},
            ]
        )

        assert result["updated"] == [virtual_evt1, virtual_evt2]
        assert result["failed"] == []
        assert "Updated 2" in result["summary"]

    async def test_batch_update_unregistered_id(
        self, mock_morgen_client, sample_account_id
    ):
        """Test batch update with unregistered event ID."""
        evt_id1 = make_event_id("test@example.com", "uid1", sample_account_id)
        virtual_evt1 = register_id(evt_id1)
        mock_morgen_client.update_event.return_value = None

        result = await batch_update_events(
            updates=[
                {"event_id": virtual_evt1, "title": "New Title"},
                {"event_id": "unregistered", "title": "Will Fail"},
            ]
        )

        assert result["updated"] == [virtual_evt1]
        assert len(result["failed"]) == 1
        assert result["failed"][0]["id"] == "unregistered"

    async def test_batch_update_missing_event_id(self, mock_morgen_client):
        """Test batch update with missing event_id."""
        result = await batch_update_events(
            updates=[
                {"title": "No Event ID"},
            ]
        )

        assert result["updated"] == []
        assert len(result["failed"]) == 1
        assert "Missing event_id" in result["failed"][0]["error"]

    @pytest.mark.parametrize("bad_id", ["", "   "])
    async def test_batch_update_empty_event_id(self, mock_morgen_client, bad_id):
        result = await batch_update_events(
            updates=[{"event_id": bad_id, "start": "2023-03-15T14:00:00"}]
        )

        assert result["failed"] == [{"id": bad_id, "error": "event_id cannot be empty"}]
        mock_morgen_client.update_event.assert_not_called()

    async def test_batch_update_event_id_must_be_a_string(self, mock_morgen_client):
        result = await batch_update_events(updates=[{"event_id": 123}])

        assert result["failed"] == [
            {"id": "(unknown)", "error": "event_id must be a string"}
        ]
        mock_morgen_client.update_event.assert_not_called()

    async def test_batch_update_timing_validation(
        self, mock_morgen_client, sample_account_id
    ):
        """Test batch update validates timing fields constraint."""
        evt_id1 = make_event_id("test@example.com", "uid1", sample_account_id)
        virtual_evt1 = register_id(evt_id1)

        result = await batch_update_events(
            updates=[
                {
                    "event_id": virtual_evt1,
                    "start": "2023-03-15T10:00:00",
                },  # Missing duration, time_zone, is_all_day
            ]
        )

        assert result["updated"] == []
        assert len(result["failed"]) == 1
        assert "all four" in result["failed"][0]["error"]

    async def test_batch_update_empty_list(self, mock_morgen_client):
        """Test batch update with empty list."""
        result = await batch_update_events(updates=[])

        assert result["updated"] == []
        assert result["failed"] == []
        assert "No updates" in result["message"]

    async def test_batch_update_partial_failure(
        self, mock_morgen_client, sample_account_id
    ):
        """Test batch update with partial API failure."""
        evt_id1 = make_event_id("test@example.com", "uid1", sample_account_id)
        evt_id2 = make_event_id("test@example.com", "uid2", sample_account_id)
        virtual_evt1 = register_id(evt_id1)
        virtual_evt2 = register_id(evt_id2)

        mock_morgen_client.update_event.side_effect = [
            None,
            MorgenAPIError("Event not found", status_code=404),
        ]

        result = await batch_update_events(
            updates=[
                {"event_id": virtual_evt1, "title": "Updated"},
                {"event_id": virtual_evt2, "title": "Will Fail"},
            ]
        )

        assert virtual_evt1 in result["updated"]
        assert result["failed"] == [
            {
                "id": virtual_evt2,
                "error": (
                    f"Event with ID '{virtual_evt2}' no longer exists (deleted, "
                    "cancelled, or not retrievable from the calendar provider). "
                    "Re-list events to refresh IDs."
                ),
            }
        ]

    async def test_batch_update_unknown_id(self, mock_morgen_client):
        result = await batch_update_events(
            updates=[{"event_id": "nonexist", "start": "2023-03-15T14:00:00"}]
        )
        assert result["failed"] == [
            {
                "id": "nonexist",
                "error": "Event with ID 'nonexist' not found. Call morgen_list_events first.",
            }
        ]
        mock_morgen_client.update_event.assert_not_called()

    async def test_batch_update_cancelled_item_fails(
        self, mock_morgen_client, sample_event_id
    ):
        virtual_id = register_id(sample_event_id)
        mock_morgen_client.update_event.side_effect = asyncio.CancelledError()

        result = await batch_update_events(
            updates=[{"event_id": virtual_id, "title": "Updated"}]
        )

        assert result["updated"] == []
        assert result["failed"] == [{"id": virtual_id, "error": "CancelledError"}]


class TestContextWarnings:
    """Tests for Context warning/progress integration in event tools."""

    async def test_list_events_warns_on_account_failure(
        self, mock_morgen_client, sample_calendar, sample_account_id
    ):
        """list_events calls ctx.warning when an account fetch fails."""
        # Set up a second account that will fail
        other_account_id = "bbbb00000000000000000002"
        other_cal_id = make_calendar_id(other_account_id, "other@test.com")
        other_cal = Calendar(
            id=other_cal_id,
            account_id=other_account_id,
            integration_id="o365",
        )
        mock_morgen_client.list_calendars.return_value = [sample_calendar, other_cal]

        async def _list_events(**kwargs):
            if kwargs["account_id"] == other_account_id:
                raise MorgenAPIError("timeout", status_code=504)
            return []

        mock_morgen_client.list_events.side_effect = _list_events

        ctx = AsyncMock()
        result = await list_events(
            start="2025-01-01T00:00:00",
            end="2025-01-02T00:00:00",
            ctx=ctx,
        )
        result = result.model_dump()

        assert result["count"] == 0
        ctx.warning.assert_awaited_once()
        warning_msg = ctx.warning.call_args[0][0]
        # The warning must reference the *virtual* ID — raw Morgen IDs
        # (email-bearing when decoded) never surface in client-visible text.
        assert register_id(other_account_id) in warning_msg
        assert other_account_id not in warning_msg

    async def test_list_events_reports_progress(
        self, mock_morgen_client, sample_calendar
    ):
        """list_events calls ctx.report_progress for multi-account fetches."""
        mock_morgen_client.list_calendars.return_value = [sample_calendar]
        mock_morgen_client.list_events.return_value = []

        ctx = AsyncMock()
        await list_events(
            start="2025-01-01T00:00:00",
            end="2025-01-02T00:00:00",
            ctx=ctx,
        )

        ctx.report_progress.assert_awaited_once_with(1, 1)

    async def test_list_events_warns_on_bare_bounds_with_non_utc_display_timezone(
        self, mock_morgen_client, sample_calendar_id
    ):
        """Bare bounds with non-UTC display_timezone emit a UTC interpretation warning."""
        mock_morgen_client.list_events.return_value = []
        virtual_cal = register_id(sample_calendar_id)
        ctx = AsyncMock()

        await list_events(
            start="2026-11-14T12:00:00",
            end="2026-11-14T16:00:00",
            calendar_ids=[virtual_cal],
            display_timezone="America/Chicago",
            ctx=ctx,
        )

        ctx.warning.assert_awaited_once()
        warning_msg = ctx.warning.call_args[0][0]
        assert "UTC" in warning_msg
        assert "time_zone" in warning_msg

    async def test_list_events_no_warning_when_offset_or_time_zone_provided(
        self, mock_morgen_client, sample_calendar_id
    ):
        mock_morgen_client.list_events.return_value = []
        virtual_cal = register_id(sample_calendar_id)
        ctx = AsyncMock()

        await list_events(
            start="2026-11-14T12:00:00-06:00",
            end="2026-11-14T16:00:00-06:00",
            calendar_ids=[virtual_cal],
            display_timezone="America/Chicago",
            ctx=ctx,
        )
        await list_events(
            start="2026-11-14T12:00:00",
            end="2026-11-14T16:00:00",
            calendar_ids=[virtual_cal],
            display_timezone="America/Chicago",
            time_zone="America/Chicago",
            ctx=ctx,
        )

        ctx.warning.assert_not_awaited()

    async def test_batch_delete_warns_on_failure(
        self, mock_morgen_client, sample_account_id
    ):
        """batch_delete_events calls ctx.warning on per-item failure."""
        evt_id = make_event_id("test@example.com", "uid1", sample_account_id)
        virtual_evt = register_id(evt_id)
        mock_morgen_client.delete_event.side_effect = MorgenAPIError(
            "Server error", status_code=500
        )

        ctx = AsyncMock()
        result = await batch_delete_events(event_ids=[virtual_evt], ctx=ctx)

        assert len(result["failed"]) == 1
        ctx.warning.assert_awaited_once()
        assert virtual_evt in ctx.warning.call_args[0][0]

    async def test_batch_update_warns_on_failure(
        self, mock_morgen_client, sample_account_id
    ):
        """batch_update_events calls ctx.warning on per-item failure."""
        evt_id = make_event_id("test@example.com", "uid1", sample_account_id)
        virtual_evt = register_id(evt_id)
        mock_morgen_client.update_event.side_effect = MorgenAPIError(
            "Not found", status_code=404
        )

        ctx = AsyncMock()
        result = await batch_update_events(
            updates=[{"event_id": virtual_evt, "title": "Fail"}], ctx=ctx
        )

        assert len(result["failed"]) == 1
        error = result["failed"][0]["error"]
        assert error.count(virtual_evt) == 1
        ctx.warning.assert_awaited_once_with(error)

    async def test_tools_work_without_context(
        self, mock_morgen_client, sample_calendar
    ):
        """Tools still work when ctx is None (direct test calls)."""
        mock_morgen_client.list_calendars.return_value = [sample_calendar]
        mock_morgen_client.list_events.return_value = []

        # No ctx argument — should not raise
        result = await list_events(
            start="2025-01-01T00:00:00",
            end="2025-01-02T00:00:00",
        )
        result = result.model_dump()
        assert result["count"] == 0


class TestEventRecurrenceAndAlerts:
    """Tests for the new recurrence_rules / alerts / google_color_id params."""

    async def test_create_event_with_recurrence(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        new_event_id = make_event_id("test@example.com", "rec_evt", sample_account_id)
        mock_morgen_client.create_event.return_value = EventCreateResponse(
            event=CreatedEventInfo(
                id=new_event_id,
                calendar_id=sample_calendar_id,
                account_id=sample_account_id,
            )
        )
        virtual_cal = register_id(sample_calendar_id)

        await create_event(
            calendar_id=virtual_cal,
            title="Standup",
            start="2023-03-15T09:00:00",
            duration="PT15M",
            time_zone="Europe/Berlin",
            recurrence_rules=[
                {"frequency": "weekly", "interval": 1, "by_day": ["mo", "we", "fr"]}
            ],
        )

        sent_request = mock_morgen_client.create_event.call_args.args[0]
        assert sent_request.recurrence_rules is not None
        rule = sent_request.recurrence_rules[0]
        assert rule.frequency == "weekly"
        assert rule.interval == 1
        assert [d.day for d in rule.by_day] == ["mo", "we", "fr"]

    async def test_create_event_with_alerts(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        new_event_id = make_event_id("test@example.com", "alert_evt", sample_account_id)
        mock_morgen_client.create_event.return_value = EventCreateResponse(
            event=CreatedEventInfo(
                id=new_event_id,
                calendar_id=sample_calendar_id,
                account_id=sample_account_id,
            )
        )
        virtual_cal = register_id(sample_calendar_id)

        await create_event(
            calendar_id=virtual_cal,
            title="Reminder me",
            start="2023-03-15T09:00:00",
            duration="PT30M",
            time_zone="Europe/Berlin",
            alerts=["-PT15M", "-PT1H"],
        )

        sent_request = mock_morgen_client.create_event.call_args.args[0]
        assert sent_request.alerts is not None
        assert len(sent_request.alerts) == 2
        offsets = {a.trigger.offset for a in sent_request.alerts.values()}
        assert offsets == {"-PT15M", "-PT1H"}

    async def test_create_event_alerts_and_default_alerts_conflict(
        self, mock_morgen_client, sample_calendar_id
    ):
        virtual_cal = register_id(sample_calendar_id)
        with pytest.raises(ToolError, match="mutually exclusive"):
            await create_event(
                calendar_id=virtual_cal,
                title="Conflict",
                start="2023-03-15T09:00:00",
                duration="PT15M",
                time_zone="Europe/Berlin",
                alerts=["-PT15M"],
                use_default_alerts=True,
            )

    async def test_create_event_invalid_alert_offset(
        self, mock_morgen_client, sample_calendar_id
    ):
        virtual_cal = register_id(sample_calendar_id)
        with pytest.raises(ToolError, match="Validation error.*offset"):
            await create_event(
                calendar_id=virtual_cal,
                title="X",
                start="2023-03-15T09:00:00",
                duration="PT15M",
                time_zone="Europe/Berlin",
                alerts=["PT15M"],  # missing minus sign
            )

    async def test_create_event_invalid_recurrence_frequency(
        self, mock_morgen_client, sample_calendar_id
    ):
        virtual_cal = register_id(sample_calendar_id)
        with pytest.raises(ToolError, match="Validation error"):
            await create_event(
                calendar_id=virtual_cal,
                title="X",
                start="2023-03-15T09:00:00",
                duration="PT15M",
                time_zone="Europe/Berlin",
                recurrence_rules=[{"frequency": "fortnightly"}],
            )

    async def test_create_event_invalid_google_color(
        self, mock_morgen_client, sample_calendar_id
    ):
        virtual_cal = register_id(sample_calendar_id)
        with pytest.raises(ToolError, match="google_color_id"):
            await create_event(
                calendar_id=virtual_cal,
                title="X",
                start="2023-03-15T09:00:00",
                duration="PT15M",
                time_zone="Europe/Berlin",
                google_color_id="99",
            )

    async def test_update_event_with_alerts(self, mock_morgen_client, sample_event_id):
        virtual_evt = register_id(sample_event_id)
        await update_event(
            event_id=virtual_evt,
            alerts=["-PT5M"],
        )
        sent_request = mock_morgen_client.update_event.call_args.args[0]
        assert sent_request.alerts is not None
        assert len(sent_request.alerts) == 1

    async def test_update_event_with_use_default_alerts(
        self, mock_morgen_client, sample_event_id
    ):
        virtual_evt = register_id(sample_event_id)
        await update_event(
            event_id=virtual_evt,
            use_default_alerts=True,
        )
        sent_request = mock_morgen_client.update_event.call_args.args[0]
        assert sent_request.use_default_alerts is True

    async def test_update_event_recurrence_replaces(
        self, mock_morgen_client, sample_event_id
    ):
        virtual_evt = register_id(sample_event_id)
        await update_event(
            event_id=virtual_evt,
            recurrence_rules=[{"frequency": "daily"}],
        )
        sent_request = mock_morgen_client.update_event.call_args.args[0]
        assert sent_request.recurrence_rules is not None
        assert sent_request.recurrence_rules[0].frequency == "daily"


class TestFormatFullEventExposesMetadata:
    """The full-format event output should expose metadata, recurrence, alerts."""

    async def test_full_format_surfaces_category_and_task(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        from morgenmcp.models import EventMetadata

        evt_id = make_event_id("a@b.com", "uid_meta", sample_account_id)
        evt = Event(
            id=evt_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Meta",
            start="2025-01-01T10:00:00",
            duration="PT1H",
            metadata=EventMetadata(
                category_id="cat-uuid",
                category_name="Deep Work",
                category_color="#CCEACD",
                task_id="task-uuid",
                progress="needs-action",
            ),
        )
        mock_morgen_client.list_events.return_value = [evt]
        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2025-01-01T00:00:00",
            end="2025-01-02T00:00:00",
            calendar_ids=[virtual_cal],
        )
        result = result.model_dump()
        ev_out = result["events"][0]
        assert ev_out["categoryId"] == "cat-uuid"
        assert ev_out["categoryName"] == "Deep Work"
        assert ev_out["categoryColor"] == "#CCEACD"
        # taskId is virtualized
        assert len(ev_out["taskId"]) == 7

    async def test_full_format_surfaces_routine_and_scheduling_metadata(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        """canBeCompleted / isAutoScheduled / progress reach the client."""
        from morgenmcp.models import EventMetadata

        evt_id = make_event_id("a@b.com", "uid_routine", sample_account_id)
        evt = Event(
            id=evt_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Morning walk",
            start="2025-01-01T06:00:00",
            duration="PT1H",
            metadata=EventMetadata(
                can_be_completed=True,
                is_auto_scheduled=True,
                progress="needs-action",
            ),
        )
        mock_morgen_client.list_events.return_value = [evt]
        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2025-01-01T00:00:00",
            end="2025-01-02T00:00:00",
            calendar_ids=[virtual_cal],
        )
        result = result.model_dump()
        ev_out = result["events"][0]
        assert ev_out["canBeCompleted"] is True
        assert ev_out["isAutoScheduled"] is True
        assert ev_out["progress"] == "needs-action"

    async def test_full_format_keeps_false_metadata_flags(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        """Explicit false metadata flags survive event serialization."""
        from morgenmcp.models import EventMetadata

        evt_id = make_event_id("a@b.com", "uid_false", sample_account_id)
        evt = Event(
            id=evt_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Ordinary",
            start="2025-01-01T10:00:00",
            duration="PT1H",
            metadata=EventMetadata(can_be_completed=False, is_auto_scheduled=False),
        )
        mock_morgen_client.list_events.return_value = [evt]
        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2025-01-01T00:00:00",
            end="2025-01-02T00:00:00",
            calendar_ids=[virtual_cal],
        )
        result = result.model_dump()
        ev_out = result["events"][0]
        assert ev_out["canBeCompleted"] is False
        assert ev_out["isAutoScheduled"] is False
        # no metadata at all -> keys dropped entirely
        assert "progress" not in ev_out

    async def test_full_format_surfaces_recurrence_rules(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        from morgenmcp.models import NDay, RecurrenceRule

        evt_id = make_event_id("a@b.com", "uid_rec", sample_account_id)
        evt = Event(
            id=evt_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Rec",
            start="2025-01-01T10:00:00",
            duration="PT1H",
            recurrence_rules=[
                RecurrenceRule(
                    frequency="weekly",
                    interval=2,
                    by_day=[NDay(day="mo"), NDay(day="we")],
                )
            ],
        )
        mock_morgen_client.list_events.return_value = [evt]
        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2025-01-01T00:00:00",
            end="2025-01-02T00:00:00",
            calendar_ids=[virtual_cal],
        )
        result = result.model_dump()
        ev_out = result["events"][0]
        assert ev_out["isRecurring"] is True
        assert ev_out["recurrenceRules"][0]["frequency"] == "weekly"
        assert ev_out["recurrenceRules"][0]["interval"] == 2
        assert ev_out["recurrenceRules"][0]["byDay"] == ["mo", "we"]

    async def test_full_format_surfaces_alerts(
        self, mock_morgen_client, sample_calendar_id, sample_account_id
    ):
        from morgenmcp.models import Alert, OffsetTrigger

        evt_id = make_event_id("a@b.com", "uid_alert", sample_account_id)
        evt = Event(
            id=evt_id,
            calendar_id=sample_calendar_id,
            account_id=sample_account_id,
            integration_id="google",
            title="Alerted",
            start="2025-01-01T10:00:00",
            duration="PT1H",
            alerts={
                "id1": Alert(trigger=OffsetTrigger(offset="-PT15M")),
            },
        )
        mock_morgen_client.list_events.return_value = [evt]
        virtual_cal = register_id(sample_calendar_id)

        result = await list_events(
            start="2025-01-01T00:00:00",
            end="2025-01-02T00:00:00",
            calendar_ids=[virtual_cal],
        )
        result = result.model_dump()
        ev_out = result["events"][0]
        assert ev_out["alerts"] == [{"offset": "-PT15M", "action": "display"}]


class TestBatchUpdateInputValidation:
    """batch_update_events rejects bad input like update_event, before the API."""

    @pytest.mark.parametrize(
        ("bad_fields", "expected"),
        [
            ({"google_color_id": "99"}, "google_color_id must be a string"),
            ({"google_color_id": []}, "google_color_id must be a string"),
            ({"google_color_id": 5}, "google_color_id must be a string"),
            ({"privacy": "typo"}, "privacy must be one of"),
            ({"privacy": ["public"]}, "privacy must be one of"),
            ({"free_busy_status": "typo"}, "free_busy_status must be one of"),
            ({"free_busy_status": {}}, "free_busy_status must be one of"),
            (
                {
                    "start": 5,
                    "duration": "PT1H",
                    "time_zone": "Europe/Berlin",
                    "is_all_day": False,
                },
                "'start' must be a string",
            ),
            (
                {
                    "start": "2023-03-15T14:00:00",
                    "duration": ["PT1H"],
                    "time_zone": "Europe/Berlin",
                    "is_all_day": False,
                },
                "'duration' must be a string",
            ),
            (
                {
                    "start": "2023-03-15T14:00:00",
                    "duration": "PT1H",
                    "time_zone": ["Europe/Berlin"],
                    "is_all_day": False,
                },
                "'timeZone' must be a string",
            ),
            ({"alerts": "-PT15M"}, "alerts must be a list"),
            ({"alerts": {}, "title": "New"}, "alerts must be a list"),
            ({"alerts": ""}, "alerts must be a list"),
            ({"alerts": False}, "alerts must be a list"),
            ({"recurrence_rules": {}}, "recurrence_rules must be a list"),
            ({"recurrence_rules": "daily"}, "recurrence_rules must be a list"),
            ({"recurrence_rules": 0}, "recurrence_rules must be a list"),
            ({"location": False}, "location must be a string"),
            ({"location": 0}, "location must be a string"),
            ({"location": []}, "location must be a string"),
            ({"alerts": [["-PT15M"]]}, "alert offset must be a string"),
            (
                {"recurrence_rules": [{"frequency": ["daily"]}]},
                "Invalid recurrence frequency",
            ),
            (
                {"start": "2023-03-15T14:00:00"},
                "all four must be provided together",
            ),
            (
                {
                    "start": "",
                    "duration": "PT1H",
                    "time_zone": "Europe/Berlin",
                    "is_all_day": False,
                },
                "cannot be empty",
            ),
            (
                {
                    "start": "2023-03-15T14:00:00",
                    "duration": "nope",
                    "time_zone": "Europe/Berlin",
                    "is_all_day": False,
                },
                "duration",
            ),
            (
                {"alerts": ["-PT15M"], "use_default_alerts": True},
                "mutually exclusive",
            ),
            ({"alerts": ["15 minutes"]}, "alert"),
            (
                {"recurrence_rules": [{"frequency": "fortnightly"}]},
                "frequency",
            ),
        ],
    )
    async def test_invalid_fields_fail_before_api_without_warning(
        self, mock_morgen_client, sample_event_id, bad_fields, expected
    ):
        virtual_evt = register_id(sample_event_id)
        ctx = AsyncMock()

        result = await batch_update_events(
            updates=[{"event_id": virtual_evt, **bad_fields}], ctx=ctx
        )

        assert result["updated"] == []
        assert len(result["failed"]) == 1
        assert result["failed"][0]["id"] == virtual_evt
        error = result["failed"][0]["error"]
        assert expected in error
        assert "unhashable" not in error
        assert "object has no attribute" not in error
        mock_morgen_client.update_event.assert_not_called()
        ctx.warning.assert_not_awaited()

    @pytest.mark.parametrize(
        "bad_fields",
        [{"privacy": "typo"}, {"free_busy_status": "typo"}],
    )
    async def test_invalid_enum_field_does_not_reach_client(
        self, mock_morgen_client, sample_event_id, bad_fields
    ):
        good = register_id(sample_event_id)
        bad = register_id(sample_event_id + "x")
        ctx = AsyncMock()

        result = await batch_update_events(
            updates=[
                {"event_id": bad, **bad_fields},
                {"event_id": good, "privacy": "private", "free_busy_status": "free"},
            ],
            ctx=ctx,
        )

        assert result["updated"] == [good]
        assert [f["id"] for f in result["failed"]] == [bad]
        mock_morgen_client.update_event.assert_awaited_once()
        sent = mock_morgen_client.update_event.call_args.args[0]
        assert (sent.privacy, sent.free_busy_status) == ("private", "free")
        ctx.warning.assert_not_awaited()

    async def test_intentional_clears_still_dispatch(
        self, mock_morgen_client, sample_calendar_email, sample_account_id
    ):
        ids = [
            register_id(
                make_event_id(
                    sample_calendar_email, f"evt_clear_{n}", sample_account_id
                )
            )
            for n in range(3)
        ]

        result = await batch_update_events(
            updates=[
                {"event_id": ids[0], "recurrence_rules": []},
                {"event_id": ids[1], "location": ""},
                {"event_id": ids[2], "alerts": []},
            ]
        )

        assert result["failed"] == []
        assert result["updated"] == ids
        sent = [c.args[0] for c in mock_morgen_client.update_event.call_args_list]
        assert len(sent) == 3
        assert sent[0].recurrence_rules == []
        assert sent[1].locations == {}
        assert sent[2].alerts is None

    async def test_valid_items_still_applied_alongside_invalid_ones(
        self, mock_morgen_client, sample_event_id
    ):
        good = register_id(sample_event_id)
        bad = register_id(sample_event_id + "x")

        result = await batch_update_events(
            updates=[
                {"event_id": bad, "google_color_id": "99"},
                {"event_id": good, "google_color_id": "11"},
            ]
        )

        assert result["updated"] == [good]
        assert [f["id"] for f in result["failed"]] == [bad]
        mock_morgen_client.update_event.assert_awaited_once()
        sent = mock_morgen_client.update_event.call_args.args[0]
        assert sent.google_color_id == "11"


class TestCalendarIdConsistency:
    """Bare calendar-ID lookups report a clean error, ID first."""

    @pytest.mark.parametrize("bad_id", ["", "   "])
    async def test_create_event_empty_calendar_id(self, mock_morgen_client, bad_id):
        with pytest.raises(ToolError, match="calendar_id cannot be empty"):
            await create_event(
                calendar_id=bad_id,
                title="X",
                start="2023-03-15T09:00:00",
                duration="PT15M",
                time_zone="Europe/Berlin",
            )

    async def test_create_event_unknown_calendar_id_beats_field_errors(
        self, mock_morgen_client
    ):
        with pytest.raises(
            ToolError,
            match="Calendar with ID 'nonexist' not found. "
            "Call morgen_list_calendars first.",
        ) as e:
            await create_event(
                calendar_id="nonexist",
                title="",
                start="garbage",
                duration="PT15M",
                time_zone="Europe/Berlin",
            )
        assert "Unexpected error" not in str(e.value)
        mock_morgen_client.create_event.assert_not_called()

    async def test_list_events_unknown_calendar_id(self, mock_morgen_client):
        with pytest.raises(
            ToolError,
            match="Calendar with ID 'nonexist' not found. "
            "Call morgen_list_calendars first.",
        ) as e:
            await list_events(
                start="2025-01-01T00:00:00",
                end="2025-01-02T00:00:00",
                calendar_ids=["nonexist"],
            )
        assert "Unexpected error" not in str(e.value)

    async def test_update_calendar_metadata_empty_id(self, mock_morgen_client):
        with pytest.raises(ToolError, match="calendar_id cannot be empty"):
            await update_calendar_metadata(calendar_id="", busy=True)

    async def test_update_calendar_metadata_unknown_id_beats_missing_fields(
        self, mock_morgen_client
    ):
        with pytest.raises(
            ToolError,
            match="Calendar with ID 'nonexist' not found. "
            "Call morgen_list_calendars first.",
        ):
            await update_calendar_metadata(calendar_id="nonexist")
        mock_morgen_client.update_calendar_metadata.assert_not_called()
