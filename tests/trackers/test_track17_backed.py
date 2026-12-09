"""Tests for Track17BackedTracker base class."""

from __future__ import annotations

import re
from typing import ClassVar
from unittest.mock import AsyncMock

from parcel_tracker.db.models import ShipmentStatus
from parcel_tracker.trackers._track17_backed import Track17BackedTracker
from parcel_tracker.trackers.track17 import Track17Tracker


class _DummyTracker(Track17BackedTracker):
    name: ClassVar[str] = "dummy"
    priority: ClassVar[int] = 50
    country_codes: ClassVar[list[str]] = ["XX"]
    tracking_id_patterns: ClassVar[list[re.Pattern[str]]] = [re.compile(r"^TEST.+$")]
    url_patterns: ClassVar[list[re.Pattern[str]]] = []
    CARRIER_NAME: ClassVar[str] = "Dummy Carrier"
    CARRIER_CODE: ClassVar[str] = "dummy"


async def test_returns_not_found_when_track17_not_configured() -> None:
    tracker = _DummyTracker(track17=None)
    result = await tracker.fetch("TEST12345")
    assert not result.found
    assert result.carrier_name == "Dummy Carrier"
    assert result.carrier_code == "dummy"
    assert result.error == "track17 not configured"


async def test_delegates_to_track17_and_rebrands() -> None:
    from parcel_tracker.core.tracker_base import TrackingResult
    from parcel_tracker.db.models import TrackingEvent

    track17_mock = AsyncMock(spec=Track17Tracker)
    track17_mock.fetch = AsyncMock(
        return_value=TrackingResult(
            tracking_number="TEST12345",
            found=True,
            carrier_name="track17",  # original (will be overridden)
            carrier_code="track17",  # original (will be overridden)
            status=ShipmentStatus.DELIVERED,
            events=[TrackingEvent(time="t", description="Delivered", location="X")],
            last_event="Delivered",
            last_event_time="t",
        )
    )

    tracker = _DummyTracker(track17=track17_mock)
    result = await tracker.fetch("test12345")  # lowercase; expect uppercase normalize call

    assert result.found
    assert result.carrier_name == "Dummy Carrier"  # rebranded
    assert result.carrier_code == "dummy"  # rebranded
    assert result.status == ShipmentStatus.DELIVERED
    track17_mock.fetch.assert_called_once_with("TEST12345")


def test_detect_matches_pattern() -> None:
    tracker = _DummyTracker()
    assert tracker.detect("TEST12345") is True
    assert tracker.detect("OTHER12345") is False


async def test_unconfigured_track17_backed_skips_source_and_records_last_check(tmp_path) -> None:
    from parcel_tracker.core.detector import CourierDetector
    from parcel_tracker.core.health import HealthManager, QuarantineThresholds
    from parcel_tracker.core.rate_limiter import RateLimiter
    from parcel_tracker.core.registry import TrackerRegistry
    from parcel_tracker.core.scheduler import check_parcel_now
    from parcel_tracker.core.shipments import has_tracking_source
    from parcel_tracker.db.migrations import init_schema
    from parcel_tracker.db.models import Parcel
    from parcel_tracker.db.notification_repository import NotificationRepository
    from parcel_tracker.db.repository import ParcelRepository

    db_path = str(tmp_path / "bot.db")
    await init_schema(db_path)
    repo = ParcelRepository(db_path)
    await repo.create(Parcel(tracking_number="TEST12345", user_id=1))

    unconfigured = _DummyTracker(track17=None)
    assert unconfigured.is_configured is False
    reg = TrackerRegistry()
    reg.register(unconfigured)
    detector = CourierDetector(reg)
    assert has_tracking_source("TEST12345", detector) is False

    rate_limiter = RateLimiter()
    rate_limiter.acquire = AsyncMock()  # type: ignore[method-assign]
    thresholds = QuarantineThresholds(
        level1_failures=3,
        level1_hours=1,
        level2_failures=5,
        level2_hours=6,
        level3_failures=10,
        level3_hours=24,
    )
    bd = {
        "parcel_repo": repo,
        "detector": detector,
        "health": HealthManager(AsyncMock(), thresholds=thresholds),
        "notifier": AsyncMock(),
        "prefs_repo": AsyncMock(),
        "rate_limiter": rate_limiter,
        "notif_repo": NotificationRepository(db_path),
    }
    outcome = await check_parcel_now(bd, user_id=1, tracking_number="TEST12345")
    assert outcome == "no_tracker"
    rate_limiter.acquire.assert_not_awaited()
    stored = await repo.get_for_user("TEST12345", user_id=1)
    assert stored is not None and stored.last_check_at is not None
