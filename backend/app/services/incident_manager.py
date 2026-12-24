import logging
import asyncio
import uuid
import time
from datetime import datetime, timezone
from typing import Dict, Any, Optional

from app.models.traffic import IncidentTypeEnum, IncidentSeverityEnum, IncidentStatusEnum
from app.models.websocket import WebSocketMessage, WebSocketMessageTypeEnum
from app.websocket.connection_manager import ConnectionManager, MessagePriority
from app.services.notification_service import NotificationService
from app.services.v2x_service import V2XService

logger = logging.getLogger("app.services.incident_manager")

# Snapshot severity gate: only these severities may trigger a jpg write.
# Rank order mirrors IncidentSeverityEnum. Threshold itself comes from
# config (incident_management.snapshot_min_severity, default HIGH).
_SEVERITY_RANK = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}

# Incident type -> V2X directive mapping. Only safety-relevant types broadcast;
# everything else returns None (logged + dashboard only). Severity gate below
# (HIGH/CRITICAL) is the volume throttle, same as notifications.
_V2X_DIRECTIVE_BY_TYPE = {
    "WRONG_WAY": "LANE_CLOSED",
    "TAILGATING": "REDUCE_SPEED",
    "ILLEGAL_PARKING": "HAZARD_ALERT",
    "TRAFFIC_JAM": "REDUCE_SPEED",
    "CONGESTION": "REDUCE_SPEED",
    "ACCIDENT": "HAZARD_ALERT",
    "STALLED_VEHICLE": "HAZARD_ALERT",
    "STOPPED_VEHICLE": "HAZARD_ALERT",
    "DEBRIS": "HAZARD_ALERT",
    "PEDESTRIAN_HAZARD": "HAZARD_ALERT",
    "WEATHER_HAZARD": "HAZARD_ALERT",
    "ROAD_WORK": "HAZARD_ALERT",
    "OTHER": "HAZARD_ALERT",
}

class IncidentManager:
    def __init__(
        self,
        config: Dict[str, Any],
        db_manager,
        connection_manager: ConnectionManager,
        notification_service: Optional[NotificationService] = None,
        v2x_service: Optional[V2XService] = None,
        traffic_signal_service: Optional[Any] = None,
    ):
        self.config = config
        self._db_manager = db_manager
        self._connection_manager = connection_manager
        self._notification_service = notification_service
        self._v2x_service = v2x_service
        # Shared singleton injected by ServiceContainer (services.py). Earlier
        # this class built its own TrafficSignalService per incident inside
        # create_incident(), which re-seeded the default signals on every
        # incident (duplicate "Initialized N mock signals" log lines --
        # Oct-18 run: one per CRITICAL incident) and left an httpx client per
        # incident dangling. None keeps the adaptive-response step a no-op.
        self._traffic_signal_service = traffic_signal_service
        self._feed_manager = None
        self._road_service = None
        
        # Debouncing: { "feed_id_anomaly_details": timestamp }
        self._active_alerts = {}
        self._debounce_interval = self.config.get("incident_management", {}).get("debounce_interval", 300) # 5 mins

        # Snapshot dedup: { "feed_id:vehicle_id": last_snapshot_unix_ts }.
        # Gates the disk write only — incidents themselves are still logged
        # at the upstream rate-limit. Cooldown is generous (default 5 min, same
        # as the upstream alert debounce) so a wrong-way storm on one vehicle
        # produces one snapshot per episode, not one per detection. See
        # create_incident() for the gate site.
        self._snapshot_last_fire: Dict[str, float] = {}
        self._snapshot_cooldown_sec: float = float(
            self.config.get("incident_management", {}).get("snapshot_cooldown_sec", 300.0)
        )
        # Per-feed snapshot rate cap (Sep-05: Feed_1 wrote ~10 jpgs in 15s --
        # distinct vehicles, so the per-vehicle cooldown above never gated
        # it). Rolling window: at most N snapshots per feed per 60s; excess
        # incidents are still logged, only the disk write is shed.
        self._snapshot_feed_window: Dict[str, list] = {}
        self._snapshot_max_per_feed_per_min: int = int(
            self.config.get("incident_management", {}).get("snapshot_max_per_feed_per_min", 6)
        )
        # Snapshot severity gate (backlog item 3): only incidents at or above
        # this severity trigger a jpg write. The incident itself is always
        # logged + broadcast; only the disk write is shed. Default HIGH, so
        # MEDIUM congestion/info anomalies stop writing snapshots while
        # HIGH/CRITICAL safety alerts still do. Accepts enum or string.
        _min_sev = self.config.get("incident_management", {}).get(
            "snapshot_min_severity", "HIGH"
        )
        _min_sev = _min_sev.value if hasattr(_min_sev, "value") else str(_min_sev)
        self._snapshot_min_severity = _min_sev.upper()
        if self._snapshot_min_severity not in _SEVERITY_RANK:
            logger.warning(
                f"Unknown snapshot_min_severity {self._snapshot_min_severity!r}, "
                "falling back to HIGH"
            )
            self._snapshot_min_severity = "HIGH"
        
        logger.info("IncidentManager initialized.")

    def set_feed_manager(self, feed_manager):
        """Sets the feed manager to avoid circular imports."""
        self._feed_manager = feed_manager
        logger.info("FeedManager set in IncidentManager.")

    def set_road_service(self, road_service):
        """Sets the road registry for direction-aware incident language."""
        self._road_service = road_service
        logger.info("RoadService set in IncidentManager.")

    async def _request_snapshot_gated(self, feed_id: str, incident_id: str) -> bool:
        """Request a snapshot subject to the per-feed rate cap.

        Returns True when the snapshot was requested, False when shed by
        the cap. The incident itself is unaffected -- only the jpg write.
        """
        if self._snapshot_max_per_feed_per_min > 0:
            now = time.time()
            window = self._snapshot_feed_window.get(feed_id, [])
            window = [t for t in window if now - t < 60.0]
            if len(window) >= self._snapshot_max_per_feed_per_min:
                logger.debug(
                    f"Snapshot shed for feed {feed_id} "
                    f"({len(window)} in the last 60s, cap {self._snapshot_max_per_feed_per_min})"
                )
                self._snapshot_feed_window[feed_id] = window
                return False
            window.append(now)
            self._snapshot_feed_window[feed_id] = window
        try:
            await self._feed_manager.request_snapshot(feed_id, incident_id)
            return True
        except Exception as e:
            logger.warning(f"Failed to request snapshot for incident {incident_id}: {e}")
            return False

    def _schedule_evidence_completion(self, incident: Dict[str, Any], incident_id: str) -> None:
        """Mint the evidence bundle now, then complete it when the snapshot lands.

        The ingestion worker writes the snapshot on its own thread after this
        returns, so there is nothing to copy at mint time. A short bounded poll
        runs in the background: on each pass any snapshot that has appeared is
        copied in and the manifest is re-sealed. The poll gives up after
        `evidence.snapshot_wait_sec` and leaves the bundle honestly recording
        `snapshots: []` rather than inventing imagery that never arrived.
        """
        try:
            from app.services.evidence_service import EvidenceService
            from app.config import get_current_config
            from pathlib import Path as _Path

            ev_cfg = self.config.get("evidence", {})
            svc = EvidenceService(config=self.config)

            # Mint immediately so an incident is never without a manifest.
            svc.save_bundle(incident=incident, snapshot_paths=[], clip_path=None)

            wait_sec = float(ev_cfg.get("snapshot_wait_sec", 20.0))
            interval = float(ev_cfg.get("snapshot_poll_sec", 1.0))
            try:
                snap_dir = _Path(get_current_config().snapshots_dir)
            except Exception:
                snap_dir = _Path("backend/data/snapshots")

            async def _complete() -> None:
                deadline = time.time() + wait_sec
                while time.time() < deadline:
                    await asyncio.sleep(interval)
                    try:
                        found = svc.find_snapshots_on_disk(incident, snap_dir)
                        if found:
                            svc.attach_snapshots(incident, [str(p) for p in found], None)
                            return
                    except Exception as e:
                        logger.debug(f"Evidence completion poll error: {e}")
                        return
                logger.debug(
                    f"Evidence bundle {incident_id} left without snapshot after "
                    f"{wait_sec:.0f}s; manifest records snapshots=[]"
                )

            asyncio.create_task(_complete())
        except Exception as e:
            logger.debug(f"Evidence bundle scheduling skipped: {e}")

    async def create_incident(
        self,
        location: Dict[str, Any],
        incident_type: IncidentTypeEnum,
        severity: IncidentSeverityEnum,
        description: str,
        source_feed_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        bypass_debounce: bool = False
    ) -> Optional[str]:
        """
        Creates and saves a new incident report.
        Includes debouncing logic to prevent duplicate reports for the same event.
        """
        try:
            # 1. Debounce check
            if not bypass_debounce and source_feed_id:
                # Create a key based on feed and incident characteristics
                # For safety alerts, we might use the vehicle ID or subtype
                det_key = details.get("subtype") or details.get("details") or description
                debounce_key = f"{source_feed_id}_{det_key}"
                
                now = time.time()
                last_time = self._active_alerts.get(debounce_key, 0)
                if now - last_time < self._debounce_interval:
                    logger.debug(f"Debounced duplicate incident for {source_feed_id}: {det_key}")
                    return None
                
                self._active_alerts[debounce_key] = now

            # 1b. Direction-aware language: when the source feed is placed on
            # a registered road, append corridor context to the description
            # ("traveling SW on NE-bound Main St, 300 m along, 80 m from
            # intersection ...") and store structured geo_context in details.
            # Debounce key above already used the raw description, so this
            # never destabilizes dedup. Never fails the incident.
            details = dict(details) if details else {}
            geo_context = None
            if source_feed_id and self._feed_manager and self._road_service:
                try:
                    entry = self._feed_manager.process_registry.get(source_feed_id) or {}
                    cfg = entry.get("config_info")
                    lat = location.get("latitude")
                    lng = location.get("longitude")
                    if (lat is None or lng is None) and cfg is not None:
                        lat = getattr(cfg, "latitude", None)
                        lng = getattr(cfg, "longitude", None)
                    if lat is not None and lng is not None:
                        road_id = getattr(cfg, "road_id", None) if cfg is not None else None
                        snap = self._road_service.describe_snap(
                            float(lat), float(lng), road_id=road_id
                        )
                        motion_bearing = None
                        vel = details.get("velocity")
                        H = entry.get("geo_homography")
                        if vel and H is not None:
                            try:
                                from app.utils.geo_calibration import pixel_vector_to_bearing
                                motion_bearing = pixel_vector_to_bearing(
                                    H, 0.5, 0.9, (float(vel[0]), float(vel[1]))
                                )
                            except Exception:
                                motion_bearing = None
                        from app.utils.incident_language import describe_geo_context
                        geo_context = describe_geo_context(snap, motion_bearing)
                        if geo_context is not None:
                            # Cross-camera handoff: other placed cameras on the
                            # same road, ranked by distance ahead in the
                            # vehicle's direction of travel.
                            try:
                                from app.utils.handoff import handoff_candidates
                                cams = []
                                for fid, e2 in (self._feed_manager.process_registry or {}).items():
                                    c2 = e2.get("config_info") if isinstance(e2, dict) else None
                                    if c2 is None:
                                        continue
                                    cams.append({
                                        "feed_id": fid,
                                        "name": getattr(c2, "name", None) or fid,
                                        "latitude": getattr(c2, "latitude", None),
                                        "longitude": getattr(c2, "longitude", None),
                                        "heading_deg": getattr(c2, "heading_deg", None),
                                        "road_id": getattr(c2, "road_id", None),
                                    })
                                road_obj = self._road_service._roads.get(snap.get("road_id") or "")
                                if road_obj is not None:
                                    geo_context["handoff"] = handoff_candidates(
                                        road_obj, source_feed_id, motion_bearing, cams
                                    )
                            except Exception:
                                geo_context["handoff"] = []
                except Exception as e_geo:
                    logger.debug(f"[incident] geo-context enrichment failed: {e_geo}")
            if geo_context:
                details["geo_context"] = geo_context
                phrase = geo_context["phrase"]
                _ho = geo_context.get("handoff") or []
                if _ho:
                    phrase += (
                        f"; hand off to {_ho[0]['name']} "
                        f"{int(round(_ho[0]['distance_ahead_m']))} m ahead"
                    )
                description = f"{description} — {phrase}"

            # 2. Construct Incident Data
            incident_id = str(uuid.uuid4())
            now_dt = datetime.now(timezone.utc)
            
            incident_data = {
                "id": incident_id,
                "feed_id": source_feed_id,
                "type": incident_type.value if hasattr(incident_type, "value") else incident_type,
                "severity": severity.value if hasattr(severity, "value") else severity,
                "description": description,
                "status": IncidentStatusEnum.REPORTED.value,
                "timestamp": time.time(),
                "created_at": now_dt,
                "updated_at": now_dt,
                "latitude": location.get("latitude"),
                "longitude": location.get("longitude"),
                "snapshot_path": (details.get("snapshot_path") if details else None) or (details.get("meta", {}).get("snapshot_path") if details else None),
                "assigned_to": None,
                "resolution_notes": None,
                "details": details or None,
            }

            # 3. Persist to DB
            success = await self._db_manager.create_incident(incident_data)
            if not success:
                logger.error(f"Failed to persist incident {incident_id} to database.")
                return None

            # 4. Log Audit Event
            await self.log_audit_event(
                user_id="SYSTEM",
                action="CREATE",
                resource_type="INCIDENT",
                resource_id=incident_id,
                details=f"Incident created: {description}"
            )

            # 5. Broadcast via WebSocket
            message = WebSocketMessage(
                type=WebSocketMessageTypeEnum.GENERAL_NOTIFICATION,
                data={
                    "message_type": "new_incident",
                    "title": f"New {incident_data['type']} Incident",
                    "message": description,
                    "severity": incident_data["severity"],
                    "incident_id": incident_id,
                    "feed_id": source_feed_id
                }
            )
            await self._connection_manager.broadcast_to_topic(
                message.model_dump_json(),
                topic="incidents",
                priority=MessagePriority.HIGH
            )

            # 6. External Notifications
            if self._notification_service:
                # Run in background to not block the pipeline
                asyncio.create_task(self._notification_service.notify_incident(incident_data))

            # 6b. V2X broadcast (HIGH/CRITICAL safety types only). Disabled by
            # default (v2x.enabled False); when enabled, receivers get a UDP
            # directive per incident. Background task, never blocks pipeline.
            if self._v2x_service and self._v2x_service.enabled:
                _v2x_sev = str(incident_data["severity"]).upper()
                if _SEVERITY_RANK.get(_v2x_sev, 0) >= _SEVERITY_RANK["HIGH"]:
                    _directive = _V2X_DIRECTIVE_BY_TYPE.get(str(incident_data["type"]).upper())
                    if _directive:
                        _zone = "ALL"
                        if details:
                            _zone = (
                                details.get("lane")
                                or details.get("zone_id")
                                or (details.get("meta", {}) or {}).get("lane")
                                or "ALL"
                            )
                        asyncio.create_task(
                            self._v2x_service.broadcast_directive(
                                feed_id=source_feed_id or "UNKNOWN",
                                zone_id=str(_zone),
                                directive_type=_directive,
                                value=incident_id,
                            )
                        )
                    else:
                        logger.debug(
                            f"V2X skipped for incident {incident_id} "
                            f"(type {incident_data['type']} has no directive)"
                        )

            # 6c. Traffic signal adaptive response (closes hub control loop).
            # Uses the shared singleton injected at construction -- the block
            # used to build a fresh TrafficSignalService here per incident
            # (duplicate mock-seed log lines + one httpx client per incident).
            await self._adaptive_signal_response(location, severity)

            # 7. Request Snapshot (severity gate + per-vehicle dedup + rate cap)
            # The incident itself is rate-limited by (feed_id, subtype) upstream,
            # but a wrong-way storm that produces N distinct vehicles still spawns
            # N incidents, each requesting a snapshot, and N jpg writes per minute
            # (Sep-04: 850 incidents -> 850 snapshot jpg writes in 19 min). Each
            # vehicle only needs ONE snapshot for the active wrong-way episode;
            # gate the snapshot on per-vehicle cooldown so the storm doesn't
            # multiply into a snapshot storm. The incident log itself is preserved
            # (rate-limit above), only the disk write is deduplicated.
            if source_feed_id and self._feed_manager and details:
                # Severity gate first: LOW/MEDIUM incidents are logged +
                # broadcast but never touch the disk (no cooldown bookkeeping).
                _sev = severity.value if hasattr(severity, "value") else str(severity)
                _sev = _sev.upper()
                if _SEVERITY_RANK.get(_sev, 0) < _SEVERITY_RANK[self._snapshot_min_severity]:
                    logger.debug(
                        f"Snapshot shed for incident {incident_id} "
                        f"(severity {_sev} < {self._snapshot_min_severity})"
                    )
                else:
                    _veh = details.get("vehicle_id") or details.get("meta", {}).get("vehicle_id")
                    if _veh:
                        _snap_key = f"{source_feed_id}:{_veh}"
                        _now_snap = time.time()
                        _last_snap = self._snapshot_last_fire.get(_snap_key, 0.0)
                        if _now_snap - _last_snap < self._snapshot_cooldown_sec:
                            logger.debug(
                                f"Snapshot suppressed for {_snap_key} "
                                f"(within {self._snapshot_cooldown_sec}s cooldown, "
                                f"last={_last_snap:.1f})"
                            )
                        else:
                            self._snapshot_last_fire[_snap_key] = _now_snap
                            await self._request_snapshot_gated(source_feed_id, incident_id)
                    else:
                        # No vehicle_id available (e.g. congestion incidents) — snapshot
                        # as before. The (feed_id, subtype) rate-limit still applies.
                        await self._request_snapshot_gated(source_feed_id, incident_id)

            # 9. Evidence bundle (feature 1).
            #    The snapshot is written ASYNCHRONOUSLY by the ingestion
            #    worker (save_snapshot cmd -> thread -> file on disk), and its
            #    `snapshot_saved` control message is acked-and-dropped in
            #    inference_worker, so the path never reaches us here. Minting
            #    the bundle with snapshot_paths=[] therefore produced an empty
            #    bundle for every live incident. Instead: mint the sealed
            #    manifest now, and complete it on the deferred pass once the
            #    worker has written the file.
            try:
                ev_cfg = self.config.get("evidence", {})
                if ev_cfg.get("enabled", True):
                    self._schedule_evidence_completion(incident_data, incident_id)
            except Exception as e:
                logger.debug(f"Evidence bundle skipped: {e}")

            logger.info(
                f"Successfully created incident {incident_id} on feed "
                f"{source_feed_id or 'UNKNOWN'}: {description}"
            )
            return incident_id

        except Exception as e:
            logger.error(f"Error in create_incident: {e}", exc_info=True)
            return None

    async def update_status(
        self,
        incident_id: str,
        new_status: IncidentStatusEnum,
        user_id: str = "SYSTEM",
        notes: Optional[str] = None
    ) -> bool:
        """Updates the status of an incident and logs the transition."""
        try:
            existing = await self._db_manager.get_incident_by_id(incident_id)
            if not existing:
                logger.warning(f"Attempted to update non-existent incident {incident_id}")
                return False

            old_status = existing.get("status")
            if old_status == new_status.value:
                return True

            updates = {
                "status": new_status.value,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }
            # Persist the acknowledge time once, when the incident first leaves
            # the open states. Later transitions (resolve, clear) keep it, so
            # the escalation SLA reflects when it was actually acknowledged.
            if (
                new_status.value not in ("NEW", "REPORTED")
                and existing.get("acknowledged_at") is None
            ):
                updates["acknowledged_at"] = time.time()
            if notes:
                updates["resolution_notes"] = notes

            success = await self._db_manager.update_incident(incident_id, updates)
            if success:
                await self.log_audit_event(
                    user_id=user_id,
                    action="STATUS_CHANGE",
                    resource_type="INCIDENT",
                    resource_id=incident_id,
                    details=f"Status changed from {old_status} to {new_status.value}. Notes: {notes}"
                )
                
                # Broadcast update
                message = WebSocketMessage(
                    type=WebSocketMessageTypeEnum.GENERAL_NOTIFICATION,
                    data={
                        "message_type": "incident_update",
                        "incident_id": incident_id,
                        "status": new_status.value,
                        "notes": notes
                    }
                )
                await self._connection_manager.broadcast_to_topic(
                    message.model_dump_json(),
                    topic="incidents",
                    priority=MessagePriority.NORMAL
                )
                return True
            return False
        except Exception as e:
            logger.error(f"Error updating incident status: {e}")
            return False

    async def assign_incident(self, incident_id: str, user_id: str) -> bool:
        """Assigns an incident to a specific user/operator."""
        try:
            success = await self._db_manager.update_incident(incident_id, {
                "assigned_to": user_id,
                "updated_at": datetime.now(timezone.utc).isoformat()
            })
            if success:
                await self.log_audit_event(
                    user_id="SYSTEM",
                    action="ASSIGN",
                    resource_type="INCIDENT",
                    resource_id=incident_id,
                    details=f"Incident assigned to user: {user_id}"
                )
                return True
            return False
        except Exception as e:
            logger.error(f"Error assigning incident: {e}")
            return False

    async def log_audit_event(
        self,
        user_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        details: str,
        ip_address: Optional[str] = None
    ):
        """Records an event in the audit log."""
        sql = """
        INSERT INTO audit_log (user_id, action, resource_type, resource_id, details, ip_address, timestamp)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """
        params = (user_id, action, resource_type, resource_id, details, ip_address, time.time())
        try:
            # DatabaseManager._execute_write is synchronous, we run in thread
            await asyncio.to_thread(self._db_manager._execute_write, sql, params)
        except Exception as e:
            logger.error(f"Failed to log audit event: {e}")

    async def _adaptive_signal_response(
        self, location: Dict[str, Any], severity: Any
    ) -> None:
        """Ask the SHARED TrafficSignalService for an adaptive signal response.

        Uses the singleton injected at construction by ServiceContainer.
        Before Oct-20 this block built a fresh TrafficSignalService per
        incident inside create_incident(), which:
          - re-seeded the default signals on every incident (duplicate
            "Initialized N mock signals" log lines -- one per CRITICAL
            incident in the Oct-18 live run, backend_services.log 128/334),
          - opened (and abandoned) an httpx.AsyncClient per incident.
        suggest_signal_adjustment applies its own config gating and location
        validation, so the old outer ts_cfg condition is no longer needed.
        Failures are swallowed to DEBUG exactly like the inline block: the
        incident flow must never break on the signal-control side channel.
        """
        try:
            if self._traffic_signal_service is not None:
                await self._traffic_signal_service.suggest_signal_adjustment(
                    incident_location={
                        "latitude": location.get("latitude"),
                        "longitude": location.get("longitude"),
                    },
                    incident_severity=severity,
                )
        except Exception as e:
            logger.debug(f"Adaptive signal response skipped: {e}")
