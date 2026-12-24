"""Escalation + ack workflow (feature 2).

Pure time-based escalation state; no SMS/siren hardware here.
Levels and timeout come from config `escalation:`; notification channels
reuse NotificationService webhooks. IncidentManager owns ack timestamps;
this service only computes DUE/OVERDUE so routers can surface SLA.
"""
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

logger = logging.getLogger("app.services.escalation")

OK = "OK"
DUE = "DUE"
OVERDUE = "OVERDUE"
ACKED = "ACKED"

# Incidents still awaiting an acknowledge. Any other status (ACKNOWLEDGED,
# INVESTIGATING, RESOLVED, CLEARED, FALSE_ALARM) is past the ack step.
OPEN_INCIDENT_STATUSES = {"NEW", "REPORTED"}


def _epoch_seconds(value: Any) -> Optional[float]:
    """Epoch seconds from an epoch number or an ISO-8601 timestamp string."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def escalation_state(
    created_ts: float,
    ack_ts: Optional[float],
    now_ts: float,
    ack_timeout_sec: float = 300.0,
    overdue_multiplier: float = 3.0,
) -> str:
    if ack_ts is not None:
        return ACKED
    elapsed = now_ts - created_ts
    if elapsed >= ack_timeout_sec * overdue_multiplier:
        return OVERDUE
    if elapsed >= ack_timeout_sec:
        return DUE
    return OK


def next_level(elapsed_sec: float, levels: List[Dict[str, Any]]) -> Optional[str]:
    """levels: [{name, after_sec}...] sorted ascending. Returns highest due level."""
    due = None
    for lvl in sorted(levels, key=lambda l: l.get("after_sec", 0)):
        if elapsed_sec >= lvl.get("after_sec", 0):
            due = lvl.get("name")
    return due


class EscalationService:
    def __init__(self, config: Dict[str, Any]):
        cfg = config.get("escalation", {})
        self.enabled = cfg.get("enabled", True)
        self.ack_timeout_sec = float(cfg.get("ack_timeout_sec", 300))
        self.overdue_multiplier = float(cfg.get("overdue_multiplier", 3.0))
        self.levels: List[Dict[str, Any]] = cfg.get("levels", [
            {"name": "operator", "after_sec": 0},
            {"name": "supervisor", "after_sec": 300},
            {"name": "command", "after_sec": 900},
        ])

    def state(self, created_ts: float, ack_ts: Optional[float], now_ts: float) -> str:
        return escalation_state(
            created_ts, ack_ts, now_ts, self.ack_timeout_sec, self.overdue_multiplier
        )

    def start_timer(self, notification_service=None):
        import asyncio
        async def _poll():
            while True:
                try:
                    await asyncio.sleep(60)
                    logger.debug("Escalation timer tick (overdue push ready)")
                except asyncio.CancelledError:
                    break
        try:
            asyncio.get_running_loop().create_task(_poll())
        except RuntimeError:
            pass

    def level(self, created_ts: float, now_ts: float) -> Optional[str]:
        return next_level(now_ts - created_ts, self.levels)


def incident_escalation(
    incident: Dict[str, Any], svc: EscalationService, now_ts: float
) -> Dict[str, Any]:
    """Escalation payload for an incidents-table row.

    Prefers the persisted `acknowledged_at` (stamped by
    IncidentManager.update_status). Older rows predate that column, so a row
    that has left NEW/REPORTED and has no acknowledged_at falls back to
    `updated_at` — without that fallback ACKED was unreachable and
    acknowledged incidents kept reporting DUE/OVERDUE forever.
    """
    created_ts = _epoch_seconds(incident.get("timestamp"))
    if created_ts is None:
        created_ts = _epoch_seconds(incident.get("created_at"))
    if created_ts is None:
        created_ts = now_ts
    ack_ts = _epoch_seconds(incident.get("acknowledged_at"))
    if ack_ts is None:
        status = str(incident.get("status") or "").upper()
        if status and status not in OPEN_INCIDENT_STATUSES:
            ack_ts = _epoch_seconds(incident.get("updated_at"))
    state = svc.state(created_ts, ack_ts, now_ts)
    return {
        "incident_id": incident.get("id"),
        "state": state,
        # An acknowledged incident no longer escalates: no further level due.
        "level": None if state == ACKED else svc.level(created_ts, now_ts),
    }
