"""Append-only event log for job-level audit trail.

Each event is written as a separate JSON file under ``job_dir/events/``.
File names are naturally sortable: ``<ISO8601>_<node_id>_<event_type>.json``.
No locking is required — each write creates a new file.
"""

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def write_event(
    job_dir: str,
    node_id: str,
    event_type: str,
    *,
    success: Optional[bool] = None,
    details: Optional[dict] = None,
    occurred_at: Optional[datetime] = None,
) -> Path:
    """Write a single event file to ``job_dir/events/``.

    A caller replaying a committed transition under node.lock may pass
    its persisted timestamp. Replays identify the same immutable event.
    """
    events_dir = Path(job_dir) / "events"
    events_dir.mkdir(parents=True, exist_ok=True)

    now = occurred_at or datetime.now(timezone.utc)
    ts = now.strftime("%Y%m%dT%H%M%S%f")[:-3] + "Z"  # ms precision

    safe_node = re.sub(r"[^a-zA-Z0-9_-]", "_", node_id)
    safe_type = re.sub(r"[^a-zA-Z0-9_-]", "_", event_type)
    uid = f"t{now.microsecond:06d}" if occurred_at else uuid.uuid4().hex[:8]
    filename = f"{ts}_{safe_node}_{safe_type}_{uid}.json"

    event = {
        "timestamp": now.isoformat(),
        "node_id": node_id,
        "event_type": event_type,
    }
    if success is not None:
        event["success"] = success
    if details is not None:
        event["details"] = details

    event_path = events_dir / filename
    if occurred_at:
        try:
            if json.loads(event_path.read_text()) != event:
                raise ValueError(f"Different event already recorded at {event_path}")
            return event_path
        except FileNotFoundError:
            pass
    # Use atomic write: write to tmp then rename.
    tmp_path = events_dir / f".{filename}.tmp.{os.getpid()}"
    try:
        tmp_path.write_text(json.dumps(event, indent=2, default=str))
        os.replace(str(tmp_path), str(event_path))
    except Exception:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise

    logger.debug(f"Event written: {event_path.name}")
    return event_path


def read_events(
    job_dir: str,
    *,
    node_id: Optional[str] = None,
    event_type: Optional[str] = None,
) -> list[dict]:
    """Read events from ``job_dir/events/``, optionally filtered.

    Returns a list of event dicts sorted by timestamp (ascending).
    """
    events_dir = Path(job_dir) / "events"
    if not events_dir.is_dir():
        return []

    events: list[dict] = []
    for p in sorted(events_dir.glob("*.json")):
        try:
            ev = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        if node_id and ev.get("node_id") != node_id:
            continue
        if event_type and ev.get("event_type") != event_type:
            continue
        events.append(ev)
    return events
