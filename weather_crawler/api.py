import os
import json
import aiohttp

from fastapi import FastAPI, APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.concurrency import run_in_threadpool
from datetime import datetime, timedelta

from typing import Optional, Tuple

from .logger import get_logger
from .decorators import request_with_restries
from .backgroud_task import upload_gcs, upload_weather_snapshot
from . import codis

logger = get_logger(__name__)

router = APIRouter(prefix="/v1")

TOKEN = os.environ["CWA_AUTH_TOKEN"]
GCS_BUCKET = os.environ["GCS_BUCKET"]

CWA_WEATHER_URL = "https://opendata.cwa.gov.tw"
AGRI_RAIN_FALL_URL = "https://data.moa.gov.tw"


def add_ingestion_time(data: str, full_date: str) -> str:

    data = json.loads(data)
    data = data | {"ingested_at": full_date}

    return json.dumps(data)


def build_url(endpoint: str, source_type: str = "cwa") -> str:
    """Join the source's base URL with ``endpoint``.

    ``endpoint`` may be given with or without a leading slash; the result never
    contains an empty path segment (``//``), which strict servers (e.g. Jetty 12)
    reject with ``400 Ambiguous URI empty segment``.
    """

    path = "/" + endpoint.lstrip("/")

    match source_type:
        case "cwa":
            return f"{CWA_WEATHER_URL}{path}?Authorization={TOKEN}"

        case "agri":
            return f"{AGRI_RAIN_FALL_URL}{path}"

        case _:
            raise ValueError("Provided source type not available.")


async def store_before_responding(upload, data: str, bucket_name: str, blob_name: str):
    """Run the (blocking) GCS upload in a worker thread and wait for it.

    The upload used to be a FastAPI BackgroundTask, i.e. it ran after the
    response was sent. Cloud Run throttles the CPU of an instance that has no
    request in flight, so on a freshly started instance the first GCS call
    stalled until the next request arrived or it timed out. Storing before
    responding keeps the CPU allocated, and a failed upload now surfaces as a
    500 that Cloud Scheduler retries instead of a log line nobody sees.
    """

    await run_in_threadpool(upload, data, bucket_name, blob_name)


@request_with_restries
async def get_data(endpoint: str, source_type: str = "cwa") -> Tuple[int, str]:

    header = {"Content-Type": "application/json"}

    url = build_url(endpoint, source_type)

    # Log the endpoint only: the CWA URL carries the auth token as a query param.
    logger.info(f"Starting to fetch data from {source_type} endpoint {endpoint}.")

    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=header) as response:
            status_code = response.status
            response_text = await response.text()

    logger.info("Finished.")

    return status_code, response_text


@router.get("/weather", status_code=200)
async def get_weather_data():

    logger.info("`weather` endpoint has been triggered.")

    endpoint = f"/api/v1/rest/datastore/O-A0003-001"

    status_code, responce_text = await get_data(endpoint)

    date = f"{datetime.now():%Y-%m-%d}"
    date_hhmm = f"{datetime.now():%H_%M}"
    full_date = f"{datetime.now():%Y-%m-%d_%H_%M}"

    data = add_ingestion_time(responce_text, full_date)

    # Fetch-time name, used only when the response has no parseable
    # observation time. Normally the object is named after the observation
    # time and repeats are skipped; see store_weather_snapshot.
    blob_name = f"weather_data/{date}/{date_hhmm}.json"

    await store_before_responding(upload_weather_snapshot, data, GCS_BUCKET, blob_name)

    logger.info("Request complete.")


@router.get("/weather_station", status_code=200)
async def get_weather_station_info(stn_type: str):

    logger.info(f"`weather_station` endpoint has been triggered with {stn_type} type.")

    match stn_type:
        case "manned":
            endpoint = "/api/v1/rest/datastore/C-B0074-001"
        case "unmanned":
            endpoint = "/api/v1/rest/datastore/C-B0074-002"
        case _:
            raise ValueError(f"Provided argument {stn_type} is invalid.")

    status_code, responce_text = await get_data(endpoint)

    date = f"{datetime.now():%Y-%m-%d}"
    date_hhmm = f"{datetime.now():%H_%M}"
    full_date = f"{datetime.now():%Y-%m-%d_%H_%M}"

    data = add_ingestion_time(responce_text, full_date)

    blob_name = f"weather_station/{stn_type}/{date}/{date_hhmm}.json"

    await store_before_responding(upload_gcs, data, GCS_BUCKET, blob_name)

    logger.info("Request complete.")


@router.get("/rain_fall_station", status_code=200)
async def get_rain_fall_station_data():

    logger.info(f"`rain_fall_station` endpoint has been triggered.")

    endpoint = "/api/v1/TaiwanRainfallStationInformationType"

    status_code, responce_text = await get_data(endpoint, source_type="agri")

    date = f"{datetime.now():%Y-%m-%d}"
    date_hhmm = f"{datetime.now():%H_%M}"
    full_date = f"{datetime.now():%Y-%m-%d_%H_%M}"

    data = add_ingestion_time(responce_text, full_date)

    blob_name = f"rain_fall/{date}/{date_hhmm}.json"

    await store_before_responding(upload_gcs, data, GCS_BUCKET, blob_name)

    logger.info("Request complete.")


@router.get("/codis_daily")
async def get_codis_daily(
    stn_type: str,
    month: Optional[str] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(codis.MAX_STATIONS_PER_CALL, ge=1),
):
    """Fetch CODiS daily reports (one station-month each) and store them.

    ``month`` is YYYY-MM and defaults to the month of yesterday in Taipei.
    ``offset`` / ``limit`` select a slice of the stations of ``stn_type``:
    a call handles at most ``codis.MAX_STATIONS_PER_CALL`` stations so that
    it finishes inside the Cloud Run request timeout.

    Responds 500 when any station failed, so that Cloud Scheduler retries;
    reports are overwritten, so a retry is harmless.
    """

    if stn_type not in codis.STN_TYPES:
        raise HTTPException(422, f"stn_type must be one of {codis.STN_TYPES}.")

    if limit > codis.MAX_STATIONS_PER_CALL:
        raise HTTPException(
            422, f"limit must be at most {codis.MAX_STATIONS_PER_CALL}."
        )

    month = month or codis.default_month()

    try:
        codis.parse_month(month)
    except ValueError as exc:
        raise HTTPException(422, str(exc))

    station_ids = codis.load_stations(stn_type)[offset : offset + limit]

    logger.info(
        f"`codis_daily` endpoint has been triggered: {month=} {stn_type=} "
        f"{offset=} {limit=} stations={len(station_ids)}."
    )

    async def store(data: str, blob_name: str):
        await store_before_responding(upload_gcs, data, GCS_BUCKET, blob_name)

    summary = await codis.crawl_month(month, stn_type, station_ids, store)

    logger.info("Request complete.")

    ok = not summary["failed"] and not summary["not_attempted"]

    return JSONResponse(summary, status_code=200 if ok else 500)
