"""Daily values from CWA's CODiS site, for cross-checking the O-A0003-001 API.

CODiS serves one station-month per request ("report_month": one row per
day). This module fetches those reports for the stations listed in
``codis_stations.csv`` and stores each raw response in GCS:

    codis_daily/<YYYY-MM>/<station_id>.json

The object is overwritten on every fetch: the report of the current month
grows day by day, and CODiS may correct earlier days.

CODiS is a website endpoint, not a published API. Requests are sequential,
spaced ``REQUEST_INTERVAL_SECONDS`` apart, and carry a User-Agent that says
what this is.
"""

import asyncio
import calendar
import csv
import json
import re

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import aiohttp

from .logger import get_logger

logger = get_logger(__name__)

CODIS_URL = "https://codis.cwa.gov.tw/api/station"
USER_AGENT = "weather-crawler/0.1 (scheduled crawler; daily climate reports)"

# Values CODiS accepts as `stn_type`. A wrong type is answered with HTTP 200
# and no rows, not with an error.
STN_TYPES = ("cwb", "auto_C0", "auto_C1", "agr")

REQUEST_INTERVAL_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 2.0

# Cloud Run cuts a request off at 300 s. A station takes about 2.5 s (the
# request plus the interval), so one call handles at most this many.
MAX_STATIONS_PER_CALL = 80

# Stop early when CODiS looks down, rather than walk the whole list.
MAX_CONSECUTIVE_FAILURES = 5

TAIPEI = timezone(timedelta(hours=8))

_STATIONS_FILE = Path(__file__).parent / "codis_stations.csv"
_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def load_stations(stn_type: str) -> List[str]:
    """Station IDs of one CODiS type, in file order."""

    with open(_STATIONS_FILE, newline="", encoding="utf-8") as f:
        return [
            row["station_id"]
            for row in csv.DictReader(f)
            if row["stn_type"] == stn_type
        ]


def parse_month(month: str) -> Tuple[int, int]:
    match = _MONTH_RE.match(month)

    if not match:
        raise ValueError(f"month must be YYYY-MM, got {month!r}")

    return int(match.group(1)), int(match.group(2))


def default_month(now: Optional[datetime] = None) -> str:
    """Month of yesterday in Asia/Taipei. On the 1st this is the month that
    just ended, so its last day is fetched once it is complete."""

    now = now or datetime.now(TAIPEI)

    return f"{now.astimezone(TAIPEI) - timedelta(days=1):%Y-%m}"


def build_form(station_id: str, stn_type: str, month: str) -> Dict[str, str]:
    year, mon = parse_month(month)
    last_day = calendar.monthrange(year, mon)[1]

    return {
        "date": f"{month}-01T00:00:00.000+08:00",
        "type": "report_month",
        "stn_ID": station_id,
        "stn_type": stn_type,
        "more": "",
        "start": f"{month}-01T00:00:00",
        "end": f"{month}-{last_day:02d}T00:00:00",
        "item": "",
    }


async def post_report(
    session: aiohttp.ClientSession, form: Dict[str, str]
) -> Tuple[int, str]:
    async with session.post(CODIS_URL, data=form) as response:
        return response.status, await response.text()


def count_days(response_text: str) -> Optional[int]:
    """Number of daily rows in a report; ``None`` when the body is not a
    CODiS report (not JSON, error code, unexpected shape)."""

    try:
        payload = json.loads(response_text)

        if payload.get("code") != 200:
            return None

        data = payload["data"]

        return len(data[0]["dts"]) if data else 0
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return None


async def fetch_report(
    session: aiohttp.ClientSession, station_id: str, stn_type: str, month: str
) -> Tuple[Optional[str], Optional[int]]:
    """One station-month. Returns ``(response_text, days)``; ``(None, None)``
    when every attempt failed."""

    form = build_form(station_id, stn_type, month)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            status_code, response_text = await post_report(session, form)
            days = count_days(response_text) if status_code == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            status_code, days = repr(exc), None

        if days is not None:
            return response_text, days

        logger.warning(
            f"CODiS request failed for {station_id} {month} "
            f"(attempt {attempt}/{MAX_ATTEMPTS}, status: {status_code})."
        )

        if attempt < MAX_ATTEMPTS:
            await asyncio.sleep(RETRY_BACKOFF_SECONDS * attempt)

    return None, None


def wrap_report(
    response_text: str, station_id: str, stn_type: str, month: str, ingested_at: str
) -> str:
    """The raw CODiS payload plus what is needed to load it without parsing
    the object name."""

    return json.dumps(
        {
            "station_id": station_id,
            "stn_type": stn_type,
            "month": month,
            "ingested_at": ingested_at,
            "response": json.loads(response_text),
        },
        ensure_ascii=False,
    )


async def crawl_month(
    month: str, stn_type: str, station_ids: List[str], store
) -> Dict[str, object]:
    """Fetch and store the reports of ``station_ids`` one after another.

    ``store(data, blob_name)`` is awaited for every non-empty report.

    A station whose report has no rows is listed under ``empty`` and nothing
    is stored for it: CODiS answers that way for a month with no data and
    for a wrong ``stn_type``. A station that could not be fetched or stored
    is listed under ``failed``. After ``MAX_CONSECUTIVE_FAILURES`` in a row
    the rest are listed under ``not_attempted``.
    """

    stored, empty, failed, not_attempted = [], [], [], []
    consecutive_failures = 0

    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
    headers = {"User-Agent": USER_AGENT}

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        for position, station_id in enumerate(station_ids):
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                not_attempted = station_ids[position:]
                logger.error(
                    f"{consecutive_failures} CODiS failures in a row; "
                    f"stopping with {len(not_attempted)} stations not attempted."
                )
                break

            if position:
                await asyncio.sleep(REQUEST_INTERVAL_SECONDS)

            response_text, days = await fetch_report(
                session, station_id, stn_type, month
            )

            if response_text is None:
                failed.append(station_id)
                consecutive_failures += 1
                continue

            consecutive_failures = 0

            if days == 0:
                logger.warning(f"CODiS returned no rows for {station_id} {month}.")
                empty.append(station_id)
                continue

            ingested_at = f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
            data = wrap_report(response_text, station_id, stn_type, month, ingested_at)

            try:
                await store(data, f"codis_daily/{month}/{station_id}.json")
            except Exception:
                # upload_gcs has already logged the traceback.
                failed.append(station_id)
                continue

            stored.append(station_id)

    logger.info(
        f"CODiS daily {month} {stn_type}: stored {len(stored)}, "
        f"empty {len(empty)}, failed {len(failed)}, "
        f"not attempted {len(not_attempted)}."
    )

    return {
        "month": month,
        "stn_type": stn_type,
        "requested": len(station_ids),
        "stored": len(stored),
        "empty": empty,
        "failed": failed,
        "not_attempted": not_attempted,
    }
