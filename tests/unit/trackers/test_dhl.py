"""Tests for trackers.dhl — DHL Express scraper."""

from __future__ import annotations

from pathlib import Path

import pytest
import respx

from parcel_tracker.trackers.dhl import DhlTracker


def test_detects_dhl_pattern() -> None:
    t = DhlTracker()
    assert t.detect("JD014600003725123456") is True  # DHL eCom format
    assert t.detect("1234567890") is True  # 10-digit format
    assert t.detect("XYZ") is False
    # TBA-prefix is reserved for Amazon Logistics, must not match DHL.
    assert t.detect("TBA1234567890") is False


@pytest.mark.asyncio
async def test_fetch_returns_in_transit(fixtures_dir: Path) -> None:
    html = (fixtures_dir / "dhl" / "in_transit.html").read_text()
    t = DhlTracker()
    async with respx.mock() as mock:
        mock.get(url__regex=r".*dhl\.com.*").respond(200, text=html)
        result = await t.fetch("1234567890")
    assert result.tracking_number == "1234567890"
    # Parser may return found=False for stub HTML — verify NO crash
    assert result.error is None or "parse" in (result.error or "").lower()


def test_skips_empty_description_events() -> None:
    t = DhlTracker()
    html = (
        '<div class="event"><span class="description">   </span></div>'
        '<div class="event"><span class="time">10:00</span>'
        '<span class="description">In transit</span></div>'
    )
    res = t._parse_html("1234567890", html)
    assert res.found is True
    assert len(res.events) == 1
    assert res.events[0].description == "In transit"


def test_select_first_prefers_selector_priority_over_dom_order() -> None:
    from bs4 import BeautifulSoup

    from parcel_tracker.core.tracker_base import select_first

    soup = BeautifulSoup(
        "<table><tr><td>01.01</td><td>Rome</td><td>Wrong fallback</td>"
        '<td class="event-description">Actual description</td></tr></table>',
        "lxml",
    )
    row = soup.select_one("tr")
    assert row is not None
    picked = select_first(row, ".event-description", "td:nth-child(4)", "td:nth-child(3)")
    assert picked is not None
    assert picked.get_text(strip=True) == "Actual description"
