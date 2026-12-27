import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from dreeve_garmin_connector.garmin import (
    Activity,
    ConnectionFailed,
    GarminClient,
    GarminConnectClient,
    RateLimited,
    UnexpectedResponse,
)
from dreeve_garmin_connector.window import Window
from tests.stubs import FakeClock, FakeGarminClient, StubGarminApi

FIXTURES = Path(__file__).parent / "fixtures"
LISTING = json.loads((FIXTURES / "garmin-activities.json").read_text(encoding="utf-8"))
WINDOW = Window(date(2026, 7, 25), date(2026, 7, 26))


def test_it_turns_a_garmin_listing_into_activities() -> None:
    client = GarminConnectClient(StubGarminApi(activities=LISTING))

    activities = client.list_activities(WINDOW)

    assert activities == (
        Activity(
            activity_id="12345678901",
            start_time_gmt=datetime(2026, 7, 25, 6, 13, 42, tzinfo=UTC),
            activity_type="cycling",
            name="Morning Ride",
        ),
        Activity(
            activity_id="12345678902",
            start_time_gmt=datetime(2026, 7, 25, 18, 2, tzinfo=UTC),
            activity_type="running",
            name="Evening Run",
        ),
        Activity(
            activity_id="12345678903",
            start_time_gmt=datetime(2026, 7, 26, 5, 30, tzinfo=UTC),
            activity_type="lap_swimming",
            name="",
        ),
    )


def test_it_asks_for_the_whole_window() -> None:
    api = StubGarminApi(activities=LISTING)

    GarminConnectClient(api).list_activities(WINDOW)

    assert api.listings == [(date(2026, 7, 25), date(2026, 7, 26))]


@pytest.mark.parametrize(
    ("activity_types", "expected_ids"),
    [
        (("cycling",), ["12345678901"]),
        (("cycling", "running"), ["12345678901", "12345678902"]),
    ],
)
def test_it_filters_on_activity_types_itself(activity_types: tuple[str, ...], expected_ids: list[str]) -> None:
    client = GarminConnectClient(StubGarminApi(activities=LISTING))

    activities = client.list_activities(
        window=WINDOW,
        activity_types=activity_types,
    )

    assert [activity.activity_id for activity in activities] == expected_ids


def test_an_activity_type_garmin_does_not_know_yields_nothing() -> None:
    client = GarminConnectClient(StubGarminApi(activities=LISTING))

    assert client.list_activities(WINDOW, activity_types=("bobsleigh",)) == ()


def test_it_refuses_to_guess_at_an_activity_it_cannot_read() -> None:
    unreadable = json.loads((FIXTURES / "garmin-activities-unreadable.json").read_text(encoding="utf-8"))
    client = GarminConnectClient(StubGarminApi(activities=unreadable))

    with pytest.raises(UnexpectedResponse) as raised:
        client.list_activities(WINDOW)

    assert "the API changed" in str(raised.value)


@pytest.mark.parametrize("timestamp", [1753424022, "yesterday", None])
def test_it_refuses_to_guess_at_a_timestamp(timestamp: object) -> None:
    client = GarminConnectClient(StubGarminApi(activities=[{**LISTING[0], "startTimeGMT": timestamp}]))

    with pytest.raises(UnexpectedResponse):
        client.list_activities(WINDOW)


def test_it_reads_an_iso_timestamp_too() -> None:
    # Belt and braces: Garmin's date format is not a documented promise.
    listing = [{**LISTING[0], "startTimeGMT": "2026-07-25T06:13:42+00:00"}]
    client = GarminConnectClient(StubGarminApi(activities=listing))

    assert client.list_activities(WINDOW)[0].start_time_gmt == datetime(2026, 7, 25, 6, 13, 42, tzinfo=UTC)


def test_it_downloads_the_original_archive() -> None:
    api = StubGarminApi(archive=b"PK archive")

    contents = GarminConnectClient(api).download_original("12345678901")

    assert contents == b"PK archive"
    assert api.downloads == ["12345678901"]


def test_the_fake_can_stand_in_for_the_real_client() -> None:
    client: GarminClient = FakeGarminClient()

    assert isinstance(client, GarminClient)


def test_the_fake_only_returns_activities_inside_the_window() -> None:
    ride = Activity("1", datetime(2026, 7, 25, 6, 0, tzinfo=UTC), "cycling", "Ride")
    run = Activity("2", datetime(2026, 8, 1, 6, 0, tzinfo=UTC), "running", "Run")
    client = FakeGarminClient(activities=(ride, run))

    assert client.list_activities(WINDOW) == (ride,)
    assert client.listed == [(WINDOW, ())]


def test_the_fake_can_be_told_to_fail_a_fixed_number_of_times() -> None:
    client = FakeGarminClient(archives={"1": b"PK"})
    client.fail_download_with("1", ConnectionFailed("no route to host"), times=1)

    with pytest.raises(ConnectionFailed):
        client.download_original("1")

    assert client.download_original("1") == b"PK"


def test_the_fake_can_be_told_to_fail_forever() -> None:
    client = FakeGarminClient()
    client.fail_listing_with(RateLimited("429"))

    for _ in range(3):
        with pytest.raises(RateLimited):
            client.list_activities(WINDOW)


def test_the_fake_clock_only_moves_when_it_is_told_to() -> None:
    clock = FakeClock(datetime(2026, 7, 25, 10, 0, tzinfo=UTC))

    clock.sleep(90)

    assert clock.slept == [90]
    assert clock.now() == datetime(2026, 7, 25, 10, 1, 30, tzinfo=UTC)
