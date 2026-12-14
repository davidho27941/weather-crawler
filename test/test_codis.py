import json

from datetime import datetime

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

import weather_crawler.api as api
import weather_crawler.codis as codis

app = FastAPI()
app.include_router(api.router)


def report(days):
    return json.dumps({"code": 200, "data": [{"StationID": "x", "dts": [{}] * days}]})


EMPTY = json.dumps({"code": 200, "data": []})


@pytest.fixture
def codis_site(monkeypatch):
    """Replace the CODiS request, the GCS upload and the waits.

    ``answers`` maps a station ID to what CODiS returns for it: a
    ``(status, body)`` tuple or an exception to raise. Stations not listed
    get a 30-day report.
    """

    site = {"answers": {}, "requests": [], "stored": [], "sleeps": []}

    async def fake_post_report(session, form):
        site["requests"].append(form)
        answer = site["answers"].get(form["stn_ID"], (200, report(30)))

        if isinstance(answer, Exception):
            raise answer

        return answer

    def fake_upload(data, bucket_name, blob_name):
        site["stored"].append((bucket_name, blob_name, json.loads(data)))

    async def fake_sleep(seconds):
        site["sleeps"].append(seconds)

    monkeypatch.setattr(codis, "post_report", fake_post_report)
    monkeypatch.setattr(codis.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(api, "upload_gcs", fake_upload)

    return site


def get(path):
    return TestClient(app, raise_server_exceptions=False).get(path)


def test_station_list_has_only_known_types_and_no_duplicates():
    by_type = {t: codis.load_stations(t) for t in codis.STN_TYPES}
    everything = [s for stations in by_type.values() for s in stations]

    with open(codis._STATIONS_FILE, encoding="utf-8") as f:
        rows_in_file = len(f.read().splitlines()) - 1

    assert len(everything) == rows_in_file  # no row with an unknown type
    assert len(set(everything)) == len(everything)
    assert by_type["cwb"] and by_type["agr"]


def test_form_covers_the_whole_month():
    form = codis.build_form("466920", "cwb", "2024-02")

    assert form["type"] == "report_month"
    assert form["stn_ID"] == "466920"
    assert form["stn_type"] == "cwb"
    assert form["start"] == "2024-02-01T00:00:00"
    assert form["end"] == "2024-02-29T00:00:00"  # leap year


@pytest.mark.parametrize(
    "now, expected",
    [
        (datetime(2026, 12, 1, 3, 0, tzinfo=codis.TAIPEI), "2026-11"),
        (datetime(2026, 12, 2, 3, 0, tzinfo=codis.TAIPEI), "2026-12"),
        (datetime(2027, 1, 1, 0, 30, tzinfo=codis.TAIPEI), "2026-12"),
    ],
)
def test_default_month_is_the_month_of_yesterday_in_taipei(now, expected):
    assert codis.default_month(now) == expected


def test_reports_are_stored_per_station_with_ingestion_time(codis_site):
    response = get("/v1/codis_daily?stn_type=cwb&month=2026-11&limit=3")

    stations = codis.load_stations("cwb")[:3]
    body = response.json()

    assert response.status_code == 200
    assert body["requested"] == 3 and body["stored"] == 3
    assert [r["stn_ID"] for r in codis_site["requests"]] == stations
    assert [name for _, name, _ in codis_site["stored"]] == [
        f"codis_daily/2026-11/{s}.json" for s in stations
    ]

    bucket_name, _, data = codis_site["stored"][0]
    assert bucket_name == api.GCS_BUCKET
    assert data["station_id"] == stations[0]
    assert data["stn_type"] == "cwb"
    assert data["month"] == "2026-11"
    assert data["ingested_at"].endswith("Z")
    assert len(data["response"]["data"][0]["dts"]) == 30


def test_requests_are_spaced_out(codis_site):
    get("/v1/codis_daily?stn_type=cwb&month=2026-11&limit=4")

    assert codis_site["sleeps"] == [codis.REQUEST_INTERVAL_SECONDS] * 3


def test_offset_and_limit_select_a_slice(codis_site):
    get("/v1/codis_daily?stn_type=agr&month=2026-11&offset=80&limit=2")

    assert [r["stn_ID"] for r in codis_site["requests"]] == codis.load_stations("agr")[
        80:82
    ]


def test_empty_report_is_not_stored_and_is_not_an_error(codis_site):
    first, second = codis.load_stations("cwb")[:2]
    codis_site["answers"][first] = (200, EMPTY)

    response = get("/v1/codis_daily?stn_type=cwb&month=2026-11&limit=2")
    body = response.json()

    assert response.status_code == 200
    assert body["empty"] == [first]
    assert [name for _, name, _ in codis_site["stored"]] == [
        f"codis_daily/2026-11/{second}.json"
    ]


@pytest.mark.parametrize(
    "answer",
    [
        (503, "Service Unavailable"),
        (200, "<html>not json</html>"),
        (200, json.dumps({"code": 500, "message": "error"})),
        codis.aiohttp.ClientError("connection reset"),
    ],
)
def test_failed_station_gives_500_and_the_others_are_still_stored(codis_site, answer):
    first, second = codis.load_stations("cwb")[:2]
    codis_site["answers"][first] = answer

    response = get("/v1/codis_daily?stn_type=cwb&month=2026-11&limit=2")
    body = response.json()

    assert response.status_code == 500
    assert body["failed"] == [first]
    assert body["stored"] == 1
    # the failing station was tried MAX_ATTEMPTS times, the other once
    assert [r["stn_ID"] for r in codis_site["requests"]] == [
        first
    ] * codis.MAX_ATTEMPTS + [second]


def test_failed_upload_counts_as_failed(codis_site, monkeypatch):
    def failing_upload(data, bucket_name, blob_name):
        raise RuntimeError("gcs unavailable")

    monkeypatch.setattr(api, "upload_gcs", failing_upload)

    response = get("/v1/codis_daily?stn_type=cwb&month=2026-11&limit=2")

    assert response.status_code == 500
    assert response.json()["failed"] == codis.load_stations("cwb")[:2]


def test_stops_when_codis_keeps_failing(codis_site):
    stations = codis.load_stations("cwb")[:10]
    for station_id in stations:
        codis_site["answers"][station_id] = (503, "down")

    response = get("/v1/codis_daily?stn_type=cwb&month=2026-11&limit=10")
    body = response.json()

    assert response.status_code == 500
    assert body["failed"] == stations[: codis.MAX_CONSECUTIVE_FAILURES]
    assert body["not_attempted"] == stations[codis.MAX_CONSECUTIVE_FAILURES :]
    assert codis_site["stored"] == []


@pytest.mark.parametrize(
    "query",
    [
        "stn_type=nope&month=2026-11",
        "stn_type=cwb&month=2026-13",
        "stn_type=cwb&month=202611",
        f"stn_type=cwb&month=2026-11&limit={codis.MAX_STATIONS_PER_CALL + 1}",
        "stn_type=cwb&month=2026-11&offset=-1",
        "month=2026-11",
    ],
)
def test_bad_arguments_are_rejected_without_calling_codis(codis_site, query):
    response = get(f"/v1/codis_daily?{query}")

    assert response.status_code == 422
    assert codis_site["requests"] == []


def test_month_defaults_when_omitted(codis_site, monkeypatch):
    monkeypatch.setattr(codis, "default_month", lambda: "2026-10")

    get("/v1/codis_daily?stn_type=cwb&limit=1")

    assert codis_site["stored"][0][1].startswith("codis_daily/2026-10/")
