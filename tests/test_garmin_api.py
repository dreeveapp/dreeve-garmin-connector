"""The Personal API client against a real HTTP server on localhost, standing in for Garmin."""

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from dreeve_garmin_connector import garmin_api
from dreeve_garmin_connector.garmin import (
    AuthenticationFailed,
    ConnectionFailed,
    GarminError,
    NoActivityFile,
    RateLimited,
    UnexpectedResponse,
)
from dreeve_garmin_connector.garmin_api import GarminPersonalApi
from dreeve_garmin_connector.logging_ import Secrets

API_KEY = "my-api-key"
START = date(2026, 7, 25)
END = date(2026, 7, 26)


@dataclass(frozen=True)
class Response:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    # Say more is coming than will be sent, to break the connection halfway.
    missing_bytes: int = 0
    delay: float = 0
    hang_up: bool = False


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict[str, str]
    authorization: str | None
    accept: str | None


class FakeGarmin(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.responses: list[Response] = []
        self.requests: list[Request] = []
        self.released = threading.Event()

    def answer(self, *responses: Response) -> None:
        self.responses.extend(responses)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    server: FakeGarmin

    def do_GET(self) -> None:
        self._respond()

    def do_POST(self) -> None:
        self._respond()

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _respond(self) -> None:
        url = urlsplit(self.path)
        self.server.requests.append(
            Request(
                method=self.command,
                path=url.path,
                query={name: values[0] for name, values in parse_qs(url.query).items()},
                authorization=self.headers.get("Authorization"),
                accept=self.headers.get("Accept"),
            )
        )
        response = self.server.responses.pop(0)
        if response.delay:
            self.server.released.wait(response.delay)
        if response.hang_up:
            return

        self.send_response(response.status)
        for name, value in response.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(response.body) + response.missing_bytes))
        self.end_headers()
        self.wfile.write(response.body)


@pytest.fixture
def garmin(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGarmin]:
    server = FakeGarmin()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    monkeypatch.setattr(garmin_api, "BASE_URL", server.url)

    yield server

    server.released.set()
    server.shutdown()
    server.server_close()
    thread.join()


def _token(value: str = "first-token") -> Response:
    return Response(body=value.encode())


def _page(first_id: int, count: int) -> Response:
    return Response(body=json.dumps([{"activityId": first_id + offset} for offset in range(count)]).encode())


def _client(secrets: Secrets | None = None) -> GarminPersonalApi:
    return GarminPersonalApi(
        api_key=API_KEY,
        secrets=secrets or Secrets(),
    )


def test_it_trades_the_key_for_a_token_on_the_first_request_and_reuses_it(garmin: FakeGarmin) -> None:
    garmin.answer(
        _token(),
        _page(
            first_id=1,
            count=1,
        ),
        Response(body=b"PK archive"),
    )
    client = _client()

    assert garmin.requests == []

    assert client.search_activities(
        start_date=START,
        end_date=END,
    ) == [{"activityId": 1}]
    assert client.download_activity("12345678901") == b"PK archive"

    token, search, download = garmin.requests
    assert (token.method, token.path) == ("POST", "/personalapitoken-service/personal-api/personal-api-key/token")
    assert (token.authorization, token.accept) == (f"ApiKey {API_KEY}", "*/*")
    assert (search.method, search.path) == ("GET", "/activitylist-service/activities/search/activities")
    assert search.query == {"start": "0", "limit": "100", "startDate": "2026-07-25", "endDate": "2026-07-26"}
    assert search.authorization == "Bearer first-token"
    assert (download.method, download.path) == ("GET", "/download-service/files/activity/12345678901")
    assert download.authorization == "Bearer first-token"


def test_it_reads_every_page(garmin: FakeGarmin) -> None:
    garmin.answer(
        _token(),
        _page(
            first_id=0,
            count=100,
        ),
        _page(
            first_id=100,
            count=100,
        ),
        _page(
            first_id=0,
            count=0,
        ),
    )

    activities = _client().search_activities(
        start_date=START,
        end_date=END,
    )

    assert [activity["activityId"] for activity in activities] == list(range(200))
    assert [request.query["start"] for request in garmin.requests[1:]] == ["0", "100", "200"]


def test_it_gets_a_new_token_once_after_a_401(garmin: FakeGarmin) -> None:
    secrets = Secrets()
    garmin.answer(_token(), Response(status=401), _token("second-token"), Response(body=b"PK archive"))

    assert _client(secrets).download_activity("1") == b"PK archive"

    assert [request.authorization for request in garmin.requests] == [
        f"ApiKey {API_KEY}",
        "Bearer first-token",
        f"ApiKey {API_KEY}",
        "Bearer second-token",
    ]
    assert secrets.redact("first-token second-token") == "*** ***"


def test_a_second_401_means_the_credentials_are_rejected(garmin: FakeGarmin) -> None:
    garmin.answer(_token(), Response(status=401), _token("second-token"), Response(status=401))

    with pytest.raises(AuthenticationFailed):
        _client().search_activities(
            start_date=START,
            end_date=END,
        )

    assert len(garmin.requests) == 4


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, AuthenticationFailed),
        (401, AuthenticationFailed),
        (403, AuthenticationFailed),
        (404, UnexpectedResponse),
        (406, UnexpectedResponse),
        (429, RateLimited),
        (500, ConnectionFailed),
        (503, ConnectionFailed),
    ],
)
def test_it_translates_a_failing_token_call(garmin: FakeGarmin, status: int, expected: type[GarminError]) -> None:
    garmin.answer(Response(status=status))

    with pytest.raises(expected):
        _client().download_activity("1")

    assert len(garmin.requests) == 1


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (403, UnexpectedResponse),
        (404, UnexpectedResponse),
        (429, RateLimited),
        (502, ConnectionFailed),
    ],
)
def test_it_translates_a_failing_listing(garmin: FakeGarmin, status: int, expected: type[GarminError]) -> None:
    garmin.answer(_token(), Response(status=status))

    with pytest.raises(expected):
        _client().search_activities(
            start_date=START,
            end_date=END,
        )


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (Response(status=403), UnexpectedResponse),
        (Response(status=404), NoActivityFile),
        (Response(body=b""), NoActivityFile),
        (Response(status=429), RateLimited),
        (Response(status=500), ConnectionFailed),
    ],
)
def test_it_translates_a_failing_download(garmin: FakeGarmin, response: Response, expected: type[GarminError]) -> None:
    garmin.answer(_token(), response)

    with pytest.raises(expected):
        _client().download_activity("1")


@pytest.mark.parametrize("body", [b"", b"<html>maintenance</html>", b'{"message": "nope"}'])
def test_it_refuses_a_listing_that_is_not_a_list(garmin: FakeGarmin, body: bytes) -> None:
    garmin.answer(_token(), Response(body=body))

    with pytest.raises(UnexpectedResponse):
        _client().search_activities(
            start_date=START,
            end_date=END,
        )


@pytest.mark.parametrize("body", [b"", b"<html>\nmaintenance\n</html>", "tøken".encode()])
def test_it_refuses_a_token_that_is_not_one(garmin: FakeGarmin, body: bytes) -> None:
    garmin.answer(Response(body=body))

    with pytest.raises(UnexpectedResponse):
        _client().download_activity("1")


@pytest.mark.parametrize(
    "response",
    [
        Response(hang_up=True),
        Response(
            body=b"PK",
            missing_bytes=10,
        ),
        Response(delay=5),
    ],
    ids=["hang up", "cut off", "timeout"],
)
def test_a_broken_connection_or_a_timeout_is_worth_retrying(
    garmin: FakeGarmin, monkeypatch: pytest.MonkeyPatch, response: Response
) -> None:
    monkeypatch.setattr(garmin_api, "TIMEOUT_SECONDS", 0.2)
    garmin.answer(_token(), response)

    with pytest.raises(ConnectionFailed):
        _client().download_activity("1")


def test_a_redirect_is_followed_without_the_token(garmin: FakeGarmin) -> None:
    garmin.answer(
        _token(),
        Response(
            status=302,
            headers={"Location": f"{garmin.url}/elsewhere"},
        ),
        Response(body=b"PK archive"),
    )

    assert _client().download_activity("1") == b"PK archive"

    assert garmin.requests[-1].path == "/elsewhere"
    assert garmin.requests[-1].authorization is None
