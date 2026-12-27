"""What the rest of the connector knows about Garmin.

The sync cycle depends on the narrow protocol below and nothing else, so it can be tested in full
without an account. `garmin_api.py` does the HTTP; this file turns its answers into activities.

The errors are not interchangeable: one of them means back off for hours, another means stop and ask
a human, a third means try again in an hour.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol, runtime_checkable

from dreeve_garmin_connector.window import Window

GARMIN_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


class GarminError(Exception):
    """Base for everything this boundary raises."""


class RateLimited(GarminError):
    """Back off. Not for this one activity — for the whole cycle."""


class AuthenticationFailed(GarminError):
    """Stop. Retrying against an endpoint that just rejected us is what gets an account blocked."""


class ConnectionFailed(GarminError):
    """Transient. The same request is worth making again next cycle."""


class NoActivityFile(GarminError):
    """There is nothing to download, and there never will be. Not a failure."""


class UnexpectedResponse(GarminError):
    """Garmin answered with something we do not recognise — worth failing loudly over, not guessing at."""


@dataclass(frozen=True)
class Activity:
    activity_id: str
    start_time_gmt: datetime
    activity_type: str
    name: str


class GarminApi(Protocol):
    """The sliver of `GarminPersonalApi` this client depends on."""

    def search_activities(self, start_date: date, end_date: date) -> list[dict[str, Any]]: ...

    def download_activity(self, activity_id: str) -> bytes: ...


@runtime_checkable
class GarminClient(Protocol):
    def list_activities(self, window: Window, activity_types: tuple[str, ...] = ()) -> tuple[Activity, ...]: ...

    def download_original(self, activity_id: str) -> bytes: ...


class GarminConnectClient:
    """The only implementation of `GarminClient`."""

    def __init__(self, api: GarminApi) -> None:
        self._api = api

    def list_activities(self, window: Window, activity_types: tuple[str, ...] = ()) -> tuple[Activity, ...]:
        payloads = self._api.search_activities(
            start_date=window.start,
            end_date=window.end,
        )

        activities = tuple(_activity_from(payload) for payload in payloads)
        if not activity_types:
            return activities

        return tuple(activity for activity in activities if activity.activity_type in activity_types)

    def download_original(self, activity_id: str) -> bytes:
        return self._api.download_activity(activity_id)


def _activity_from(payload: Any) -> Activity:
    try:
        return Activity(
            activity_id=str(payload["activityId"]),
            start_time_gmt=_timestamp(payload["startTimeGMT"]),
            activity_type=str(payload["activityType"]["typeKey"]),
            name=str(payload.get("activityName") or ""),
        )
    except (KeyError, TypeError, ValueError, IndexError) as exception:
        raise UnexpectedResponse(
            f"Garmin returned an activity this connector cannot read ({exception}). "
            f"This usually means the API changed; check for a newer connector."
        ) from exception


def _timestamp(raw: Any) -> datetime:
    """Garmin sends GMT timestamps without saying so: '2026-07-25 06:13:42'."""
    if not isinstance(raw, str):
        raise TypeError(f"expected a timestamp, got {type(raw).__name__}")

    try:
        naive = datetime.strptime(raw, GARMIN_TIMESTAMP_FORMAT)  # noqa: DTZ007 - the format carries no zone
    except ValueError:
        naive = datetime.fromisoformat(raw)

    return naive.replace(tzinfo=UTC) if naive.tzinfo is None else naive.astimezone(UTC)
