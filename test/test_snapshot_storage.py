import json

import pytest

from weather_crawler.backgroud_task import (
    DIGEST_METADATA_KEY,
    observation_time_utc,
    records_digest,
    store_weather_snapshot,
)


class PreconditionFailed(Exception):
    code = 412


class FakeBlob:
    def __init__(self, bucket, name):
        self._bucket = bucket
        self.name = name
        self.metadata = None

    def upload_from_string(self, data, if_generation_match=None):
        if if_generation_match == 0 and self.name in self._bucket.objects:
            raise PreconditionFailed()
        self._bucket.objects[self.name] = (data, dict(self.metadata or {}))
        self._bucket.writes.append(self.name)


class FakeBucket:
    def __init__(self):
        self.objects = {}
        self.writes = []

    def blob(self, name):
        return FakeBlob(self, name)

    def get_blob(self, name):
        if name not in self.objects:
            return None
        blob = FakeBlob(self, name)
        blob.metadata = self.objects[name][1]
        return blob


def payload(obs="2026-11-19T13:20:00+08:00", temperature="21.5", ingested="2026-11-19_05_33"):
    return json.dumps(
        {
            "success": "true",
            "records": {
                "Station": [
                    {
                        "StationId": "467571",
                        "ObsTime": {"DateTime": obs},
                        "WeatherElement": {"AirTemperature": temperature},
                    },
                    {
                        "StationId": "466900",
                        "ObsTime": {"DateTime": obs},
                        "WeatherElement": {"AirTemperature": "19.0"},
                    },
                ]
            },
            "ingested_at": ingested,
        }
    )


FALLBACK = "weather_data/2026-11-19/05_33.json"
BASE = "weather_data/2026-11-19/05_20.json"


def test_new_observation_is_stored_under_observation_time():
    bucket = FakeBucket()

    name = store_weather_snapshot(bucket, payload(), FALLBACK)

    assert name == BASE
    assert bucket.writes == [BASE]
    data, metadata = bucket.objects[BASE]
    assert json.loads(data)["ingested_at"] == "2026-11-19_05_33"
    assert metadata[DIGEST_METADATA_KEY] == records_digest(json.loads(payload()))


def test_identical_repeat_is_skipped_even_with_a_later_ingest_time():
    bucket = FakeBucket()
    store_weather_snapshot(bucket, payload(), FALLBACK)

    name = store_weather_snapshot(
        bucket, payload(ingested="2026-11-19_05_38"), "weather_data/2026-11-19/05_38.json"
    )

    assert name == ""
    assert bucket.writes == [BASE]


def test_differing_repeat_is_stored_as_a_revision():
    bucket = FakeBucket()
    store_weather_snapshot(bucket, payload(), FALLBACK)
    revised = payload(temperature="21.7", ingested="2026-11-19_05_38")

    name = store_weather_snapshot(bucket, revised, FALLBACK)

    digest = records_digest(json.loads(revised))
    assert name == f"weather_data/2026-11-19/05_20.rev-{digest[:8]}.json"
    assert bucket.writes == [BASE, name]
    assert bucket.objects[name][0] == revised


def test_same_revision_is_stored_only_once():
    bucket = FakeBucket()
    store_weather_snapshot(bucket, payload(), FALLBACK)
    revised = payload(temperature="21.7")
    first = store_weather_snapshot(bucket, revised, FALLBACK)

    second = store_weather_snapshot(bucket, revised, FALLBACK)

    assert second == ""
    assert bucket.writes == [BASE, first]


def test_observation_before_utc_midnight_goes_to_previous_utc_day():
    bucket = FakeBucket()

    name = store_weather_snapshot(
        bucket,
        payload(obs="2026-11-20T07:50:00+08:00", ingested="2026-11-20_00_03"),
        "weather_data/2026-11-20/00_03.json",
    )

    assert name == "weather_data/2026-11-19/23_50.json"


def test_newest_observation_time_names_the_object():
    mixed = json.loads(payload())
    mixed["records"]["Station"][1]["ObsTime"]["DateTime"] = "2026-11-19T13:10:00+08:00"

    assert f"{observation_time_utc(mixed):%Y-%m-%d %H:%M}" == "2026-11-19 05:20"


@pytest.mark.parametrize(
    "body",
    [
        "not json at all",
        json.dumps({"success": "false", "ingested_at": "2026-11-19_05_33"}),
        json.dumps({"records": {"Station": []}, "ingested_at": "2026-11-19_05_33"}),
        json.dumps({"records": {"Station": [{"ObsTime": {"DateTime": "garbage"}}]}}),
        json.dumps({"records": {"Station": [{"ObsTime": {"DateTime": "2026-11-19T13:20:00"}}]}}),
    ],
)
def test_unparseable_response_falls_back_to_fetch_time_name(body):
    bucket = FakeBucket()

    name = store_weather_snapshot(bucket, body, FALLBACK)

    assert name == FALLBACK
    assert bucket.objects[FALLBACK][0] == body


def test_lost_race_on_first_copy_compares_instead_of_overwriting():
    class RacyBucket(FakeBucket):
        """get_blob misses once, as if another fetch wrote in between."""

        def __init__(self):
            super().__init__()
            self.misses = 1

        def get_blob(self, name):
            if self.misses:
                self.misses -= 1
                return None
            return super().get_blob(name)

    bucket = RacyBucket()
    first = payload()
    bucket.objects[BASE] = (first, {DIGEST_METADATA_KEY: records_digest(json.loads(first))})

    name = store_weather_snapshot(bucket, payload(ingested="2026-11-19_05_38"), FALLBACK)

    assert name == ""
    assert bucket.writes == []


def test_other_upload_errors_propagate():
    class Denied(Exception):
        code = 403

    class DenyingBlob(FakeBlob):
        def upload_from_string(self, data, if_generation_match=None):
            raise Denied()

    class DenyingBucket(FakeBucket):
        def blob(self, name):
            return DenyingBlob(self, name)

    with pytest.raises(Denied):
        store_weather_snapshot(DenyingBucket(), payload(), FALLBACK)
