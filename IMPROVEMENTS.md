# R1v0.1 Improvement Backlog

Living list. Checked = shipped + verified. Open = agreed, not yet done.
Updated 2026-12-09 — reflects the Dec (12-07/08) code state; earlier entries
re-verified against the current tree before crossing off.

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

## Open — in ROI order

1. Inference throughput: CLOSED Sep-15 (68-min run: batch_infer 13-18ms, 5.0 fps/worker,
   0 drops, free 100%). Only re-open if a future run ingests > 5fps: read the drop-cause
   split + STAGE-TIMINGS from THAT run first (track_post dominated the frame; a
   bigger-batch engine trades against it, not instead of it).
2. Suite debt (local-verifiable — no venv on this box; verify on the host):
   agent_core circular import; personalized WithDb tz-naive datetimes. Both named in
   the Done test-gaps entry and left by design; fix before the next pytest sweep.
3. Perception-quality follow-ups still unbuilt (from suggestions.md, no new models
   needed): (a) super-resolution preprocessing before OCR plate crops (Real-ESRGAN
   distilled); (b) multi-frame plate aggregation — accumulate the best N sharpest
   crops per track, OCR all, majority-vote characters; (c) confidence-gated plate
   writes (only overwrite plate text above a threshold). ~2x OCR accuracy on real
   footage; blocked in practice on legible plates (ocr_engine.enabled stays false on
   the 640x480 samples — see item 5).
4. Model improvement loop (hard negative mining): sample frames whose detection
   confidence sits in the low/high band for later human review + fine-tune. The
   dets_raw/dets_after_roi/dets_postproc funnel counters already ride feed_metrics,
   so the DB sample source exists; the sampler itself is unbuilt.
5. Parked correctly, revisit with new inputs: OCR/Gemini flip (needs legible plates
   or a plate recognizer), anomaly model, file_watcher, TimescaleDB/Mongo,
   multi_scale enable (false until throughput-cost measured live).
6. Providers to wire (project-scale, not tasks): real signal controller URL, road
   network for optimize (`app/ml/route_optimizer.py:49` TODO — still returns a stub),
   event/weather api_urls. Until then: 501/[]/skipped honesty holds.
7. Live-proof outstanding: headway per-lane distributions (first run with
   `headway.enabled: true` decides whether gap_threshold_px=40 needs re-tuning);
   turning-movement ratios on the sample loops (min_chord_px 25 + through_max_deg
   30 pick the classifiers' tolerance — the loop replays may skew);
   ReID warm-start authority (DB-first vs pickle) observed end-to-end after a restart.
8. Planning datamart tier (capability review Tier 2) — rollups + export SHIPPED
   (Dec-09): `app/utils/rollups.py` pure shaping + `metrics_rollups` table fed by
   `rollup_expired_metrics`, which now runs at the TOP of every prune cycle so
   expiring rows are aggregated into 15-min buckets BEFORE the delete (feed_metrics
   was also never in the prune targets before — it grew unbounded; now added).
   Read side `GET /api/v1/analytics/count-matrix` merges rollups (old) + raw
   feed_metrics (recent) with no double counting, plus `/api/v1/analytics/count-matrix.csv`
   planner-native CSV. 13 unit tests green; DB write+read tiers proven end-to-end on
   real SQLite (a scratch probe caught a real column bug: the rollup query read
   `last_seen` but the movements table column is `timestamp` — fixed).
   Still open: per-class/lane matrices as first-class CSV columns (they ride the JSON
   `buckets[].per_lane/per_class` today) and corridor GeoJSON export (needs the road
   registry join).

## Standing deploy recipe (Kaggle)
git pull + RESTART backend (pull alone does not deploy). Hosting rebuild for frontend changes.
