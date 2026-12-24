"""
A heartbeat that says "code that versions artifacts is serving".

The artifact-versions migration must only write while no pod of the previous
image is serving (old pods cannot read versioned documents) and never after a
rollback. Mappings cannot answer that: they stay after a rollback and appear
the moment the first new pod starts. So every new pod keeps one marker
document fresh:

    catalog_markers/artifact-versioning
      {schema_version, started_at, heartbeat_at, hostname, image}

- `heartbeat_at` is refreshed every HEARTBEAT_SECONDS. Stale (older than
  STALE_SECONDS) means no new pod is running: rolled back, or never deployed.
- `started_at` is when the current unbroken run of new pods began; it resets
  when a pod finds the heartbeat stale. Younger than SETTLE_SECONDS means a
  rolling update may still have an old pod serving.

`assess()` turns a marker into the reasons to refuse; it is pure, so the
migration script can use it without importing the application.

What it cannot see: any process running this code against the same ES (a
local run over a port-forward, a second deployment) keeps the heartbeat fresh,
the heartbeat stays fresh for up to STALE_SECONDS after a rollback, and the
settle period only covers a rolling update when new pods serve as soon as they
start (no readiness gating). So the runbook prefers an explicit
`--confirm-no-old-pods` after `kubectl get pods` shows only the new image —
compare it with `image` (CATALOG_IMAGE, when the deployment sets it).
"""

from __future__ import annotations

import logging
import os
import socket
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

MARKER_INDEX = "catalog_markers"
MARKER_ID = "artifact-versioning"
SCHEMA_VERSION = 1
HEARTBEAT_SECONDS = 60
STALE_SECONDS = 3 * HEARTBEAT_SECONDS
SETTLE_SECONDS = 15 * 60


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _status_of(exc: Exception) -> Optional[int]:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "meta", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def read_marker(es) -> Optional[Dict[str, Any]]:
    try:
        return dict(es.get(index=MARKER_INDEX, id=MARKER_ID)["_source"])
    except Exception as e:
        if _status_of(e) == 404:
            return None
        raise


def next_marker(
    current: Optional[Mapping[str, Any]],
    now: datetime,
    hostname: str,
    image: Optional[str] = None,
) -> Dict[str, Any]:
    """The marker after one heartbeat of this pod."""
    started = _parse((current or {}).get("started_at"))
    last = _parse((current or {}).get("heartbeat_at"))
    if started is None or last is None or (now - last).total_seconds() > STALE_SECONDS:
        started = now  # a new unbroken run of new pods begins
    return {
        "id": MARKER_ID,
        "schema_version": SCHEMA_VERSION,
        "started_at": started.isoformat(),
        "heartbeat_at": now.isoformat(),
        "hostname": hostname,
        "image": image,
    }


def beat(es, *, now: Optional[datetime] = None, hostname: Optional[str] = None) -> Dict[str, Any]:
    marker = next_marker(
        read_marker(es),
        now or utcnow(),
        hostname or socket.gethostname(),
        os.getenv("CATALOG_IMAGE") or None,
    )
    es.index(index=MARKER_INDEX, id=MARKER_ID, document=marker, refresh=True)
    return marker


def start_heartbeat(es_provider, stop_event: threading.Event) -> threading.Thread:
    """Keep the marker fresh until `stop_event` is set. Never raises."""

    def run():
        while not stop_event.is_set():
            try:
                beat(es_provider())
            except Exception:
                logger.warning("deployment marker heartbeat failed", exc_info=True)
            stop_event.wait(HEARTBEAT_SECONDS)

    thread = threading.Thread(target=run, daemon=True, name="deployment-marker")
    thread.start()
    return thread


def assess(
    marker: Optional[Mapping[str, Any]],
    *,
    now: Optional[datetime] = None,
    allow_unsettled: bool = False,
) -> List[str]:
    """Why it is not yet safe to write versioned documents in bulk ([] = safe)."""
    now = now or utcnow()
    if not marker:
        return ["no artifact-versioning code has started against this cluster (deploy it first)"]
    problems = []
    if int(marker.get("schema_version") or 0) < SCHEMA_VERSION:
        problems.append(
            f"the running code reports schema {marker.get('schema_version')}, {SCHEMA_VERSION} is needed"
        )
    last = _parse(marker.get("heartbeat_at"))
    if last is None or (now - last).total_seconds() > STALE_SECONDS:
        problems.append(
            "no artifact-versioning pod has sent a heartbeat for "
            f"{int((now - last).total_seconds()) if last else '?'} s: the old image may be "
            "serving (rolled back?)"
        )
    started = _parse(marker.get("started_at"))
    if not allow_unsettled and (
        started is None or (now - started).total_seconds() < SETTLE_SECONDS
    ):
        age = int((now - started).total_seconds()) if started else 0
        problems.append(
            f"the new pods started {age} s ago; a rolling update may still have an old pod "
            f"serving. Wait until {SETTLE_SECONDS} s have passed, or pass "
            "--confirm-no-old-pods after checking `kubectl rollout status`"
        )
    return problems
