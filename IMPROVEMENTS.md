# R1v0.1 Improvement Backlog

Living list. Checked = shipped + verified. Open = agreed, not yet done.
Updated 2026-12-21 — reflects the Dec-20 commits and Dec-21 corridor GeoJSON
export; earlier entries re-verified against the current tree before crossing off.

## Done (live-proof outstanding where noted)

- [x] Wrong-way lane gate + flow-log throttle (`app/services/safety_monitor.py`)
- [x] Hard-brake threshold 12.0 (`behavior_analysis.accel_threshold_mps2`)
- [x] ReID gallery atomic save, pid-unique tmp (`app/services/reid_manager.py`)
- [x] Tunnel password redaction in WS logs + jest test (`hosting/lib/api/backendBaseUrl.ts`)
- [x] WS frame heartbeat sampled 1/300 (`hosting/lib/websocket/WebSocketClient.ts`)
- [x] Signals honesty: paths, `get_all_signal_states`, str/enum phases, ACCEPTED member, [] + 503 unconfigured
- [x] V2X incident broadcast wired (`incident_manager.py` -> `V2XService.broadcast_directive`,
  HIGH/CRITICAL only, type->directive map; disabled by default `v2x.enabled False`)
- [x] Incidents PATCH undefined `db` fixed
- [x] Predictive sidebar computed from live series; AIInsightsPanel drops signal prescription
- [x] Retention watches `backend/data/snapshots`
- [x] RouteHistoryPanel path, optimize 501, supported-areas []
- [x] Weather/EventService gated on config; node broadcast default False
- [x] batch_size 8 -> 2; per-detect + feed_manager/connection_manager logs demoted
- [x] config-key drift purge: 6 dead keys removed; `accel_threshold_mps2` single-sourced
  under `behavior_analysis` (top-level copy deleted 2026-08-17; new sections need the
  matching AppConfig/or typed-model field or pydantic silently drops them)
- [x] Lane bands 0..2 from ROI x-range (`lane_bands`, `CoreModule._assign_lane_band`)
- [x] Sep-05/07 wrong-way hardening: max-speed ceiling 250px/s (ID-switch teleports),
  confirm-frames 3 consecutive, cooldown on emission only (`safety_monitor.py`);
  two-way per-band verdict + fast-attack/bounded-release streak (`lane_calibrator.py`);
  lane id in WRONG_WAY log. Live-proof: 0 wrong-way flags Sep-15 68-min run (66
  two_way=True flow verdicts, streak max 39/800).
- [x] Snapshot storm gated three-deep: per-vehicle cooldown 300s + per-feed cap
  6/min + severity floor HIGH (`snapshot_min_severity`, `incident_manager.py` step 7).
  Live-proof: 31 requested + 31 saved, 1:1 with decel incidents.
- [x] SHM visibility + log hygiene: global-acquired/rel_set/missing in SHM-STATS,
  pressure on free-fraction first; PONG race demoted to debug, feed-history
  error->warn, WS reconnect notify-once. Dec-03/04: SHM-STATS readability plus
  WS RTT-degradation WARNING/INFO transitions, configurable inference-pool stop
  grace (`feed_manager.inference_pool_stop_grace_seconds: 10`)
- [x] Inference throughput closed (Sep-09/15): STAGE-TIMINGS + drop-cause split shipped;
  68-min run closed it — batch_infer 13-18ms (GPU ~5% of frame cost, so batch=1 TRT
  is NOT the limiter), track_post 30-54ms dominant, 5.0 fps/worker flat, 0 drops,
  free 100%. Ceiling above 5fps ingest untested.
- [x] Lane verification: bands 0..5 calibrate on all feeds, per-band judging,
  per-track vote hysteresis (`lane_bands.hysteresis_frames: 3`), 0 wrong-way on the
  68-min live proof. Decel note resolved: the -10.6/-12.2 incidents are the ~300s
  sample-video LOOP replaying its brake scene under new track ids, not real braking
  (clock-exact repetition + sub-second drift per pass = footage physics).
- [x] SHM pool 4000 (Sep-15 tripwire passed: free 100% all run; revisit only with
  new pressure data)
- [x] ReID sync cost: `_sync_from_redis` = one pipeline round-trip + single batch
  vstack + single lock hold (was O(N^2)); live-proof reid 0.5-3.3ms/frame, ~22k matches
- [x] ReID gallery pruning: Redis gallery TTL 14400s + persisted-gallery prune
  (`vehicle_detection.reid.db_prune_enabled/keep` -> `prune_reid_identities` via the
  single-writer q:db_writes path)
- [x] ReID warm start: one authority per boot (DB first, pickle fallback) — closes
  the restart recognition gap (cold gallery + re-reg churn)
- [x] Simulation service deletion verified (dead, zero inbound refs)
- [x] Alerts RBAC + endpoints (delete/ack/get_by_id) fixed + alerts table widened +
  migration backfills legacy narrow DBs
- [x] Signal set_phase broadcast enum fixed (SIGNAL_STATE_UPDATE -> SIGNAL_UPDATE)
- [x] Test gaps closed: signals router+service, incidents PATCH, weather/events skip
  paths, supported-areas [] + optimize 501, predictive MAPE. Adjacent debt left:
  agent_core circular import, personalized WithDb tz-naive datetimes (both still open).
  test_dependencies.py removed (tested a dead helper).
- [x] **Adaptive frame skipping SHIPPED** (was listed Open): scene-motion skip
  (`inference.motion_skip`, downscaled-gray MAD < threshold -> passthrough) plus the
  backlog-driven `performance.global_skip_factor` valve; deliberate skips counted in
  `frames_skipped`, kept separate from load-shed `frames_dropped`
- [x] **Track lifecycle quality SHIPPED** (was listed Open):
  `app/utils/track_quality.py` — per-track 0..1 quality (confidence EMA + probation
  hit ratio, decayed on miss), pairwise occlusion flags (`is_occluded`/`occluded_by`),
  aggregates ride feed metrics (`avg_track_quality`/`low_quality_tracks`/`occluded_tracks`)
  and feed_metrics.extra via planning_metrics
- [x] **Per-feed health scoring SHIPPED** (was listed Open):
  `app/utils/health_score.py` composite 0-100 score + grade (status/fps/drops/SHM
  pressure/calibration/track-quality/camera-health), surfaced in health_service status
- [x] **Temporal detection fusion SHIPPED** (was in suggestions.md):
  `app/services/temporal_fusion.py` — cross-frame vote/average on low-confidence
  detections (IoU >= 0.5 over a 3-frame window, min_support 2, high-conf pass-through);
  wired in core_module before tracking; `temporal_fusion` config section, default on
- [x] **Multi-scale detection SHIPPED (default OFF)**: `app/services/multiscale.py`
  re-scans expanded crops around small/uncertain boxes and merges; the `multi_scale`
  section ships `enabled: false` — turn on after measuring the throughput cost live
- [x] **Camera-motion compensation SHIPPED**: `app/services/motion_comp.py` —
  sparse optical-flow global motion subtracted from track velocities; cv2 lazily
  imported; `camera_motion.compensation_enabled: true`
- [x] SQLite resilience wave 2 on /kaggle: DELETE-journal forced on /kaggle paths
  (no WAL mmap -> no corruption), corrupt-file quarantine + schema recreation, boot
  and mid-run quick_check/integrity self-heal, ReID identity saves through the
  single-writer db_writes queue
- [x] Redis-bus failure edge declared: RedisHealth tracker + `/health` 503 on
  degradation; outage logging throttled to state-change-only across the scaling monitor
- [x] Orphaned inference slots fixed (scale_pool recomputes the full slot map):
  the slot-2 no-consumer case that drained SHM into the decode-shed storm
- [x] Detection-quality funnel counters (dets_raw/dets_after_roi/dets_postproc) ride
  feed_metrics.extra so detector tuning has DB evidence
- [x] Churn telemetry + snapshot sidecar privacy masking (`.boxes.json` written at
  the snapshot_saved control point; PrivacyService masks bundle copies)
- [x] Data-collection expansion (Dec-08): /travel-times routes merged (one
  registration each: persisted-first + compute fallback), expansion writer batch
  loop hardened (failed items re-enqueue, per-stream failure isolation), analytics
  buffer flushed on shutdown
- [x] **Headway analysis SHIPPED (Dec-09)**: `app/services/headway.py` — same-lane
  following distance between consecutive vehicles (pixel-space bumper gap on the
  lane's flow axis + headway time at the follower's own speed). Companion — not a
  duplicate — of tailgating: also reports the STEADY-following state the TTC gate
  never sees, and aggregates per-lane gap/headway distributions. Metrics-only (no
  anomalies/cooldowns — tailgating owns the incident path); enabled by default,
  rides feed_metrics.extra via planning_metrics. 17 unit tests green (local).
- [x] **Turning-movement counts SHIPPED (Dec-09, capability-review play 5.1)**:
  `app/services/movements.py` — distance-throttled centroid sampler on the
  tracker's own track dict + a pure classifier run ONCE per track at
  on_track_expired (through/left/right/u_turn from the signed turn between
  first and last heading, with from_lane/to_lane from the positional bands).
  Full stack: movements table (SQLite; prune-covered, indexed on
  feed_id+movement), q:db_writes "movement" message type handled in BOTH the
  writer's main loop and its shutdown drain, per-feed aggregate in
  combined_metrics (rides feed_metrics.extra), read path
  `GET /api/v1/analytics/movements` (`get_movement_summary` + provenance
  block), and frontend types (MovementRecord / headway / movements on
  SurveillanceFeedMessage). 15 unit tests green; DB write+read tiers proven
  end-to-end against a real SQLite file locally (not live-run proof).
- [x] **VRU conflict stream + Vision-Zero tier SHIPPED (Dec-09, review §5.4)**:
  near-miss events were live-only metrics debounced into PEDESTRIAN_HAZARD
  incidents — the raw pair stream behind conflict RATES never persisted. Now:
  the worker's vru_near_miss anomaly carries the frame's pair events; the
  analytics service persists each pair into safety_events (subtype
  vru_near_miss, meta = vru_class/ttc_sec/min_dist_px) with a per-pair
  cooldown (`vru_analysis.persist_pair_events`, `pair_cooldown_seconds: 10`)
  and a bounded in-place pruned pair map; read path
  `GET /api/v1/analytics/safety/vru` (`app/utils/safety_rates.py` +
  `get_vru_conflict_summary`) reports per-feed / per-class / TTC-severity
  counts, worst-conflict vehicles, and exposure-normalized
  conflicts-per-1000-VRU (exposure = mean VRU counts from feed_metrics.extra,
  feed-filtered to the same entity as the conflicts). Pixel-space provenance
  carried on every response. 12 unit tests green; DB + analytics tiers proven
  end-to-end on real SQLite with the real AnalyticsService (a probe caught the
  block's placement inside the `if vehicles and self._safety_monitor` gate —
  it is anomaly-driven and was moved to function level).
- [x] **VRU tier at network scale SHIPPED (Dec-09)**: VRU count means now ride
  the rollup tier (metrics_rollups.vru, extracted in rollups.py, written at
  prune time), so the exposure denominator survives the raw window;
  get_vru_conflict_summary merges rollup-tier conflicts (safety JSON) +
  exposure mean-of-means with the raw pair rows. New
  `GET /api/v1/analytics/safety/vru-network` re-keys per-feed conflicts to the
  road registry via the same placement path as the OD matrix
  ("<road_id>@<bucket>m", "feed:<id>" unplaced), ranked worst-corridor-first,
  with per-corridor rate recomputed from network exposure. 18 rollup unit
  tests green (5 new for vru exposure + merge); DB + network tiers proven
  end-to-end on real SQLite (rollup means persist, both tiers merge, corridor
  grouping places Feed_1+Feed_2 at main-st@300m and keeps Feed_3 as
  feed:Feed_3).

- [x] **Hard-negative mining SHIPPED (Dec-09, model improvement loop)**:
  `app/services/negative_mining.py` pure predicates (uncertain band
  [band_low, band_high), per-feed cooldown, rolling hourly cap, bounded
  in-place state) + `_capture_hard_negative` in the inference worker --
  the only place the RAW pixels and the post-filter detection list coexist
  -- writing jpgs under gitignored data/hard_negatives and enqueueing the
  manifest through the single-writer q:db_writes path. `negative_samples`
  table (insert batch + read batch + prune-covered, writer handles the new
  type in the main loop AND the shutdown drain), read path
  `GET /api/v1/analytics/training/samples` (the labeling queue). Off by
  default: samples are raw pixels (training needs the blur-free frame), so
  capture is an operator opt-in documented in the config + manifest meta.
  15 unit tests green; worker decision sequence + DB tiers proven end-to-end
  on real SQLite (cooldown/cap/window transitions, manifest round-trip with
  meta JSON, malformed rows rejected, prune covers the table).

- [x] **Suite debt cleared + two live bugs fixed through it (Dec-15)**:
  agent_core circular import — `prediction_scheduler` is now TYPE_CHECKING-only
  on `AnalyticsService` (annotation-only use; the module-level import made
  `prediction_scheduler -> app.services package init -> services.py ->
  feed_manager -> prediction_scheduler` a partial-import cycle whenever
  prediction_scheduler was imported first); `from __future__ import
  annotations` added. agent_core test suite: 7 passed.
  personalized WithDb suite (7 failures, 3 root causes): (a) tz-naive DateTime
  columns written with AWARE datetimes silently dropped the offset at the SQLite
  driver — in-memory values stayed aware, fresh reads came back naive,
  comparisons raised TypeError; the service now writes naive UTC via
  `_utcnow()` (stored bytes unchanged) and `record_route_history` normalizes
  via astimezone(utc).replace(tzinfo=None); (b) `str(dict)` round-tripped
  through `json.loads` in `_get_most_frequent_destination` (single-quoted repr
  != JSON) — it ALWAYS raised, so no proactive suggestion could ever fire; keys
  now json.dumps'd and only a single clear winner returns (ties -> None);
  (c) `POST /routes/history` was a live 500 — `record_route_history` is
  implemented (RouteHistoryEntry -> RouteHistoryModel, suggestion log flips to
  accepted_and_completed; `suggestion_id` field added to the model); tests also
  fixed for AsyncMock-on-awaited-helper (a sync MagicMock made the await raise
  inside a swallowed generic except = false-green), the (ID: ...) log format,
  DESC-order group summary, and RouteHistoryEntry's required fields.
  16/16 service tests + router probes green (TestClient WITHOUT the lifespan
  block — the lifespan needs the full stack and hangs in a constrained venv).
  Sibling live 500 discovered, NOT fixed: `POST /routes/personalized` calls
  `get_personalized_route`, which the service does not implement — blocked on
  route_optimizer's stub (open item 6).
- [x] Per-class/lane matrices as first-class CSV columns (Dec-15): the CSV
  export header now carries `per_class_<class>` / `per_lane_<lane>` blocks built
  from the sorted union of keys across the returned buckets (deterministic
  header, blank cells where a key is absent in a bucket, keys CSV-escaped),
  riding the same one-row-per-(bucket x feed) shape. Verified with a router
  probe through FastAPI (union/blank/escaping/empty cases).
- [x] **DB-outage hardening from the Dec-15 run's 29-minute persistence blackout
  (Dec-15, log-driven)**: vehicle.db corrupted mid-run (quick_check: "On tree
  page 123797 cell 0: invalid page number 128196"); quarantine worked, then the
  RECOVERY itself failed (`_create_sqlite_tables` -> `disk I/O error` on the
  /kaggle mount) and left a VALID-BUT-EMPTY file: quick_check says "ok" on an
  empty db, so nothing re-triggered recovery and every write failed "no such
  table" for 29 minutes (7,484 errors, 9 circuit-breaker trips, 66 drop
  batches, 199 incident-persist losses). Three fixes, all local-verified:
  (a) `_recover_corrupt_db` now delegates to `_create_fresh_schema_with_retry`
  — bounded retries, partial file discarded between attempts, and success only
  reported when tables actually exist (post-state check); (b) the connect-time
  liveness probe treats "valid file, ZERO tables, age > 60s" as broken state
  and self-heals under the schema lock (age-gate + lock re-check protect the
  boot window) — this alone would have capped the Dec-15 outage at ~1 minute;
  (c) the writer freezes per-item attempt counting while failures are
  CONSECUTIVE (systemic outage): the old policy burned every queued item's 5
  attempts within seconds of the DB going down and dropped 66 batches of good
  data BEFORE the circuit breaker's first pause (probe: old code drops 40/40
  items in an 6s outage; fixed code drops 0/40). Item-specific failures in a
  healthy DB are unaffected (they don't produce consecutive failing batches).
  (d) feed_manager's 9,941 "Failed to parse analytics output item: " warnings
  were actually db_writes-queue-FULL drops (`queue.Full`'s str() is empty) —
  now counted and logged with the real cause, rate-limited. Verified: 5/5
  DB-recovery probes green on real temp files (residue self-heal, boot-window
  protection, transient-error retry, clean give-up, quarantine e2e) +
  writer-freeze probe on the real writer loop in a subprocess. Full per-file
  tree sweep: 3 intended flips vs baseline, zero regressions.

- [x] **Evidence dir doubled-path bug fixed (Dec-15, user-reported)**:
  `EvidenceService` wrapped the config value `backend/data/evidence` in a
  bare `Path()` — CWD-relative, unlike `db_path`/`snapshots_dir`/`video_output`/
  `feeds_config_path`/sample-feed paths which `_resolve_paths` in `app/config.py`
  anchors to the project root. Correct only when the app starts from the repo
  root; started from `backend/` (the natural Kaggle pattern) it created
  `backend/backend/data/evidence` beside the real `backend/data`. Baseline
  reproduces it; fixed in two places: `_resolve_paths` now anchors
  `evidence.dir` (and creates it, like snapshots) plus `roads_config_path` /
  `presets_config_path` (identical CWD-relative shape in services that build
  `Path(persistence_path)` directly), and `EvidenceService.__init__` itself
  anchors via the new shared `resolve_project_path()` helper so raw-dict
  constructions (incident_manager passes its own config through) can't
  recreate it. The helper handles both repo spellings (`backend/data/x` and
  bare `data/x` — the pavement router's hand-rolled workaround shows the same
  convention) and is a no-op for absolute paths. Verified with a subprocess
  probe over BOTH start dirs (repo root and backend/): evidence/roads/presets
  all land in `<root>/backend/data`, nothing doubles. Full per-file sweep vs
  baseline: still only the 3 intended flips, zero regressions.
- [x] **Plate OCR quality SHIPPED (Dec-20, `407ee5e6`)**:
  `app/services/plate_ocr.py` per-track bounded ring + confidence-weighted
  character-level majority vote, acceptance gating (`new_conf >= current_conf`),
  optional Real-ESRGAN upscale with honest bicubic+unsharp/CLAHE fallback, and
  `vehicle_tracks.ocr_confidence` populated. Defaults preserve current behavior;
  `ocr_engine.enabled` remains false on the 640x480 samples.
- [x] **Honest 501 for `POST /routes/personalized` (Dec-20, `7778ccf1`)**:
  replaces the live 500 while the routing service has no real road-network
  implementation (`app/ml/route_optimizer.py:49` TODO).
- [x] **Hard-negative sample path fix (Dec-20, `089d545c`)**: resolved through
  `resolve_project_path` so samples land under `backend/data/hard_negatives`
  instead of `<root>/data/hard_negatives` (completes `c20cd04c`).
- [x] **DB hardening round 2 + proactive rotation (Dec-20, `ac78bc9c`,
  `df08cd4a`, `58898b48`, `f8755cbb`)**: aiosqlite pragma parity,
  `synchronous=FULL` on DELETE-journal mode, lock-coordinated quarantine and
  temp-file `os.replace` recovery, `NullPool` async engine for inode
  convergence, boot marker for rotation interval, proactive `VACUUM INTO`
  rotation lowered `20 -> 10 min`, and definitive corruption signatures bypass
  the healthy re-probe silent-accept. Needs live Kaggle run to verify.
- [x] **Planning datamart tier + Corridor GeoJSON export SHIPPED (Dec-09 /
  Dec-15 / Dec-21)**: `app/utils/rollups.py` + `metrics_rollups` table fed by
  `rollup_expired_metrics` at prune time, `GET /api/v1/analytics/count-matrix`
  (raw + rollup merge) and `/count-matrix.csv` (with per-class/lane columns).
  Dec-21 adds `app/utils/corridor_geojson.py`,
  `AdvancedAnalyticsService.get_corridor_geojson`, and
  `GET /api/v1/analytics/corridors.geojson`: RFC 7946 `[lng, lat]` LineString
  corridors joined with sample-weighted count-matrix metrics and VRU conflicts;
  unplaced feeds remain visible as Point features (when coordinated) and are
  listed in `metadata.unplaced_feeds`. 5 stdlib unit tests green + `py_compile`
  clean (`backend/tests/test_corridor_geojson.py`, local).

## Open — in ROI order

1. DB-corruption root cause still UNKNOWN (Dec-20 hardening is in, see Done):
   on the Kaggle box, run `sqlite3 data/vehicle.db.corrupt-* ".recover"` on the
   quarantined file and compare page counts vs the fresh DB before the next
   run (ephemeral disk; not reproducible locally). Also confirm the Dec-20
   proactive `VACUUM INTO` 10-min rotation boot line and recovery behavior on
   the next live run (pull + restart).
2. Providers to wire (project-scale, not tasks): real signal controller URL,
   road network for optimize (`app/ml/route_optimizer.py:49` TODO — still
   returns a stub, which also keeps `POST /routes/personalized` at 501), and
   event/weather `api_urls`. Until then: 501/[]/skipped honesty holds.
3. Live-proof outstanding: headway per-lane distributions (first run with
   `headway.enabled: true` decides whether `gap_threshold_px=40` needs
   re-tuning); turning-movement ratios on the sample loops (`min_chord_px=25` +
   `through_max_deg=30` pick the classifiers' tolerance — the loop replays may
   skew); ReID warm-start authority (DB-first vs pickle) observed end-to-end
   after a restart; and full `pytest` / live runtime verification of the
   Dec-04 architectural fixes (`ARCHITECTURE.md`).
4. Parked correctly, revisit with new inputs: OCR/Gemini flip
   (`ocr_engine.enabled` stays false until legible plates or a plate
   recognizer are available), anomaly model, `file_watcher`, TimescaleDB/Mongo,
   `multi_scale` enable (false until throughput-cost measured live), and
   `adaptive_streaming` `small_bg` producer (unwired).

## Standing deploy recipe (Kaggle)
git pull + RESTART backend (pull alone does not deploy). Hosting rebuild for frontend changes.
