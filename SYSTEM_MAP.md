# Traffic Management Hub (R1v0.1) — Complete System Map

> **Honesty note:** The previous version of this artifact was surface-level and contained stale assumptions (e.g., it referenced `frontend/` instead of `hosting/`, claimed CesiumJS instead of Leaflet, and omitted ~85% of routers, services, workers, IPC queues, and DB tables). Everything below is source-verified directly against the repository (`backend/`, `hosting/`, `functions/`, `dataconnect/`, `backend/configs/`, and [ARCHITECTURE.md](file:///c:/Users/HP/Desktop/R1v0.1/ARCHITECTURE.md)).

---

## 1. End-to-End Runtime Architecture & Process Tree

The backend is a **multi-process, Redis-IPC, GPU-accelerated** system—not a single FastAPI script. The active frontend lives in `hosting/` (Next.js 16, React 19, Leaflet, Recharts, Three.js, `@msgpack/msgpack`).

```mermaid
flowchart TB
    subgraph Client["Browser / Operator Client (hosting/ Next.js 16 + React 19)"]
        UI["24 App Router Pages<br/>(Dashboard, Surveillance, Map, Incidents,<br/>Analytics, Signals, Routes, Records, Nodes...)"]
        Map["TrafficMap / LeafletMap<br/>(2D GIS, GeoJSON corridors, coverage wedges)"]
        Charts["Recharts Widgets<br/>(Flow, Predictive, OD, Heatmap, Eco, Lanes)"]
        WS_C["WebSocketClient Singleton<br/>(msgpack binary + JSON, 25s PING / 100s PONG)"]
        Worker["video-worker.js<br/>(OffscreenCanvas / frame decode off main thread)"]
        FB_C["Firebase Client SDK<br/>(Auth, Firestore, Storage, Functions)"]
    end

    subgraph Edge["Next.js Server Proxy & Tunnel Layer"]
        Proxy["/api/v1/[[...path]]/route.ts<br/>(dynamic .env* mtime-cached reverse proxy)"]
        GeoProxy["/api/geocode/route.ts + /probe/route.ts"]
        Tunnel["Cloudflare / ngrok / loca.lt Tunnel<br/>(?password= / X-Tunnel-Auth)"]
    end

    subgraph FastAPI["Main Backend Process (uvicorn → app/main.py lifespan)"]
        MW["Middleware Stack (outer → inner)<br/>TunnelAuth → CORS → TunnelSecret →<br/>RateLimit → Logging → SecurityHeaders →<br/>RequestID → audit_middleware"]
        Routers["18 REST/WS Routers (108 endpoints)<br/>+ /health, /health/detailed, /snapshots"]
        Services["ServiceRegistry (15 managed services)<br/>+ Road/Preset/Safety/Forensic/Evidence..."]
        RP["ResultProcessor<br/>(dedup, EMA smoothing, wire projection,<br/>safety queue, subscriber pump)"]
        FB["FeedBroadcaster → ConnectionManager<br/>(max 1000 conns, dual HIGH/LOW queue,<br/>RTT-adaptive payload, tunnel rate cap)"]
        FM["FeedManager (Orchestrator)<br/>(FeedRegistry, Watchdog, 5s KPI loop,<br/>InferencePoolManager, sample feeds)"]
    end

    subgraph Workers["Spawned OS Worker Processes (multiprocessing)"]
        Ingest["IngestionWorker ×N (1 per feed)<br/>(cv2 decode → SHM segment → pressure valve<br/>+ snapshot ring + optional VideoWriter)"]
        Infer["InferenceWorker ×2–3 (InferencePoolManager)<br/>(CoreModule per-frame CV/ML pipeline on GPU)"]
        AnWork["AnalyticsWorker<br/>(buffers metrics → 100-row batch flush)"]
        DBW["DatabaseWriter (sole consumer of db_writes)<br/>(circuit breaker, prune thread,<br/>10-min VACUUM INTO DB rotation)"]
    end

    subgraph Bus["IPC Bus (Redis + POSIX Shared Memory)"]
        SHM[("SharedFrameBuffer<br/>shm_free_pool")]
        RedisQ[("Redis Queues & Streams<br/>inference_input:slot_i, central_output,<br/>db_writes, analytics_in/out, feed_cmd_id,<br/>worker_cmd_id, video_writer_queue")]
        RedisPS[("Redis Pub/Sub & Keys<br/>reid:new_identity, reid:update_identity,<br/>kernel:last_processed:feed")]
    end

    subgraph Storage["Persistence Layer"]
        SQLite[("SQLite (vehicle.db)<br/>17 tables + rollups + WAL")]
        FS[("Disk Artifacts<br/>data/snapshots/, recordings/,<br/>roads.json, presets.json, logs/")]
        OptDB[("Optional (disabled in config.yaml)<br/>MongoDB, TimescaleDB")]
    end

    subgraph Ext["External & Sibling Surfaces"]
        Cams["RTSP / CCTV / Video Files"]
        FB_S["Firebase Admin SDK<br/>+ functions/ + dataconnect/"]
        Weather["Open-Meteo / OpenWeatherMap"]
        Kafka["backend/data_ingestion/<br/>(Kafka Producer → Consumer → MongoDB)"]
        V2X["V2X Broadcast Target (optional)"]
    end

    UI --> Proxy
    UI --> GeoProxy
    UI --> Map
    UI --> Charts
    UI <--> WS_C
    WS_C <--> Worker
    UI <--> FB_C
    Proxy --> Tunnel --> MW
    WS_C <--> Tunnel
    MW --> Routers --> Services
    MW --> FB
    Routers --> FB

    Cams --> Ingest
    Ingest <--> SHM
    Ingest --> RedisQ
    RedisQ --> Infer
    Infer <--> SHM
    Infer <--> RedisPS
    Infer --> RedisQ
    RedisQ --> RP
    RedisQ --> AnWork
    RedisQ --> DBW
    RP --> FB
    FM -.->|spawns / supervises| Ingest
    FM -.->|spawns / supervises| Infer
    FM -.->|spawns / supervises| AnWork
    FM -.->|spawns / supervises| DBW

    DBW --> SQLite
    AnWork --> SQLite
    Services --> SQLite
    Services --> FS
    Ingest --> FS
    Services -.-> OptDB
    MW --> FB_S
    Services --> Weather
    Services -.-> V2X
    Kafka -.-> OptDB
```

---

## 2. Per-Frame Computer Vision & Safety Pipeline (`CoreModule` → `ResultProcessor`)

Every video frame traverses two decoupled paths: a **real-time display path** (throttled for tunnel bandwidth) and a **full-cadence safety/analytics/recording path** (`_safety_queue` bounded at 256 so slow analytics never stall WebSockets).

```mermaid
flowchart LR
    subgraph IngestStage["1. IngestionWorker"]
        A1["Decode RTSP/File<br/>(target 5 fps in config.yaml)"] --> A2["Write to SharedFrameBuffer<br/>(pressure valve sheds if SHM low)"]
        A2 --> A3["Push handle → inference_input:slot_i<br/>+ 4-frame snapshot ring"]
    end

    subgraph Kernel["2. InferenceWorker → CoreModule (per frame on GPU)"]
        B1["ROI Polygon Mask<br/>& Exclusion Zones"] --> B2["DetectionEngine<br/>(YOLOv8n / ONNX / TensorRT)"]
        B2 --> B3["Multi-scale Crop Re-scan<br/>(flag: multi_scale=false)"]
        B3 --> B4["Temporal Detection Fusion<br/>(temporal_fusion=true)"]
        B4 --> B5["GlobalMotionEstimator<br/>(camera-motion compensation)"]
        B5 --> B6["TrackingManager (ByteTrack)<br/>+ track_quality & probation"]
        B6 --> B7["Lane Bands (6 bands)<br/>+ 3-frame hysteresis<br/>(CV Hough lane_detection=false)"]
        B7 --> B8["Turning Movements<br/>(trajectory sampler → on expire)"]
        B8 --> B9["Perspective / Ground Transform<br/>(speed km/h, accel m/s², vx/vy)"]
        B9 --> B10["Budget-Gated Global ReID<br/>(ReIDEmbedder → Redis sync)"]
        B10 --> B11["Bounded Plate OCR Pool<br/>(flag: ocr_engine=false;<br/>sharpness + multi-read aggregator)"]
        B11 --> B12["Publish kernel:last_processed<br/>+ db_writes + central_output msgpack"]
    end

    subgraph Post["3. ResultProcessor (Main Process)"]
        C1["Read central_output Stream"] --> C2["EMA Smoothing<br/>(non-smoothed counters excluded)"]
        C2 --> C3["Trim to _WIRE_VEHICLE_KEYS<br/>+ optional geo homography lat/lng"]
        C3 --> C4["Display Path:<br/>FeedBroadcaster → ConnectionManager<br/>→ /ws/{client_id} (msgpack)"]
        C3 --> C5["Safety/Analytics Queue (_safety_queue):<br/>SafetyMonitor, Collision, Headway,<br/>Tailgating, VRU, BehaviorEvents,<br/>CalibrationMonitor, VideoManager pump"]
    end

    A3 --> B1
    B12 --> C1
    C5 --> D1["IncidentManager → SQLite + Snapshot<br/>+ NotificationService + V2XService<br/>+ TrafficSignalService hook"]
```

---

## 3. Redis IPC, Shared Memory & Queue Topology

All cross-process communication runs through Redis-backed queues/streams/pub-sub (`backend/app/utils/redis_client.py` + `distributed_queue.py`) and POSIX shared memory (`shared_frame_buffer.py`):

| Primitive | Type | Producer → Consumer | Purpose |
| :--- | :--- | :--- | :--- |
| `shm_free_pool` | `RedisQueue` | `shared_frame_buffer` ↔ workers | Free shared-memory frame slot recycling |
| `inference_input:slot_{i}` | `RedisStreamQueue` | `ingestion_worker` → `inference_worker` | Frame handles routed by topology snapshot |
| `slot_{i}` | `RedisQueue` | `feed_manager` | Legacy/slot coordination queue |
| `central_output` | `RedisStreamQueue` (`group=output-readers`) | `inference_worker` → `result_processor` | Compact msgpack `{f, i, ts, v, m, bg, ln}` |
| `db_writes` | `RedisQueue` (`DB_QUEUE_MAXSIZE`) | `core_module` / `feed_manager` → `DatabaseWriter` | Sole-consumer batched SQLite writes |
| `analytics_input` / `analytics_output` | `RedisQueue` | `feed_manager` / `result_processor` ↔ `analytics_worker` | Metrics buffering (100-row flush cadence) |
| `feed_cmd_{feed_id}` | `RedisQueue(50)` | `feed_manager` → `ingestion_worker` | Per-feed start/stop/config_version commands |
| `worker_cmd_{worker_id}` | `RedisQueue(100)` | `inference_pool_manager` → `inference_worker` | Pool worker control commands |
| `video_writer_queue` | `RedisQueue` | `feed_manager` → `ingestion_worker` | Video recording frame pipeline |
| `feed_video_{feed_id}` | `RedisQueue` | `feed_manager` | Per-feed video buffer |
| `reid:new_identity` / `reid:update_identity` | Redis Pub/Sub | `GlobalReIDManager` ↔ workers | Cross-worker ReID gallery synchronization |
| `kernel:last_processed:{feed}` | Redis Key | `inference_worker` → `ingestion_worker` | Snapshot provenance frontier (0.25s throttle) |

---

## 4. Security, Auth & Middleware Pipeline (`backend/app/main.py`)

Starlette runs the **last-added middleware outermost**. Inbound requests pass through in this exact order:

```mermaid
flowchart LR
    Req["Inbound Request<br/>(HTTP / WebSocket)"] --> M1["1. TunnelAuthMiddleware<br/>(fail-closed X-Tunnel-Auth / token gate;<br/>blocks before CORS & rate limit)"]
    M1 --> M2["2. CORSMiddleware<br/>(dev: anchored tunnel regex;<br/>prod: explicit allowed_origins only)"]
    M2 --> M3["3. TunnelSecretMiddleware<br/>(promotes X-Tunnel-Password header;<br/>does NOT mutate live query string;<br/>TunnelSecretLogFilter scrubs emit logs)"]
    M3 --> M4["4. RateLimitMiddleware<br/>(default 60/60s;<br/>/analytics 10/60s; /feeds 30/60s)"]
    M4 --> M5["5. LoggingMiddleware"]
    M5 --> M6["6. SecurityHeadersMiddleware"]
    M6 --> M7["7. RequestIDMiddleware<br/>(injects x-request-id + ContextVar)"]
    M7 --> M8["8. audit_middleware<br/>(async POST/PUT/DELETE/PATCH<br/>→ audit_log SQLite; drained on shutdown)"]
    M8 --> M9["Router + Firebase Admin RBAC<br/>(get_current_viewer / active_user / admin)"]
```

- **Global Error Handlers:** `unhandled_exception_handler` (returns `trace_id`, masks internals outside `development`) and `http_exception_handler` both manually inject allowlisted CORS headers because `ExceptionMiddleware` sits inside `CORSMiddleware`.
- **Snapshot Security:** `GET /api/v1/snapshots/{file_path:path}` enforces `is_relative_to(snapshot_root)` against directory traversal.
- **Keepalive & Reload Guards:** Boot-time `_audit_websocket_protocol_keepalive()` warns if uvicorn CLI starts without `--ws-ping-interval null` (which kills tunnelled WS at +40s), and `_audit_uvicorn_reload()` warns if `--reload` is active.
- **Redis Health Gate:** `redis_health_loop()` pings every 5s; after 3 consecutive misses `/health` returns HTTP `503 degraded`.

---

## 5. Complete Backend API Catalog (18 Routers, 108 Endpoints + 4 App Routes)

### Utility & App-Level Routes (`main.py`)
`GET /` · `GET /health` (Redis-gated) · `GET /health/detailed` (DB pool, Redis, MongoDB, GPU/CUDA) · `GET /api/v1/snapshots/{file_path:path}`

### Mounted Routers (`/api/v1/...`)

| Router | Prefix | Count | Endpoints |
| :--- | :--- | :---: | :--- |
| `feeds.py` | `/feeds` | 12 | `GET /`, `POST /`, `POST /start-all`, `POST /stop-all`, `GET /{id}`, `DELETE /{id}`, `PATCH /{id}/config`, `POST /{id}/start`, `POST /{id}/stop`, `POST /{id}/restart`, `GET /{id}/metrics-history`, `GET /{id}/kpis` |
| `analysis.py` | `/analytics` | 31 | `GET /trends`, `POST /detect-anomalies`, `POST /predict-incident-likelihood`, `POST /predictions/location`, `GET /nodes/congestion`, `POST /analyze/average_traffic`, `POST /analyze/pattern`, `POST /analyze/anomaly`, `POST /analyze/time_series`, `POST /analyze/rolling_averages`, `GET /od-matrix`, `GET /od-matrix-roads`, `GET /heatmap-roads`, `GET /movements`, `GET /count-matrix`, `GET /count-matrix.csv`, `GET /corridors.geojson`, `GET /safety/vru`, `GET /safety/vru-network`, `GET /safety/events`, `GET /training/samples`, `GET /travel-times`, `GET /heatmap`, `GET /forecast-vs-actual`, `GET /history/{feed_id}`, `GET /emissions`, `GET /tracks/summaries`, `GET /journeys`, `GET /feeds/health`, `GET /weather/observations`, `GET /incidents/lifecycle` |
| `incidents.py` | `/incidents` | 11 | `GET /`, `POST /`, `PATCH /{id}`, `POST /{id}/acknowledge`, `POST /{id}/resolve`, `GET /search/results` (forensic search), `GET /{id}/evidence`, `GET /{id}/evidence/export`, `GET /{id}/evidence/verify`, `GET /{id}/evidence/release/verify`, `GET /escalations` (bulk) |
| `roads.py` | `/roads` | 9 | `GET /`, `POST /`, `POST /snap`, `GET /assets`, `GET /{id}`, `PATCH /{id}`, `DELETE /{id}`, `GET /{id}/feeds`, `GET /{id}/handoff` |
| `routing.py` | `/routes` | 9 | `POST /personalized`, `POST /optimize`, `POST /history`, `GET /history`, `GET /history/analytics`, `GET /profile`, `POST /suggestions/feedback`, `GET /supported-areas`, `GET /work-zones` |
| `vehicles.py` | `/vehicles` | 8 | `GET /`, `GET /tracks`, `GET /{license_plate}`, `GET /global/list`, `GET /global/{global_id}/history`, `GET /global/{global_id}/gallery`, `GET /plates/check`, `GET /plates/lists` |
| `presets.py` | `/presets` | 6 | `GET /`, `POST /`, `GET /{id}`, `PATCH /{id}`, `DELETE /{id}`, `GET /{id}/feeds` |
| `video.py` | `/video` | 5 | `GET /stream/{stream_id:path}` (MJPEG), `POST /record/start`, `POST /record/stop`, `GET /processed-videos`, `GET /processed-videos/{video_id}/download` |
| `alerts.py` | `/alerts` | 3 | `GET /`, `DELETE /{alert_id}`, `PATCH /{alert_id}/acknowledge` |
| `pavement.py` | `/pavement` | 3 | `POST /analyze`, `GET /reports`, `GET /reports/{name}` |
| `events.py` | `/events` | 2 | `GET /current`, `GET /impacts` |
| `signals.py` | `/signals` | 2 | `GET /`, `POST /{signal_id}/set_phase` |
| `weather.py` | `/weather` | 2 | `GET /current`, `GET /impact` |
| `config.py` | `/config` | 1 | `GET /` |
| `logs.py` | `/logs` | 1 | `GET /` (allow-listed log files only) |
| `webrtc.py` | `/webrtc` | 1 | `POST /offer/{feed_id}` *(backend ready; 0 frontend references)* |
| `ws.py` | `/` | 1 | `WEBSOCKET /ws/{client_id}` (msgpack + JSON, auth + expiry watcher) |
| `ws_monitoring.py` | `/websocket` | 1 | `GET /health` |

---

## 6. Complete Backend Services & Subsystems (51 Services + Core/ML)

### A. Feed Orchestration, Streaming & Runtime Infrastructure
- `services.py` (`ServiceRegistry`) — Dependency-ordered init/shutdown of 15 managed services
- `feed_manager.py`, `feed_registry.py`, `feed_watchdog.py`, `constants.py`, `exceptions.py`
- `inference_pool_manager.py` — GPU worker pool, topology snapshot (`pool_size`, `slot_to_worker`, `quarantined`), quarantine/respawn
- `result_processor.py`, `feed_broadcaster.py`
- `video_processor.py` (`VideoManager`), `video_writer.py`
- `node_manager.py`, `health_service.py`, `camera_health_service.py` (Safety Hub #4)
- `retention.py` (7-day / size caps + rollup before prune), `audit_logger.py`, `notification_service.py`
- `external_api_client.py` (`BaseApiClient`), `constants.py`

### B. Computer Vision, Perception & Identity
- `core/core_module.py`, `core/detection.py`, `core/tracking.py`, `core/transforms.py`, `core/worker_utils.py`, `core/feature_flags.py`
- `temporal_fusion.py` (`#6a`), `motion_comp.py` (`#6b` global motion estimator), `multiscale.py` (`#6c` crop re-scan)
- `reid_manager.py` (`GlobalReIDManager` + Redis pub/sub + startup-only DB warm start) & `ml/reid_model.py`
- `plate_ocr.py` (`PlateTrackAggregator`, sharpness & acceptance gating) + `utils/local_ocr.py`
- `anpr_service.py` (Safety Hub #8 — allow/block plate lists)
- `lane_calibrator.py`, `calibration_monitor.py` (drift detection), `movements.py` (turning-movement classifier)
- `negative_mining.py` (hard-negative sampling loop for model retraining)

### C. Safety Hub & Incident Lifecycle
- `safety_monitor.py` (wrong-way driver w/ min/max px/s + 3-frame confirm, stopped vehicles)
- `collision.py`, `headway.py`, `tailgating.py`, `behavior_events.py` (speeding, illegal parking, lane changes)
- `vru_service.py` (Safety Hub #6 — vulnerable road user conflicts & network)
- `workzone_service.py` (Safety Hub #9)
- `incident_manager.py` (debounce 300s, snapshot cooldown 300s, 6/min cap, `HIGH` severity gate, direction-aware road language)
- `escalation_service.py` (Safety Hub #2 — escalation + ack workflow)
- `evidence_service.py` (Safety Hub #1) & `evidence_integrity.py` (`HmacSigner` signing + export verification)
- `privacy_service.py` (Safety Hub #3 — masking/blur on export)
- `forensic_service.py` (Safety Hub #5 — incident/event search)
- `v2x_service.py` (optional V2X alert broadcast)

### D. Analytics, Mobility, Environment & Roads
- `analytics_service.py` (live metrics, KPIs, predictions, incident creation)
- `analytics_service_pro.py` (`AdvancedAnalyticsService` — OD matrix, road heatmap, planning metrics)
- `road_service.py` (persisted in `data/roads.json` — snap-to-road, handoff, corridor assets)
- `preset_service.py` (persisted in `data/presets.json` — camera matrix presets)
- `traffic_signal_service.py` (signal state & phase control)
- `weather_service.py` (Open-Meteo keyless default / OpenWeatherMap, persisted to `weather_observations`)
- `event_service.py` (local active incidents as events when no external `api_url`)
- `route_optimization_service.py` & `personalized_routing_service.py` *(see feature flag status in Section 9!)*

### E. ML & Specialized Subpackages (`backend/app/ml/`)
- **Traffic ML:** `traffic_predictor.py`, `anomaly_detector.py`, `traffic_analyzer.py` (pandas time-series helpers), `data_cache.py`, `route_optimizer.py`, `preference_learner.py`, `reid_model.py`
- **Proactive Agent (`core/agent_core.py` + `tasks/prediction_scheduler.py`):** Predicts future congestion for `CommonTravelPattern`s and generates `UserSpecificConditionAlert`s *(gated by `prediction_scheduler.enabled: false`)*
- **Pavement Analysis Subpackage (`ml/pavement_analysis/`):**
  - `analyze_pavement.py` → `detection_modules/ml_detector.py` → `analysis_modules/` (`crack_measurement.py`, `pothole_measurement.py`, `rutting_analysis.py`, `pci_calculator.py`) → `utils/` (`camera_calibration.py`, `image_preprocessing.py`) → `reporting/report_generator.py`
  - Also has `backend/models/pavement/pavement_distress_model.py`
- **Training / Model Ops Scripts (`backend/scripts/` + `backend/`):** `export_onnx.py`, `export_tensorrt.py`, `optimize_model.py`, `fine_tune_model.py`, `validate_model.py`, `benchmark_inference.py`, `prepare_for_annotation.py`, `process_hard_negatives.py`, `broadcast_diagnostic.py`, `start_tunnel.sh`, `verify_shm_fix.py`, `verify_tunnel_rest.py`, `verify_launch_lock.py`, `verify_routing.py`, `redeploy_fix_engine_load.sh`

---

## 7. Database Schema & Persistence (17 SQLite Tables)

Active DB: `backend/data/vehicle.db` (SQLite, single `DatabaseWriter` consumer, circuit breaker @ 50 failures, proactive `VACUUM INTO` rotation every 10 min to guard against overlayfs corruption).

| Domain | Tables |
| :--- | :--- |
| **Traffic & Metrics** | `feed_metrics`, `location_metrics`, `metrics_rollups` (15-min pre-prune buckets), `movements`, `feed_health` |
| **Vehicles & ReID** | `identified_vehicles`, `vehicle_tracks`, `track_summaries`, `reid_identities` |
| **Safety & Incidents** | `incidents`, `alerts`, `safety_events` |
| **ML & Forecasting** | `prediction_logs`, `negative_samples` |
| **Environment, Video & Audit** | `weather_observations`, `processed_videos`, `audit_log` |

**Sidecar JSON/File Stores:** `backend/data/roads.json`, `backend/data/presets.json`, `backend/data/snapshots/`, `backend/data/recordings/`, `backend/logs/` (rotating per-subsystem logs).

**Optional/External Stores:** MongoDB (`mongodb.enabled: false`), TimescaleDB (`database.timescaledb.enabled: false`), Kafka pipeline (`backend/data_ingestion/`: `data_producer.py` → `data_consumer.py` → MongoDB, with `check_ingestion_pipeline.py` and dummy CSV/data generators).

---

## 8. Frontend Architecture (`hosting/` — Next.js 16 + React 19)

> **Important correction:** The active frontend is in **`hosting/`**, NOT `frontend/` (which only contains stale `.next`, `node_modules`, and `.env*`). Mapping uses **Leaflet / react-leaflet** (zero CesiumJS files in the repo).

### App Router Pages (`hosting/app/`) — 24 UI Routes + 3 Server Routes

| Group | Routes | Primary Components / Services |
| :--- | :--- | :--- |
| **Command & Live Ops** | `/dashboard`, `/surveillance`, `/dashboard/map`, `/nodes` | `DashboardShell`, `SurveillanceMatrix`, `SurveillanceFeed`, `AddFeedDialog`, `TrafficMap` / `LeafletMap`, `CorridorTopologyView`, `NodeCard`, `feedService`, `presetService`, `roadsService` |
| **Safety & Incidents** | `/incidents`, `/anomalies`, `/signals`, `/recordings` | `IncidentCommandCenter`, `AnomalyItem`, `AnomalyDetailsModal`, `incidentService`, `alertService`, `videoService`, `roadsService` |
| **Analytics & Planning** | `/dashboard/analytics`, `/analytics/explore`, `/dashboard/predictive`, `/dashboard/tracking`, `/dashboard/gallery`, `/history`, `/export` | `FlowAnalysisChart`, `PredictiveFlowChart`, `OriginDestinationMatrix`, `TrafficHeatmap`, `EcoStatsWidget`, `LaneAnalysisWidget`, `AIInsightsPanel`, `SystemHealthMonitor`, `analyticsService`, `exploreService`, `vehicleService` |
| **Routing & Environment** | `/routes`, `/impacts`, `/preferences` | `WeatherEventImpactPanel`, `UserPreferencesPanel`, `routingService`, `environmentService` |
| **System & Auth** | `/`, `/landing`, `/login`, `/signup`, `/unauthorized`, `/logs` | `AuthGuard`, `HeroSection`, `FeaturesSection`, `SolutionsSection`, `RetroModal`, Firebase Auth |
| **Next.js Server Routes** | `/api/v1/[[...path]]`, `/api/geocode`, `/probe` | Dynamic tunnel reverse proxy (re-reads `.env*` on mtime), geocoding, tunnel probe |

### Frontend Communication & State Layer (`hosting/lib/`)
- **13 API Service Clients:** `alertService`, `analyticsService`, `environmentService`, `exploreService`, `feedService`, `geocodeService`, `incidentService`, `presetService`, `roadsService`, `routingService`, `vehicleService`, `videoService`, `wsMonitoringService` (all via `APIClient.ts` + `backendBaseUrl.ts`).
- **Real-time Transport:** `WebSocketClient.ts` + `websocketSingleton.ts` + `WebSocketProvider.tsx` + `feedSubscriptionState.ts` + `useRealtimeUpdates.ts` + `useVideoSocket.ts` + `public/workers/video-worker.js` (`msgpack.min.js`). Fallback: `useMultipartStream.ts` (MJPEG). **WebRTC** exists on the backend only (`0` frontend refs).
- **Auth & Context:** `AuthProvider.tsx`, `UserContext.tsx`, `TokenManager.ts`, `roles.ts`, `RealtimeStateContext.tsx`, `VehicleSelectionContext.tsx`, `firebase/firestore.ts`.
- **Utility Helpers:** `safetyHub.ts`, `corridor.ts`, `coverage.ts`, `geo.ts`, `feedSearch.ts`, `recordingSearch.ts`, `varianceStats.ts`, `errorNotifier.ts`.

### Separate Deploy Surfaces (Repo Root)
- `functions/` — Firebase Cloud Functions (`main.py`, `setDefaultRole.js`)
- `dataconnect/` — Firebase Data Connect GraphQL schema & connector (`schema.gql`, `queries.gql`, `mutations.gql`)
- `firestore.rules`, `database.rules.json`, `storage.rules`, `apphosting.yaml`, `firebase.json`

---

## 9. Feature Flag & Live Status Matrix (Source-Verified)

Not every module in the codebase is turned on in the default runtime configuration. Check `backend/configs/config.yaml` and `backend/configs/features.yaml`:

| Status | Features / Flags |
| :--- | :--- |
| **Enabled (`true`)** | `auto_start_processing`, `post_startup_processing`, `redis`, `vehicle_detection`, `detection_postprocess`, `lane_bands`, `temporal_fusion`, `tracking.quality`, `vru_analysis`, `tailgating`, `behavior_events`, `collision_detection`, `headway`, `turning_movements`, `evidence`, `escalation`, `privacy`, `camera_health`, `forensic`, `work_zones`, `retention`, `v2x`, `weather_service`, `event_service`, `ingestion.shared_memory_ipc` |
| **Disabled (`false`) in `config.yaml`** | `prediction_scheduler`, `anomaly_detection`, `ocr_engine`, `anpr`, `negative_mining`, `multi_scale`, `lane_detection` (CV Hough), `inference.motion_skip`, `analytics_service.node_congestion_broadcast`, `video_output`, `file_watcher`, `mongodb`, `database.timescaledb` |
| **Disabled (`false`) in `features.yaml`** | `route_optimization`, `personalized_routing`, `advanced_analytics` |
| **Backend-only / No UI Wiring (intentional API surface)** | **WebRTC:** `POST /api/v1/webrtc/offer/{feed_id}` (0 references in `hosting/`; live frames go over WS). **Pavement:** `pavement.py` 3 routes (`POST /analyze`, `GET /reports`, `GET /reports/{name}`; no dedicated page in `hosting/app/`). **Planning/datamart exports (analysis.py):** `GET /heatmap-roads`, `GET /count-matrix`, `GET /count-matrix.csv`, `GET /corridors.geojson`, `GET /journeys`, `GET /training/samples` (planner/TMAS/ML-labeling consumers; documented in `IMPROVEMENTS.md`, no in-app page). **Ops/bulk feeds:** `POST /feeds/start-all`, `POST /feeds/stop-all`, `GET /feeds/{id}/metrics-history` (admin/script surface; the sparkline queued behind `/metrics-history` was never built — dashboard charts read `/analytics/*`). **Cross-camera handoff:** `GET /roads/{id}/handoff` (the same `app/utils/handoff.py` logic feeds live incident notifications via `incident_manager`, so the route is a client-facing read of an active feature). **Routing feedback:** `POST /routes/suggestions/feedback` (backend persistence + test only; proactive-suggestion UI absent). Triaged 2026-12-24: each kept as a documented consumer-facing endpoint; the only unwired route that turned out broken (`GET /feeds/sample-feed-data` referenced the removed `_sample_feed_id` attribute) was deleted. |
| **Legacy / Separate Subsystems** | `backend/data_ingestion/` (Kafka → MongoDB), `frontend/` (only `.next` + `node_modules` + `.env*` remain) |
| **Known Coupling Notes (`ARCHITECTURE.md`)** | Feed↔Pool, Kernel↔Gallery, Identity↔Persistence, and Incidents↔Persistence have documented coupling; partial decoupling landed 2026-12-04 (snapshot frontier key, topology snapshot, monotonic `config_version`, startup-only ReID warm start). |
