"""HTTP client for Garmin's official Personal API.

The API key is only ever traded for a short-lived token; every other call carries that token. Each
failure is turned into one of the errors from `garmin.py`, because they are not acted on alike.
"""

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from typing import Any

from dreeve_garmin_connector.garmin import (
    AuthenticationFailed,
    ConnectionFailed,
    NoActivityFile,
    RateLimited,
    UnexpectedResponse,
)
from dreeve_garmin_connector.logging_ import Secrets

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
SEARCH_PATH = "/activitylist-service/activities/search/activities"
DOWNLOAD_PATH = "/download-service/files/activity"
PAGE_SIZE = 100
TIMEOUT_SECONDS = 30


class GarminPersonalApi:
    def __init__(self, api_key: str, secrets: Secrets) -> None:
        self._api_key = api_key
        self._secrets = secrets
        self._token: str | None = None

    def search_activities(self, start_date: date, end_date: date) -> list[dict[str, Any]]:
        what = f"listing activities from {start_date} to {end_date}"
        activities: list[dict[str, Any]] = []

        while True:
            query = urllib.parse.urlencode(
                {
                    "start": len(activities),
                    "limit": PAGE_SIZE,
                    "startDate": start_date.isoformat(),
                    "endDate": end_date.isoformat(),
                }
            )
            page = _activities_from(
                body=self._get(
                    path=f"{SEARCH_PATH}?{query}",
                    what=what,
                ),
                what=what,
            )
            activities.extend(page)

            if len(page) < PAGE_SIZE:
                return activities

    def download_activity(self, activity_id: str) -> bytes:
        """The zip holding the file that was originally uploaded to Garmin."""
        what = f"downloading activity {activity_id}"

        try:
            archive = self._get(
                path=f"{DOWNLOAD_PATH}/{activity_id}",
                what=what,
            )
        except urllib.error.HTTPError as exception:
            raise NoActivityFile(f"Garmin has no file for this activity while {what}") from exception

        if not archive:
            raise NoActivityFile(f"Garmin sent an empty file while {what}")

        return archive

    def _get(self, path: str, what: str) -> bytes:
        """Lets a 404 on a download through as an `HTTPError`; everything else is already translated."""
        try:
            try:
                return self._authorized_get(
                    path=path,
                    what=what,
                )
            except urllib.error.HTTPError as exception:
                if exception.code != 401:
                    raise

            # The token expired or was revoked. One new token, one more try.
            self._token = None

            return self._authorized_get(
                path=path,
                what=what,
            )
        except urllib.error.HTTPError as exception:
            if exception.code == 401:
                raise AuthenticationFailed(f"Garmin rejected a new token while {what}") from exception
            if exception.code == 404 and path.startswith(f"{DOWNLOAD_PATH}/"):
                raise

            # A 403 ends up here too: one refused activity must not stop the daemon.
            raise _error_for(
                exception=exception,
                what=what,
            ) from exception

    def _authorized_get(self, path: str, what: str) -> bytes:
        if self._token is None:
            self._token = self._fetch_token()

        return _send(
            request=urllib.request.Request(f"{BASE_URL}{path}"),
            authorization=f"Bearer {self._token}",
            what=what,
        )

    def _fetch_token(self) -> str:
        what = "asking for a token"

        try:
            body = _send(
                request=urllib.request.Request(f"{BASE_URL}{TOKEN_PATH}", method="POST"),
                authorization=f"ApiKey {self._api_key}",
                what=what,
            )
        except urllib.error.HTTPError as exception:
            if exception.code in (400, 401, 403):
                raise AuthenticationFailed(f"Garmin rejected the API key (HTTP {exception.code})") from exception

            raise _error_for(
                exception=exception,
                what=what,
            ) from exception

        token = body.decode("ascii", errors="replace").strip()
        # Anything with whitespace or non-ASCII in it is an error page, not a token.
        if not token or not token.isascii() or len(token.split()) != 1:
            raise UnexpectedResponse("Garmin answered with something that is not a token")

        self._secrets.add(token)

        return token


def _send(request: urllib.request.Request, authorization: str, what: str) -> bytes:
    # Unredirected, so a redirect to another host never gets the key or the token.
    request.add_unredirected_header("Authorization", authorization)
    # Garmin answers a request for JSON on the token endpoint with a 406.
    request.add_header("Accept", "*/*")

    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body: bytes = response.read()
    except urllib.error.HTTPError as exception:
        exception.close()
        raise
    except (OSError, http.client.HTTPException) as exception:
        raise ConnectionFailed(f"Could not reach Garmin while {what}: {exception}") from exception

    return body


def _error_for(exception: urllib.error.HTTPError, what: str) -> Exception:
    message = f"Garmin answered with HTTP {exception.code} while {what}"

    if exception.code == 429:
        return RateLimited(message)
    if exception.code >= 500:
        return ConnectionFailed(message)

    return UnexpectedResponse(message)


def _activities_from(body: bytes, what: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(body)
    except ValueError as exception:
        raise UnexpectedResponse(f"Garmin did not answer with JSON while {what}") from exception

    if not isinstance(payload, list):
        raise UnexpectedResponse(f"Garmin did not answer with a list of activities while {what}")

    return payload
