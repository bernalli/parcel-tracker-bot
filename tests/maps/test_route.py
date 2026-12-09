"""Tests for route waypoint building from tracking events."""

from __future__ import annotations

from parcel_tracker.db.models import TrackingEvent
from parcel_tracker.maps.route import build_route_waypoints


class _FakeGeocoder:
    def __init__(self, table: dict[str, tuple[float, float]]) -> None:
        self._t = table

    def geocode(self, location: str | None) -> tuple[float, float] | None:
        return self._t.get(location or "")


def test_builds_ordered_waypoints_skipping_ungeocodable() -> None:
    geo = _FakeGeocoder({"Milano, IT": (45.46, 9.19), "Roma, IT": (41.9, 12.5)})
    events = [
        TrackingEvent(time="t1", description="a", location="Milano, IT"),
        TrackingEvent(time="t2", description="b", location="Nowhere"),
        TrackingEvent(time="t3", description="c", location="Roma, IT"),
    ]
    assert build_route_waypoints(events, geo) == [(45.46, 9.19), (41.9, 12.5)]


def test_dedups_consecutive_identical_coords() -> None:
    geo = _FakeGeocoder({"Milano, IT": (45.46, 9.19), "Roma, IT": (41.9, 12.5)})
    events = [
        TrackingEvent(time="t1", description="a", location="Milano, IT"),
        TrackingEvent(time="t2", description="b", location="Milano, IT"),
        TrackingEvent(time="t3", description="c", location="Roma, IT"),
    ]
    assert build_route_waypoints(events, geo) == [(45.46, 9.19), (41.9, 12.5)]


def test_empty_when_nothing_geocodable() -> None:
    geo = _FakeGeocoder({})
    events = [TrackingEvent(time="t", description="x", location="Nowhere")]
    assert build_route_waypoints(events, geo) == []


def test_orders_mixed_timezone_iso_timestamps_by_utc() -> None:
    geo = _FakeGeocoder({"LaterCity": (41.9, 12.5), "EarlierCity": (45.46, 9.19)})
    events = [
        # 10:00Z = 10:00 UTC (actually later)
        TrackingEvent(time="2026-01-01T10:00:00Z", description="b", location="LaterCity"),
        # 11:00+02:00 = 09:00 UTC (actually earlier)
        TrackingEvent(time="2026-01-01T11:00:00+02:00", description="a", location="EarlierCity"),
    ]
    assert build_route_waypoints(events, geo) == [(45.46, 9.19), (41.9, 12.5)]


def test_parse_event_dt_extreme_timezone_offsets_do_not_overflow() -> None:
    from parcel_tracker.maps.route import parse_event_dt

    assert parse_event_dt("0001-01-01T00:00:00+14:00") is None
    assert parse_event_dt("9999-12-31T23:59:59-14:00") is None
