"""17track.net universal tracking fallback.

This is a low-priority (1) tracker that matches ANY tracking_id:
the registry will only fall back to it if no specific tracker matches.
"""

from __future__ import annotations

import json
import logging
import re
from collections import OrderedDict
from typing import Any, ClassVar

from parcel_tracker.core.http_client import HttpClient
from parcel_tracker.core.tracker_base import (
    AbstractTracker,
    FetchError,
    TrackingResult,
    classify_exception,
    classify_status,
)
from parcel_tracker.db.models import ShipmentStatus, TrackingEvent

logger = logging.getLogger(__name__)


def _fmt_location(address: Any) -> str | None:
    """Build a 'City, Country' string from a 17track address object; None if empty."""
    if not isinstance(address, dict):
        return None
    city = str(address.get("city") or "").strip()
    country = str(address.get("country") or address.get("country_iso") or "").strip()
    parts = [p for p in (city, country) if p]
    return ", ".join(parts) or None


def _event_location(evt: Any) -> str | None:
    """Resolve an event's place: prefer the structured ``address`` object, fall back to
    the freeform ``location`` string. 17track frequently leaves ``address`` all-null and
    only fills ``location`` (observed live for UPS, e.g. 'VALMADRERA, IT') — without this
    fallback those parcels lose their position entirely and never render a map."""
    if not isinstance(evt, dict):
        return None
    loc = evt.get("location")
    loc_str = loc.strip() if isinstance(loc, str) else ""
    return _fmt_location(evt.get("address")) or loc_str or None


_STATUS_MAP: dict[str, ShipmentStatus] = {
    "NotFound": ShipmentStatus.NOT_FOUND,
    "InfoReceived": ShipmentStatus.INFO_RECEIVED,
    "PickedUp": ShipmentStatus.PICKUP,
    "InTransit": ShipmentStatus.IN_TRANSIT,
    "OutForDelivery": ShipmentStatus.OUT_FOR_DELIVERY,
    "Delivered": ShipmentStatus.DELIVERED,
    "Undelivered": ShipmentStatus.UNDELIVERED,
    "Alert": ShipmentStatus.ALERT,
    "Exception": ShipmentStatus.EXCEPTION,
    "DeliveryFailure": ShipmentStatus.UNDELIVERED,
    "AvailableForPickup": ShipmentStatus.IN_TRANSIT,
    "Returned": ShipmentStatus.RETURNED,
    "Returning": ShipmentStatus.RETURNED,
    "Expired": ShipmentStatus.EXPIRED,
}


class Track17Tracker(AbstractTracker):
    """
    Universal fallback via 17track.net API v2.2.

    Detects ANY tracking ID (priority 1 = lowest, only used when no specific
    tracker matched). Quarantine via core/health.py shields the bot from the
    infinite-loop bug seen in the legacy `tracker.py`.
    """

    name: ClassVar[str] = "track17"
    priority: ClassVar[int] = 1
    country_codes: ClassVar[list[str]] = []
    tracking_id_patterns: ClassVar[list[re.Pattern[str]]] = [re.compile(r".+")]
    url_patterns: ClassVar[list[re.Pattern[str]]] = []

    REGISTER_URL: ClassVar[str] = "https://api.17track.net/track/v2.2/register"
    STATUS_URL: ClassVar[str] = "https://api.17track.net/track/v2.2/gettrackinfo"
    _REGISTERED_CACHE_MAX: ClassVar[int] = 5000
    _UNREGISTERED_CODE: ClassVar[int] = -18019902

    def __init__(self, api_key: str, *, http_client: HttpClient | None = None) -> None:
        self._api_key = api_key
        self._http_client = http_client or HttpClient(timeout=30.0)
        self._registered: OrderedDict[str, None] = OrderedDict()

    def _remember_registered(self, tracking_id: str) -> None:
        self._registered[tracking_id] = None
        self._registered.move_to_end(tracking_id)
        while len(self._registered) > self._REGISTERED_CACHE_MAX:
            self._registered.popitem(last=False)

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "17token": self._api_key,
            "Accept": "application/json",
        }

    async def fetch(self, tracking_id: str) -> TrackingResult:
        normalized = tracking_id.upper().strip()
        try:
            if normalized not in self._registered:
                reg_error = await self._register(normalized)
                if reg_error is not None:
                    return reg_error
                self._remember_registered(normalized)
                return await self._gettrackinfo(normalized)
            result = await self._gettrackinfo(normalized)
            if result.error == f"17track code {self._UNREGISTERED_CODE}":
                self._registered.pop(normalized, None)
                reg_error = await self._register(normalized)
                if reg_error is not None:
                    return reg_error
                self._remember_registered(normalized)
                return await self._gettrackinfo(normalized)
            return result
        except Exception as exc:  # noqa: BLE001 (instrumentation: any error → return not-found result)
            logger.exception(
                "track17 fetch failed for %s",
                normalized,
                extra={"tracker": self.name, "tracking_id": normalized},
            )
            return TrackingResult(
                tracking_number=normalized,
                found=False,
                error=str(exc),
                error_kind=classify_exception(exc),
            )

    def _http_error(self, tracking_id: str, status_code: int) -> TrackingResult:
        return TrackingResult(
            tracking_number=tracking_id,
            found=False,
            error=f"HTTP {status_code}",
            error_kind=classify_status(status_code),
        )

    async def _register(self, tracking_id: str) -> TrackingResult | None:
        """Register the tracking ID with 17track (idempotent server-side)."""
        payload = [{"number": tracking_id}]
        response = await self._http_client.post(
            self.REGISTER_URL, json=payload, headers=self._headers
        )
        if response.status_code != 200:  # noqa: PLR2004
            return self._http_error(tracking_id, response.status_code)
        return None

    def _extract_events(self, providers: list[Any]) -> tuple[list[TrackingEvent], str | None]:
        events: list[TrackingEvent] = []
        carrier_name: str | None = None
        for provider in providers:
            if not isinstance(provider, dict):
                continue
            prov_info = provider.get("provider")
            pname = prov_info.get("name") if isinstance(prov_info, dict) else None
            provider_name = pname if isinstance(pname, str) and pname else None
            if carrier_name is None and provider_name is not None:
                carrier_name = provider_name
            raw_events = provider.get("events")
            if not isinstance(raw_events, list):
                continue
            for evt in raw_events:
                if not isinstance(evt, dict):
                    continue
                time_iso = evt.get("time_iso")
                desc = evt.get("description")
                events.append(
                    TrackingEvent(
                        time=time_iso if isinstance(time_iso, str) else "",
                        description=desc if isinstance(desc, str) else "",
                        location=_event_location(evt),
                        carrier=provider_name,
                    )
                )
        return events, carrier_name

    @staticmethod
    def _rejected_error_code(inner: Any) -> int | None:
        rejected = inner.get("rejected") if isinstance(inner, dict) else None
        if not isinstance(rejected, list) or not rejected or not isinstance(rejected[0], dict):
            return None
        err = rejected[0].get("error")
        code = err.get("code") if isinstance(err, dict) else None
        return code if isinstance(code, int) and code != 0 else None

    async def _gettrackinfo(self, tracking_id: str) -> TrackingResult:
        payload = [{"number": tracking_id}]
        response = await self._http_client.post(
            self.STATUS_URL, json=payload, headers=self._headers
        )
        if response.status_code != 200:  # noqa: PLR2004
            return self._http_error(tracking_id, response.status_code)
        try:
            data: Any = response.json()
        except json.JSONDecodeError:
            # Observed live: 17track occasionally answers with a non-JSON body
            # (rate-limit / upstream hiccup). Keep the diagnostics the traceback
            # would hide: HTTP status + body snippet.
            logger.warning(
                "track17 non-JSON response for %s (HTTP %s): %r",
                tracking_id,
                response.status_code,
                response.text[:200],
                extra={"tracker": self.name, "tracking_id": tracking_id},
            )
            return TrackingResult(
                tracking_number=tracking_id,
                found=False,
                error=f"non-JSON response (HTTP {response.status_code})",
                error_kind=FetchError.TRANSIENT,
            )
        if not isinstance(data, dict):
            return TrackingResult(
                tracking_number=tracking_id,
                found=False,
                error="malformed JSON response",
                error_kind=FetchError.TRANSIENT,
            )
        inner = data.get("data")
        accepted = inner.get("accepted") if isinstance(inner, dict) else None
        if not isinstance(accepted, list) or not accepted or not isinstance(accepted[0], dict):
            code = data.get("code")
            if isinstance(code, int) and code != 0:
                return TrackingResult(
                    tracking_number=tracking_id,
                    found=False,
                    error=f"17track code {code}",
                    error_kind=FetchError.TRANSIENT,
                )
            rej_code = self._rejected_error_code(inner)
            if rej_code is not None:
                kind = (
                    FetchError.TRANSIENT
                    if rej_code == self._UNREGISTERED_CODE
                    else FetchError.NOT_FOUND
                )
                return TrackingResult(
                    tracking_number=tracking_id,
                    found=False,
                    error=f"17track code {rej_code}",
                    error_kind=kind,
                )
            return TrackingResult(tracking_number=tracking_id, found=False)

        track_info = accepted[0].get("track_info")
        if not isinstance(track_info, dict):
            return TrackingResult(tracking_number=tracking_id, found=False)
        latest = track_info.get("latest_status")
        latest_dict = latest if isinstance(latest, dict) else {}
        latest_event = track_info.get("latest_event")
        latest_event_dict = latest_event if isinstance(latest_event, dict) else {}
        tracking_obj = track_info.get("tracking")
        raw_providers = tracking_obj.get("providers") if isinstance(tracking_obj, dict) else None
        providers = raw_providers if isinstance(raw_providers, list) else []

        events, carrier_name = self._extract_events(providers)
        raw_status = latest_dict.get("status")
        status = (
            _STATUS_MAP.get(raw_status, ShipmentStatus.NOT_FOUND)
            if isinstance(raw_status, str)
            else ShipmentStatus.NOT_FOUND
        )
        last_desc = latest_event_dict.get("description")
        last_time = latest_event_dict.get("time_iso")
        if status is ShipmentStatus.NOT_FOUND and not events and not last_desc:
            return TrackingResult(tracking_number=tracking_id, found=False)
        return TrackingResult(
            tracking_number=tracking_id,
            found=True,
            carrier_name=carrier_name,
            status=status,
            last_event=last_desc if isinstance(last_desc, str) else None,
            last_event_time=last_time if isinstance(last_time, str) else None,
            last_location=_event_location(latest_event_dict),
            events=events,
        )
