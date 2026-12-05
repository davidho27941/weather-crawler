import hashlib
import json
import os

from datetime import datetime, timezone
from typing import Optional

from google.cloud import storage

from .logger import get_logger

logger = get_logger(__name__)

GCP_PROJECT = os.environ["GCP_PROJECT_ID"]

# Custom metadata key holding the digest of an object's `records`.
DIGEST_METADATA_KEY = "records_sha256"


def upload_gcs(data: str, bucket_name: str, blob_name: str):

    logger.info(
        "Background task triggered with following arguments:\n"
        f"{bucket_name=}\n"
        f"{blob_name=}\n"
    )

    client = storage.Client(project=GCP_PROJECT)

    bucket = client.bucket(bucket_name)

    blob = bucket.blob(blob_name)

    try:
        blob.upload_from_string(data)
    except Exception:
        logger.exception(
            f"An error occured when uploading data to {bucket_name} with blob name: {blob_name}."
        )
        raise
    else:
        logger.info("Upload task succeed.")


def observation_time_utc(payload: dict) -> Optional[datetime]:
    """Newest ``ObsTime.DateTime`` across the stations of an O-A0003-001
    payload, converted to UTC. ``None`` when the payload has no parseable
    observation time (unexpected shape, empty station list, error body)."""

    try:
        stations = payload["records"]["Station"]
        times = [
            datetime.fromisoformat(station["ObsTime"]["DateTime"])
            for station in stations
        ]
    except (KeyError, TypeError, ValueError):
        return None

    if not times or any(t.tzinfo is None for t in times):
        return None

    return max(times).astimezone(timezone.utc)


def records_digest(payload: dict) -> str:
    """SHA-256 of the canonical ``records`` section. ``ingested_at`` and the
    response envelope are left out, so two fetches of the same observation
    with the same values give the same digest."""

    canonical = json.dumps(
        payload["records"], sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )

    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_precondition_failed(exc: Exception) -> bool:
    # google.api_core.exceptions.PreconditionFailed carries code 412. Checked
    # by attribute so this module does not import google.api_core.
    return getattr(exc, "code", None) == 412


def _create_only(bucket, blob_name: str, data: str, digest: str) -> bool:
    """Upload ``data`` only if ``blob_name`` does not exist yet. Returns
    False when another writer created it first."""

    blob = bucket.blob(blob_name)
    blob.metadata = {DIGEST_METADATA_KEY: digest}

    try:
        blob.upload_from_string(data, if_generation_match=0)
    except Exception as exc:
        if _is_precondition_failed(exc):
            return False
        raise

    return True


def _stored_digest(bucket, blob_name: str) -> Optional[str]:
    """Digest recorded on an existing object; ``None`` if there is no such
    object. An object without the metadata key yields an empty string, which
    never equals a real digest."""

    blob = bucket.get_blob(blob_name)

    if blob is None:
        return None

    return (blob.metadata or {}).get(DIGEST_METADATA_KEY, "")


def store_weather_snapshot(bucket, data: str, fallback_blob_name: str) -> str:
    """Store one O-A0003-001 response, keyed by observation time.

    The API returns only the latest observation, and the crawler polls more
    often than CWA publishes, so most fetches repeat an observation already
    stored. Objects are therefore named after the observation time (UTC):

        weather_data/<obs date>/<HH_MM>.json              first copy
        weather_data/<obs date>/<HH_MM>.rev-<sha8>.json   same observation,
                                                          different values

    - same observation, same values      -> nothing is written
    - same observation, different values -> a revision object is written
      (CWA occasionally corrects a station after first publication; the
      bronze loader keeps the row with the latest ``ingested_at``)
    - no parseable observation time      -> unconditional upload under the
      fetch-time name, as before. Never drop a response because of this logic.

    Returns the name of the object written, or "" when it was a duplicate.
    """

    try:
        payload = json.loads(data)
        obs_time = observation_time_utc(payload)
        digest = records_digest(payload) if obs_time else None
    except (ValueError, KeyError, TypeError):
        obs_time, digest = None, None

    if obs_time is None or digest is None:
        logger.warning(
            "No parseable observation time in the response; "
            f"storing under fetch-time name {fallback_blob_name}."
        )
        bucket.blob(fallback_blob_name).upload_from_string(data)
        return fallback_blob_name

    prefix = f"weather_data/{obs_time:%Y-%m-%d}/{obs_time:%H_%M}"
    base_name = f"{prefix}.json"
    revision_name = f"{prefix}.rev-{digest[:8]}.json"

    stored = _stored_digest(bucket, base_name)

    if stored is None:
        if _create_only(bucket, base_name, data, digest):
            logger.info(f"Stored new observation {base_name}.")
            return base_name
        # Lost a race with a concurrent fetch: compare against what it wrote.
        stored = _stored_digest(bucket, base_name)

    if stored == digest:
        logger.info(f"Skipped duplicate of {base_name} (same content).")
        return ""

    if _stored_digest(bucket, revision_name) is not None:
        logger.info(f"Skipped duplicate of {revision_name} (same content).")
        return ""

    if _create_only(bucket, revision_name, data, digest):
        logger.info(f"Stored revised observation {revision_name}.")
        return revision_name

    logger.info(f"Skipped duplicate of {revision_name} (same content).")
    return ""


def upload_weather_snapshot(data: str, bucket_name: str, fallback_blob_name: str):

    logger.info(
        "Background task triggered with following arguments:\n"
        f"{bucket_name=}\n"
        f"{fallback_blob_name=}\n"
    )

    client = storage.Client(project=GCP_PROJECT)

    bucket = client.bucket(bucket_name)

    try:
        store_weather_snapshot(bucket, data, fallback_blob_name)
    except Exception:
        logger.exception(
            f"An error occured when storing weather data to {bucket_name} "
            f"(fetch-time name: {fallback_blob_name})."
        )
        raise
    else:
        logger.info("Upload task succeed.")
