import json

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

import weather_crawler.api as api

# Same wiring as app.py. Built here because CI runs `pytest test/`, which
# does not put the repo root (where app.py lives) on sys.path.
app = FastAPI()
app.include_router(api.router)


@pytest.fixture
def stored(monkeypatch):
    """Replace the CWA fetch and the GCS upload; record what gets stored."""

    calls = []

    async def fake_get_data(endpoint, source_type="cwa"):
        return 200, json.dumps({"records": {}})

    def fake_upload(data, bucket_name, blob_name):
        calls.append((bucket_name, blob_name, json.loads(data)))

    monkeypatch.setattr(api, "get_data", fake_get_data)
    monkeypatch.setattr(api, "upload_gcs", fake_upload)
    monkeypatch.setattr(api, "upload_weather_snapshot", fake_upload)

    return calls


@pytest.mark.parametrize(
    "path, prefix",
    [
        ("/v1/weather", "weather_data/"),
        ("/v1/weather_station?stn_type=manned", "weather_station/manned/"),
        ("/v1/rain_fall_station", "rain_fall/"),
    ],
)
def test_upload_is_finished_when_the_response_returns(stored, path, prefix):
    response = TestClient(app).get(path)

    assert response.status_code == 200
    assert len(stored) == 1
    bucket_name, blob_name, data = stored[0]
    assert bucket_name == api.GCS_BUCKET
    assert blob_name.startswith(prefix)
    assert "ingested_at" in data


def test_failed_upload_is_a_500_not_a_silent_background_error(monkeypatch, stored):
    def failing_upload(data, bucket_name, blob_name):
        raise RuntimeError("gcs unavailable")

    monkeypatch.setattr(api, "upload_weather_snapshot", failing_upload)

    response = TestClient(app, raise_server_exceptions=False).get("/v1/weather")

    assert response.status_code == 500
