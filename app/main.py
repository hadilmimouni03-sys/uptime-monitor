import time
from datetime import UTC, datetime
from itertools import count
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from prometheus_client import Gauge, Histogram
from pydantic import BaseModel, Field, HttpUrl

from app.observability import logger, setup_observability
from app.safe_http import UnsafeTargetError, pinned_get, resolve_public

app = FastAPI(title="Uptime Monitor API", version="1.0.0")
setup_observability(app)

MONITOR_UP = Gauge("monitor_up", "1 if the last check succeeded", ["id", "name"])
CHECK_LATENCY = Histogram("monitor_check_seconds", "Latency of target checks", ["id", "name"])

monitors: dict[int, dict] = {}
ids = count(1)
HISTORY_SIZE = 20
TIMEOUT = 5.0
HEADERS = {"User-Agent": "uptime-monitor/1.0 (+https://github.com)"}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


class MonitorIn(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    url: HttpUrl


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response


def get_monitor(monitor_id: int) -> dict:
    monitor = monitors.get(monitor_id)
    if not monitor:
        raise HTTPException(status_code=404, detail="Monitor not found")
    return monitor


def summary(monitor: dict) -> dict:
    last = monitor["history"][-1] if monitor["history"] else None
    return {
        "id": monitor["id"],
        "name": monitor["name"],
        "url": monitor["url"],
        "created_at": monitor["created_at"],
        "last_check": last,
    }


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/monitors", status_code=201)
def create_monitor(data: MonitorIn):
    url = str(data.url)
    try:
        resolve_public(urlsplit(url).hostname)
    except UnsafeTargetError as exc:
        logger.warning("monitor_rejected", url=url, reason=str(exc))
        raise HTTPException(status_code=400, detail="URL must point to a public host") from exc
    monitor_id = next(ids)
    monitors[monitor_id] = {
        "id": monitor_id,
        "name": data.name,
        "url": url,
        "created_at": datetime.now(UTC).isoformat(),
        "history": [],
    }
    logger.info("monitor_created", monitor_id=monitor_id, url=url)
    return summary(monitors[monitor_id])


@app.get("/monitors")
def list_monitors():
    return [summary(m) for m in monitors.values()]


@app.get("/monitors/{monitor_id}")
def read_monitor(monitor_id: int):
    monitor = get_monitor(monitor_id)
    return {**summary(monitor), "history": monitor["history"]}


@app.delete("/monitors/{monitor_id}", status_code=204)
def delete_monitor(monitor_id: int):
    monitor = get_monitor(monitor_id)
    if monitor["history"]:
        labels = (str(monitor_id), monitor["name"])
        MONITOR_UP.remove(*labels)
        CHECK_LATENCY.remove(*labels)
    del monitors[monitor_id]
    logger.info("monitor_deleted", monitor_id=monitor_id)


@app.post("/monitors/{monitor_id}/check")
def check_monitor(monitor_id: int):
    monitor = get_monitor(monitor_id)
    start = time.perf_counter()
    result = {"checked_at": datetime.now(UTC).isoformat()}
    try:
        response = pinned_get(monitor["url"], TIMEOUT, HEADERS)
        result.update(up=response.status_code < 400, status_code=response.status_code)
    except UnsafeTargetError as exc:
        logger.warning("monitor_check_blocked", monitor_id=monitor_id, url=monitor["url"], reason=str(exc))
        raise HTTPException(status_code=400, detail="URL no longer resolves to a public host") from exc
    except httpx.HTTPError as exc:
        result.update(up=False, status_code=None, error=type(exc).__name__)
    elapsed = time.perf_counter() - start
    result["response_ms"] = round(elapsed * 1000, 1)

    labels = (str(monitor_id), monitor["name"])
    CHECK_LATENCY.labels(*labels).observe(elapsed)
    MONITOR_UP.labels(*labels).set(1 if result["up"] else 0)
    monitor["history"] = (monitor["history"] + [result])[-HISTORY_SIZE:]

    log = logger.info if result["up"] else logger.warning
    log("monitor_checked", monitor_id=monitor_id, url=monitor["url"], **result)
    return {"monitor_id": monitor_id, **result}
