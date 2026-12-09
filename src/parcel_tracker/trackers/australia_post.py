"""Australia Post tracker (web scraping). Synthetic fixtures used for tests; selectors may need tuning at deploy time on real HTML."""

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


# Multi-locale status keywords (EN primary for Australia Post, plus DE/IT/PT/FR/ES) for cross-border shipments.
_STATUS_KEYWORDS: dict[ShipmentStatus, tuple[str, ...]] = {
    ShipmentStatus.DELIVERED: (
        "delivered",
        "zugestellt",
        "consegnato",
        "entregue",
        "livré",
        "entregado",
    ),
    ShipmentStatus.OUT_FOR_DELIVERY: (
        "out for delivery",
        "in zustellung",
        "in consegna",
        "saiu para entrega",
        "en cours de livraison",
        "en reparto",
    ),
    ShipmentStatus.IN_TRANSIT: (
        "in transit",
        "unterwegs",
        "in transito",
        "em trânsito",
        "en cours d'acheminement",
        "en transit",
        "en tránsito",
    ),
    ShipmentStatus.EXCEPTION: (
        "exception",
        "ausnahme",
        "eccezione",
        "exceção",
        "anomalie",
        "excepción",
    ),
    ShipmentStatus.ALERT: ("alert", "warnung", "avviso", "alerta", "alerte"),
    ShipmentStatus.RETURNED: (
        "returned",
        "return to sender",
        "retoure",
        "zurückgesandt",
        "restituito",
        "devolvido",
        "retour",
        "retourné",
    ),
    ShipmentStatus.PICKUP: (
        "picked up",
        "item received",
        "sender despatching",
        "abgeholt",
        "ritirato",
        "pris en charge",
    ),
}


class AustraliaPostTracker(AbstractTracker):
    """Australia Post scraper (Tier S, priority 80)."""

    name: ClassVar[str] = "australia_post"
    priority: ClassVar[int] = 80
    country_codes: ClassVar[list[str]] = ["AU"]
    tracking_id_patterns: ClassVar[list[re.Pattern[str]]] = [
        re.compile(r"^[A-Z]{2}\d{9}AU$"),  # UPU AU
        re.compile(r"^33[A-Z]{8}\d{8,12}$"),  # AusPost barcode (33 prefix + 8 letters + digits)
        # AusPost variant starting with 7 that contains letters: an all-digit code
        # starting with 7 is far more often a FedEx number.
        re.compile(r"^7(?=[A-Z0-9]*[A-Z])[A-Z0-9]{11,15}$"),
    ]
    url_patterns: ClassVar[list[re.Pattern[str]]] = [
        re.compile(r"auspost\.com\.au/mypost/track", re.IGNORECASE),
    ]

    TRACK_URL: ClassVar[str] = "https://auspost.com.au/mypost/track/details"

    def __init__(self, *, http_client: HttpClient | None = None) -> None:
        self._http_client = http_client or HttpClient(timeout=30.0)

    async def fetch(self, tracking_id: str) -> TrackingResult:
        normalized = tracking_id.upper().strip()
        try:
            response = await self._http_client.get(
                self.TRACK_URL,
                params={"id": normalized},
            )
        except Exception as exc:  # noqa: BLE001 (instrumentation: any error → not found)
            logger.warning(
                "Australia Post fetch failed for %s: %s",
                normalized,
                exc,
                extra={"tracker": self.name, "tracking_id": normalized},
            )
            return TrackingResult(
                tracking_number=normalized,
                found=False,
                carrier_name="Australia Post",
                error=str(exc),
                error_kind=classify_exception(exc),
            )

        if response.status_code != 200:
            return TrackingResult(
                tracking_number=normalized,
                found=False,
                carrier_name="Australia Post",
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
                    carrier="Australia Post",
                )
            )

        if not events:
            return TrackingResult(
                tracking_number=tracking_id,
                found=False,
                carrier_name="Australia Post",
            )

        status_el = select_first(
            soup, ".tracking-status", ".delivery-status", ".shipment-status", ".package-status"
        )
        status_raw = status_el.get_text(strip=True) if status_el else events[0].description
        status = self._map_status(status_raw)

        return TrackingResult(
            tracking_number=tracking_id,
            found=True,
            carrier_name="Australia Post",
            carrier_code="australia_post",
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
        # Order matters: "out for delivery" must be checked before "delivered"
        # because in some locales / phrasings "delivered" can appear as a
        # substring of out-for-delivery descriptions.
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
