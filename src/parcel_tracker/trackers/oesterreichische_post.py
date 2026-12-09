"""Österreichische Post (Austria) tracker (web scraping). Synthetic fixtures used for tests; selectors may need tuning at deploy time on real HTML."""

from __future__ import annotations

import logging
import re
from typing import ClassVar

from bs4 import BeautifulSoup

from parcel_tracker.core.event_status import is_negated_delivery
from parcel_tracker.core.http_client import HttpClient
from parcel_tracker.core.tracker_base import (
    AbstractTracker,
    TrackingResult,
    classify_exception,
    classify_status,
    last_location_from,
    select_first,
)
from parcel_tracker.db.models import ShipmentStatus, TrackingEvent

logger = logging.getLogger(__name__)


# Multi-locale status keywords (DE primary, EN secondary) for Österreichische Post.
# Austrian variant of German uses identical terms for these statuses.
_STATUS_KEYWORDS: dict[ShipmentStatus, tuple[str, ...]] = {
    ShipmentStatus.DELIVERED: (
        "zugestellt",
        "delivered",
    ),
    ShipmentStatus.OUT_FOR_DELIVERY: (
        "in zustellung",
        "out for delivery",
    ),
    ShipmentStatus.IN_TRANSIT: (
        "unterwegs",
        "in transit",
        "im verteilzentrum",
        "verteilzentrum verlassen",
        "sortiert",
    ),
    ShipmentStatus.EXCEPTION: ("ausnahme", "exception", "problem"),
    ShipmentStatus.ALERT: ("warnung", "alert"),
    ShipmentStatus.RETURNED: (
        "retoure",
        "zurückgesandt",
        "zurueckgesandt",
        "returned",
        "return to sender",
    ),
    ShipmentStatus.PICKUP: (
        "übernommen",
        "uebernommen",
        "abgeholt",
        "picked up",
        "shipment information sent",
        "sendungsdaten erhalten",
        "sendungsdaten elektronisch",
    ),
}


class OesterreichischePostTracker(AbstractTracker):
    """Österreichische Post scraper (Tier S, priority 60). Austria national carrier."""

    name: ClassVar[str] = "oesterreichische_post"
    priority: ClassVar[int] = 60
    country_codes: ClassVar[list[str]] = ["AT"]
    tracking_id_patterns: ClassVar[list[re.Pattern[str]]] = [
        re.compile(r"^[A-Z]{2}\d{9}AT$"),  # UPU AT
        # 12-digit Austrian Post (collides with FedEx Express, Aramex 10-12, both
        # higher priority — this fires only as last resort within priority=60).
        re.compile(r"^\d{12}$"),
        # 14-digit Austrian Post (collides with DPD/GLS Europe priority=70 → they win).
        re.compile(r"^\d{14}$"),
    ]
    url_patterns: ClassVar[list[re.Pattern[str]]] = [
        re.compile(r"post\.at/sv/sendungssuche", re.IGNORECASE),
    ]

    TRACK_URL: ClassVar[str] = "https://www.post.at/sv/sendungssuche"

    def __init__(self, *, http_client: HttpClient | None = None) -> None:
        self._http_client = http_client or HttpClient(timeout=30.0)

    async def fetch(self, tracking_id: str) -> TrackingResult:
        normalized = tracking_id.upper().strip()
        try:
            response = await self._http_client.get(
                self.TRACK_URL,
                params={"snr": normalized},
            )
        except Exception as exc:  # noqa: BLE001 (instrumentation: any error → not found)
            logger.warning(
                "Österreichische Post fetch failed for %s: %s",
                normalized,
                exc,
                extra={"tracker": self.name, "tracking_id": normalized},
            )
            return TrackingResult(
                tracking_number=normalized,
                found=False,
                carrier_name="Österreichische Post",
                error=str(exc),
                error_kind=classify_exception(exc),
            )

        if response.status_code != 200:
            return TrackingResult(
                tracking_number=normalized,
                found=False,
                carrier_name="Österreichische Post",
                error=f"HTTP {response.status_code}",
                error_kind=classify_status(response.status_code),
            )

        return self._parse_html(normalized, response.text)

    def _parse_html(self, tracking_id: str, html: str) -> TrackingResult:
        soup = BeautifulSoup(html, "lxml")

        events: list[TrackingEvent] = []
        for row in soup.select(
            ".tracking-event, tr.tracking-event, .tracking-events tr, .shipment-events tr"
        ):
            date_el = select_first(row, ".event-date", ".tracking-date", ".date", "td:nth-child(1)")
            loc_el = select_first(
                row, ".event-location", ".tracking-location", ".location", "td:nth-child(2)"
            )
            desc_el = select_first(
                row,
                ".event-description",
                ".event-status",
                ".tracking-status-text",
                ".description",
                "td:nth-child(4)",
                "td:nth-child(3)",
            )
            if not desc_el:
                continue
            description = desc_el.get_text(strip=True)
            if not description:
                continue
            events.append(
                TrackingEvent(
                    time=date_el.get_text(strip=True) if date_el else "",
                    description=description,
                    location=loc_el.get_text(strip=True) if loc_el else None,
                    carrier="Österreichische Post",
                )
            )

        if not events:
            return TrackingResult(
                tracking_number=tracking_id,
                found=False,
                carrier_name="Österreichische Post",
            )

        status_el = select_first(
            soup, ".tracking-status", ".delivery-status", ".shipment-status", ".package-status"
        )
        status_raw = status_el.get_text(strip=True) if status_el else events[0].description
        status = self._map_status(status_raw)

        return TrackingResult(
            tracking_number=tracking_id,
            found=True,
            carrier_name="Österreichische Post",
            carrier_code="oesterreichische_post",
            status=status,
            last_event=events[0].description,
            last_location=last_location_from(events),
            last_event_time=events[0].time,
            events=events,
        )

    @staticmethod
    def _map_status(raw: str) -> ShipmentStatus:
        text = raw.lower()
        if is_negated_delivery(text):
            return ShipmentStatus.UNDELIVERED
        # Order matters: "in zustellung" (out for delivery) must be checked before
        # "zugestellt" (delivered) since the former contains "zustell" overlap risk
        # only on substring search; the keywords as defined are disjoint, but the
        # priority-based order ensures consistency with PostNL/bpost.
        for status in (
            ShipmentStatus.OUT_FOR_DELIVERY,
            ShipmentStatus.DELIVERED,
            ShipmentStatus.RETURNED,
            ShipmentStatus.IN_TRANSIT,
            ShipmentStatus.EXCEPTION,
            ShipmentStatus.ALERT,
            ShipmentStatus.PICKUP,
        ):
            for keyword in _STATUS_KEYWORDS[status]:
                if keyword in text:
                    return status
        return ShipmentStatus.NOT_FOUND
