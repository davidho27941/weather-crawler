# weather-crawler
A Cloud Run based Crawler for weather data.

## Overview
This FastAPI-based crawler retrieves weather and station data and uploads the
results as JSON files to a Google Cloud Storage (GCS) bucket.

## Prerequisites
- Python 3.12 or newer
- Install dependencies:
  ```bash
  pip install -r requirements.txt
  ```
  Core packages include:
  - fastapi==0.115.8
  - pandas==2.2.3
  - pydantic==2.10.6
  - uvicorn==0.34.0
  - aiohttp==3.11.13
  - google-cloud-storage==3.1.0
  - httpx==0.28.1
  - asynctest==0.13.0
  - pytest-asyncio==0.25.3

## Environment Variables
Set the following variables before running the application:
- `CWA_AUTH_TOKEN` – authorization token for weather APIs
- `GCS_BUCKET` – bucket name used to store JSON files
- `GCP_PROJECT_ID` – Google Cloud project containing the bucket

## How `/v1/weather` stores data
The CWA API returns only the latest observation, so the endpoint is meant to
be polled more often than CWA publishes (every 5 minutes for a 10-minute
feed). Objects are named after the observation time in UTC, not the fetch
time, and repeats are not stored again:

- `weather_data/<obs date>/<HH_MM>.json`: first copy of an observation
- `weather_data/<obs date>/<HH_MM>.rev-<sha8>.json`: the same observation
  fetched later with different values (CWA sometimes corrects a station)
- same observation with the same values: nothing is written
- response without a parseable observation time: stored under the fetch-time
  name `weather_data/<fetch date>/<HH_MM>.json`

The service account needs `roles/storage.objectCreator` and
`roles/storage.objectViewer` on the bucket: the content digest of an
existing object is read from its metadata before deciding whether to write.

## Usage
Start the service with:
```bash
uvicorn app:app --host 0.0.0.0 --port 8888
```

Available endpoints:
- `GET /v1/weather`
- `GET /v1/weather_station?stn_type=<manned|unmanned>`
- `GET /v1/rain_fall_station`

## Testing
Run tests using:
```bash
pytest
```
