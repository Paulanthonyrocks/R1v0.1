from typing import Dict, Any, List, Optional, Tuple
import asyncio
import logging
import time
import queue
import msgpack
from concurrent.futures import ThreadPoolExecutor
from app.services.constants import FeedManagerConstants
from app.models.feeds import FeedOperationalStatusEnum
from app.models.websocket import WebSocketMessageTypeEnum

logger = logging.getLogger("app.services.result_processor")

# Fields the frontend actually renders from each vehicle on a video frame
# (see hosting/lib/useVideoSocket.ts drawBoundingBoxes). Everything else in
# serialize_tracked_vehicles (embedding, ground_coordinates, vx/vy, lane,
# confidence, class_id) is only used server-side (recording, DB) and
# was being re-sent on every frame -- an embedding alone is ~1-2KB/vehicle, so
# 47 vehicles added ~50-90KB of pure waste per frame, which is what forced the
# ~2fps over a tunnel. Trim at the wire boundary; the full record is still
# available to the opt-in subscriber pump via the `vehicles` arg. `status`
# (active/predicting/tentative) is kept because the frontend colors holds/predicts
# differently from confirmed detections (the "ghost box" disambiguation).
_WIRE_VEHICLE_KEYS = (
    "vehicle_id", "global_vehicle_id", "bbox", "speed",
    "license_plate", "class_name", "is_wrong_way", "is_stopped", "status",
    "latitude", "longitude",
)

def _to_native(o: Any) -> Any:
    """Recursively convert numpy scalars / arrays / nested containers to native
    Python types so msgpack.packb can always serialize the payload.

    The earlier converters only recursed into ``dict`` and ``list``; a structure
    like a bbox stored as ``[(np.float32, np.float32), ...]`` (a list of numpy
    scalars / tuples) slipped through and raised ``TypeError: can not serialize
    'numpy.float32' object`` at packb time, dropping the entire frame broadcast.
    This recurses into lists AND tuples, converting every numpy value it finds.
    """
    import numpy as np
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, dict):
        return {k: _to_native(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_to_native(v) for v in o]
    return o


def _convert_metrics(metrics: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Convert numpy types in metrics dict to native Python types for msgpack."""
    if not metrics:
        return {}
    return {k: _to_native(v) for k, v in metrics.items()}


def _wire_vehicles(
    vehicles: Optional[List[Dict[str, Any]]],
    geo_homography: Optional[list] = None,
) -> List[Dict[str, Any]]:
    """
    Project each vehicle down to the subset the frontend renders on a frame.

    When the feed has a geo homography (config `geo_calibration`, see
    app/utils/geo_calibration.py), each vehicle's bbox bottom-center is
    projected to WGS84 and sent as `latitude`/`longitude` so the map page can
    place live units in geo space. Costs one 3x3 multiply per vehicle per
    frame; None homography = zero work, keys stay absent.
    """
    if not vehicles:
        return []
    from app.utils.geo_calibration import bbox_to_geo

    out = []
    for v in vehicles:
        d = {k: _to_native(v.get(k)) for k in _WIRE_VEHICLE_KEYS if k not in ("latitude", "longitude")}
        if geo_homography is not None:
            geo = bbox_to_geo(geo_homography, v.get("bbox"))
            if geo is not None:
                d["latitude"], d["longitude"] = geo
        out.append(d)
    return out


def _deep_copy_for_ema(obj: Any) -> Any:
    """Structural copy of metrics values suitable for EMA accumulation.

    The previous shallow ``metrics.copy()`` aliased nested dicts (lane_occupancy,
    queue_lengths) between ``ema_metrics`` and the live ``metrics`` arg, so any
    in-place mutation on the EMA side would have corrupted the producer's frame.
    Copy scalars as-is, dicts recursively (one level is enough for the current
    metric shapes; nested-dict metrics are not produced), lists/tuples by value,
    everything else via _to_native so numpy scalars don't leak into later code.
    """
    if isinstance(obj, dict):
        return {k: _deep_copy_for_ema(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_deep_copy_for_ema(v) for v in obj]
    return _to_native(obj)


# Metrics keys that are counters / identity values, not rate-like signals.
# EMA-smoothing a monotonic counter (or an instantaneous headcount) makes the
# broadcast value lag reality forever -- e.g. total_vehicles_cumulative only
# ever asymptotes toward the true total and never catches up (~63% under-report
# after 300 detect-frames, see audit finding #1). These keys must carry the
# LATEST observed value instead of an EMA.
_NON_SMOOTHED_METRIC_KEYS = frozenset({
    # WorkerMetrics ops keys (audit 2026-08-23): combined_metrics merges
    # WorkerMetrics.to_dict(), and every key below is monotonic or already a
    # rolling window — EMA at alpha=1/window_seconds made them lag ~30s behind
    # truth in latest_metrics and the per-frame m payload.
    "frames_processed",           # monotonic counter
    "frames_dropped",             # monotonic counter
    "drops_shm_recycled",         # monotonic counter (drop-cause split, Sep-09)
    "drops_output_full",          # monotonic counter (drop-cause split, Sep-09)
    "drops_other",                # monotonic counter (drop-cause split, Sep-09)
    "reads_skipped",             # monotonic counter (backpressure shed reads, Dec-03)
    "errors",                     # monotonic counter
    "shm_leaks",                  # monotonic counter
    "uptime_seconds",             # monotonically increasing
    "fps",                        # already a rolling window (mark_frame)
    "lifetime_fps",               # cumulative average — never smooth an average
    "total_vehicles",             # instantaneous active headcount (snapshot, not a rate)
    "total_vehicles_cumulative",  # monotonic ever-seen count (must never be smoothed)
    "vehicles_per_lane",          # per-lane integer counts
    "vehicle_type_counts",        # per-type integer counts
    "high_density_lanes",         # list of lane ids
    # Speed/congestion calibration signals: these are None when the camera is
    # uncalibrated. Smoothing a null against a previously numeric value would
    # average "unknown" with "known" and produce a misleading in-between number,
    # so always take the latest value verbatim.
    "average_speed_kmh",
    "session_average_speed_kmh",
    "speed_uncalibrated",
    "congestion_uncalibrated",
    # Recent-window aggregates (TrafficMonitor already averages over the
    # configured window); EMA-ing an aggregate would lag it a second time.
    "recent_average_speed_kmh",
    "recent_average_congestion_score",
})


def _ema_merge(prev: Any, new: Any, alpha: float) -> Any:
    """EMA-merge a single metrics field across frames.

    - dict + dict: per-key EMA (so lane_occupancy[{lane_id}] smooths each lane
      independently — the missing case that previously froze the Lane Metrics
      widget on its first-frame dict).
    - scalar + scalar: classic EMA, matches the original behaviour.
    - mismatched types (e.g. dict -> scalar from a degenerate producer):
      fall back to ``new`` so a malformed first frame can't poison subsequent
      averages.
    - lists / objects without a numeric type: replace atomically (no
      meaningful EMA over heterogeneous lists).
    """
    if isinstance(prev, dict) and isinstance(new, dict):
        merged = {}
        for k, v in new.items():
            merged[k] = _ema_merge(prev.get(k), v, alpha)
        # Carry over keys that disappeared in the new frame so the EMA isn't
        # reset every time a lane briefly goes empty.
        for k, v in prev.items():
            if k not in merged:
                merged[k] = v
        return merged
    if isinstance(prev, bool) or isinstance(new, bool):
        return new
    if isinstance(prev, (int, float)) and isinstance(new, (int, float)):
        return (1 - alpha) * prev + alpha * new
    return _deep_copy_for_ema(new) if new is not None else prev


class ResultProcessor:
    """
    Handles the reading and processing of inference results from the central queue.
    Decouples the data pipeline (dedup, KPI updates) from feed orchestration.
    Under Option A the frame bytes are copied out in the inference worker, so this
    processor consumes copied bytes and never touches shared memory.
    """
    def __init__(self, 
                 central_output_queue: Any, 
                 frame_buffer: Any = None, 
                 executor: ThreadPoolExecutor = None, 
                 config: Dict[str, Any] = None,
                 registry: Any = None,
                 broadcaster: Any = None,
                 analytics_input_queue: Any = None):
        self._central_output_queue = central_output_queue
        self._executor = executor
        self.config = config
        self.registry = registry
        self.broadcaster = broadcaster
        self._analytics_input_queue = analytics_input_queue
        self._stop_flag = False
        # Dedicated queue + consumer task for safety/analytics/recording
        # (C2/C3): the broadcast loop only ENQUEUES, so a slow analytics hook
        # or recording pump can never stall WebSocket frame delivery.
        self._safety_queue: Optional[asyncio.Queue] = None
        self._safety_task: Optional[asyncio.Task] = None
        self._safety_drops = 0
        # Optional hook for in-process subscribers; assigned via set_subscriber_pump.
        self._subscriber_pump: Optional[Any] = None
        # Throttled feed-status re-broadcast so the frontend's
        # ``latest_metrics`` (which carries lane_occupancy / queue_lengths for
        # the Lane Metrics widget) is actually delivered. Previously
        # latest_metrics only rode the STARTING->RUNNING FEED_STATUS_UPDATE,
        # which fires BEFORE _process_frame_data populates entry["latest_metrics"]
        # -- so the panel received None and never refreshed (see audit note on
        # the status-transition broadcast below). We re-push a lightweight
        # status update on a fixed cadence once metrics exist.
        self._feed_last_status_broadcast: Dict[str, float] = {}
        # 1s throttle for metrics_history appends (see _process_frame_data)
        self._last_hist_append: Dict[str, float] = {}
        self._status_broadcast_interval: float = float(
            config.get("feed_status_broadcast_interval", 1.0) if config else 1.0
        )
        # Optional hook for analytics ingestion (safety/incidents/history);
        # assigned via set_analytics_hook. Invoked once per deduped frame with
        # (feed_id, metrics, vehicles). Without it, SafetyMonitor and per-frame
        # metric history are inert (audit C1).
        self._analytics_hook: Optional[Any] = None
        # Option A: the inference worker copies frame bytes out of shared memory
        # and forwards them directly, so the result processor consumes bytes and
        # never touches shared memory. ``frame_buffer`` is accepted for
        # call-site compatibility but is no longer used here.

    def stop(self):
        self._stop_flag = True

    def set_broadcaster(self, broadcaster: Any):
        """Updates the broadcaster instance used for streaming updates."""
        self.broadcaster = broadcaster
        logger.info("ResultProcessor broadcaster updated.")

    def set_subscriber_pump(self, pump_callable):
        """
        Wire the in-process subscriber pump.

        The callable is FeedManager.deliver_to_subscribers; it is invoked
        once per processed frame (via _route_safety_and_analytics, outside the
        display-FPS dedup gate) so internal consumers (e.g. the recording
        VideoProcessor) see every frame, not just the display-latest one.
        Passing None disables the pump.
        """
        self._subscriber_pump = pump_callable
        logger.info("ResultProcessor subscriber pump updated.")

    def set_analytics_hook(self, hook_callable):
        """
        Wire the analytics ingestion hook.

        The callable is invoked once per deduped frame as
        ``await hook(feed_id, metrics, vehicles)``. It routes tracked-vehicle
        data into AnalyticsService (SafetyMonitor wrong-way/stopped detection,
        incident creation, and per-frame metric history for the predictor).
        Passing None disables analytics ingestion.
        """
        self._analytics_hook = hook_callable
        logger.info("ResultProcessor analytics hook updated.")

    def _process_single_result(self, item):
        """CPU-bound processing of a single result item.

        Option A: the inference worker copies the decoded frame bytes out of
        shared memory and forwards them directly, so ``item[2]`` is already the
        frame bytes -- no SHM read or release happens here. This removes the
        ~14% read-failure race entirely (a segment could previously be recycled
        under this async reader).
        """
        if not item or not isinstance(item, (tuple, list)) or len(item) < 3:
            logger.error(f"Invalid result item format: {item}")
            return None

        frame_bytes = item[2]
        feed_id = None
        frame_idx = None
        metrics = None
        vehicles = None
        extra = None

        try:
            feed_id, frame_idx, _, metrics, vehicles, extra = item
            logger.debug(f"[RESULT_PROC] Processing item: feed={feed_id}, frame_idx={frame_idx}, bytes_size={len(frame_bytes) if frame_bytes else 0}")
            if not frame_bytes:
                logger.warning(f"[RESULT_PROC] Empty frame bytes: feed={feed_id}, frame_idx={frame_idx}")
                return None
            dims = None  # bytes are self-describing; result processor forwards them verbatim
            logger.debug(f"[RESULT_PROC] Frame bytes ready: feed={feed_id}, frame_idx={frame_idx}, bytes_size={len(frame_bytes) if frame_bytes else 0}")
        except Exception as e:
            logger.error(f"Error unpacking result item for {feed_id}: {e}")
            return None

        # Adaptive streaming: produce a smaller background JPEG to ship over the
        # wire when enabled. This runs inside the executor (CPU-bound, off the
        # event loop) so it never stalls frame delivery. The full-res
        # ``frame_bytes`` is preserved downstream for the recording pump; only
        # the WebSocket payload uses the downscaled copy. Detect/lane gating is
        # intentionally NOT applied here -- every frame gets the small bg so
        # tunnel-bound clients see a consistent bitrate instead of alternating
        # full/low res.
        if extra is None:
            extra = {}
        if self.config.get("video_processing", {}).get("adaptive_streaming", False):
            try:
                import cv2
                import numpy as np
                stream_res = tuple(self.config.get("video_output", {}).get("stream_resolution", (320, 240)))
                bg_scale = float(self.config.get("video_processing", {}).get("roi_scale", 0.5))
                jpeg_quality = int(self.config.get("video_processing", {}).get("adaptive_jpeg_quality", 70))
                arr = np.frombuffer(frame_bytes, dtype=np.uint8)
                dec = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if dec is not None:
                    small = cv2.resize(dec, (0, 0), fx=bg_scale, fy=bg_scale)
                    ok, buf = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_quality])
                    if ok:
                        extra["bg"] = buf.tobytes()
            except Exception as e:
                logger.debug(f"[RESULT_PROC] adaptive bg encode skipped for {feed_id}: {e}")

        # Return frame data -- broadcast happens downstream
        return feed_id, frame_idx, frame_bytes, metrics, vehicles, extra

    async def process_results_loop(self, handle_periodic_tasks_callback):
        """
        Main loop for processing results.
        Calls handle_periodic_tasks_callback when the queue is empty.
        """
        logger.info("Result processor loop started.")
        self._safety_queue = asyncio.Queue(
            maxsize=int(self.config.get("feed_manager", {}).get("safety_queue_maxsize", 256)) if self.config else 256
        )
        self._safety_task = asyncio.create_task(self._safety_consumer())
        last_heartbeat = time.time()
        _feed_last_processed_ts: Dict[str, float] = {}
        last_shm_stats_log = time.time()

        while not self._stop_flag:
            try:
                now_loop = time.time()
                if now_loop - last_heartbeat > 10.0:
                    logger.debug("Result processor heartbeat: loop is active")
                    last_heartbeat = now_loop
                
                # Log queue depth periodically (SHM pool stats are owned by the
                # frame-buffer owner process; the result processor only consumes
                # copied bytes now, so it no longer tracks SHM read failures).
                if now_loop - last_shm_stats_log > 60.0:
                    logger.info(f"[RESULT_PROC-STATS] processed_items accumulated; queue depth ok")
                    last_shm_stats_log = now_loop

                items_buffer = []
                try:
                    for _ in range(FeedManagerConstants.RESULT_BATCH_SIZE):
                        res = self._central_output_queue.get(block=False)
                        if isinstance(res, tuple) and len(res) == 2:
                            msg_id, item = res
                            items_buffer.append((msg_id, item))
                            # ACK immediately to prevent re-delivery storm.
                            # DESIGN TRADE-OFF: We ACK before SHM read because in a real-time video pipeline,
                            # a failed SHM read means the frame is already stale. It is better to drop
                            # the frame and move to the next one than to let Redis redeliver it,
                            # which would introduce latency and potentially cause a backlog.
                            if msg_id:
                                try:
                                    self._central_output_queue.ack(msg_id)
                                except Exception as e:
                                    logger.error(f"Failed to ack message {msg_id}: {e}")
                        else:
                            # Not a (msg_id, item) pair: no id to ack, but keep the
                            # item. (Previously this read a stale msg_id from the
                            # previous iteration -- double-acking it and dropping
                            # the item -- or raised UnboundLocalError on the first
                            # iteration, losing the whole batch to the outer except.)
                            items_buffer.append((None, res))
                except queue.Empty:
                    pass

                if not items_buffer:
                    await asyncio.sleep(FeedManagerConstants.RESULT_READER_IDLE_SLEEP)
                    await handle_periodic_tasks_callback()
                    continue

                # With adaptive_streaming off, _process_single_result is a pure
                # unpack -- run it inline and skip the executor round-trip per
                # item (the gather below only pays off when it re-encodes a
                # downscaled bg JPEG per frame).
                if self.config.get("video_processing", {}).get("adaptive_streaming", False):
                    processed_items = await asyncio.gather(*[
                        asyncio.get_running_loop().run_in_executor(
                            self._executor,
                            self._process_single_result,
                            item,
                        )
                        for msg_id, item in items_buffer
                    ])
                else:
                    processed_items = [self._process_single_result(item) for _, item in items_buffer]

                # Safety/analytics/recording must see EVERY processed frame, not
                # just the display-latest one (C2/C3): display dedup below gates
                # only the WebSocket broadcast; metrics-to-DB, the safety/
                # incident hook, and the recording pump run per frame so display
                # throttling can never drop an anomaly or a recorded frame
                # (inference_worker cooldown-gates anomaly emission, so this is
                # cheap in steady state).
                for result in processed_items:
                    if result is None:
                        continue
                    _fid, _fidx, _fb, _m, _v, _ex = result
                    # Enqueue, never await: a slow analytics hook / recording
                    # pump must not stall WebSocket frame delivery (C2/C3).
                    # The dedicated consumer task preserves FIFO order.
                    try:
                        self._safety_queue.put_nowait((_fid, _fidx, _fb, _m, _v, _ex))
                    except asyncio.QueueFull:
                        try:
                            self._safety_queue.get_nowait()  # drop oldest
                            self._safety_queue.put_nowait((_fid, _fidx, _fb, _m, _v, _ex))
                            self._safety_drops += 1
                            if self._safety_drops % 100 == 0:
                                logger.warning(
                                    f"[RESULT_PROC] safety/recording queue full; "
                                    f"dropped {self._safety_drops} oldest frames"
                                )
                        except Exception:
                            pass

                # Dedup logic
                latest_per_feed: Dict[str, int] = {}
                for i, result in enumerate(processed_items):
                    if result is None:
                        continue
                    latest_per_feed[result[0]] = i

                latest_indices = set(latest_per_feed.values())

                # Prune dedup
                active_feeds = self.registry.process_registry.keys()
                for fid in list(_feed_last_processed_ts.keys()):
                    if fid not in active_feeds:
                        del _feed_last_processed_ts[fid]

                for i, result in enumerate(processed_items):
                    if result is None or i not in latest_indices:
                        continue

                    feed_id, frame_idx, frame_bytes, metrics, vehicles, extra = result

                    now_dedup = time.time()
                    target_fps_dedup = self.config.get("video_output", {}).get("fps", 10)
                    dedup_window = 1.0 / target_fps_dedup
                    if now_dedup - _feed_last_processed_ts.get(feed_id, 0.0) < dedup_window:
                        continue
                    _feed_last_processed_ts[feed_id] = now_dedup

                    # Registry check
                    entry = self.registry.get_entry(feed_id)
                    if not entry:
                        continue

                    # Handle status transition
                    if entry["status"] == FeedOperationalStatusEnum.STARTING:
                        entry["status"] = FeedOperationalStatusEnum.RUNNING
                        
                        # Construct FeedStatusData to avoid passing None to the broadcaster
                        from app.models.feeds import FeedStatusData, FeedConfigInfo
                        status_data = FeedStatusData(
                            feed_id=feed_id,
                            config=entry.get("config_info") or FeedConfigInfo(
                                name="Unknown", source_type="unknown", source_identifier=entry["source"]
                            ),
                            source=entry["source"],
                            status=entry["status"],
                            current_fps=entry["timer"].get_fps("loop_total") if entry.get("timer") else None,
                            last_error=entry.get("error_message"),
                            latest_metrics=entry.get("latest_metrics"),
                        )
                        if self.broadcaster:
                            await self.broadcaster.broadcast_feed_update(status_data)
                        else:
                            logger.warning(f"Broadcaster is None; skipping feed update for {feed_id}")

                    # Process metrics and vehicles (delegated to FeedManager or specialized service)
                    # To keep it surgical, I'll leave the complex metrics logic in FeedManager 
                    # and call a callback.
                    await self._process_frame_data(feed_id, frame_idx, frame_bytes, metrics, vehicles, extra)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in result processor loop: {e}", exc_info=True)
                await asyncio.sleep(1.0)

        # Drain remaining safety/recording frames, then stop the consumer.
        if self._safety_queue is not None:
            while True:
                try:
                    item = self._safety_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                try:
                    await self._route_safety_and_analytics(*item)
                except Exception:
                    pass
        if self._safety_task is not None:
            self._safety_task.cancel()
            try:
                await self._safety_task
            except (asyncio.CancelledError, Exception):
                pass

    async def _safety_consumer(self):
        """Dedicated consumer for the safety/analytics/recording queue.

        Decouples FR_rp.4 (safety hook, DB metrics, recording pump) from
        FR_rp.3 (WS broadcast): the broadcast loop only enqueues, so a slow
        hook can never stall frame delivery. FIFO order per feed preserved.
        """
        while not self._stop_flag:
            q = self._safety_queue
            if q is None:
                return
            try:
                item = await asyncio.wait_for(q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            try:
                await self._route_safety_and_analytics(*item)
            except Exception as e:
                logger.error(f"Error in safety/analytics consumer: {e}", exc_info=True)

    def _backfill_geo_coords(self, feed_id: str, metrics: Optional[Dict[str, Any]]) -> None:
        """Backfill latitude/longitude onto a per-frame metrics dict from the
        feed's registry entry.

        The inference worker does not embed lat/long into per-frame metrics;
        the FeedManager registry stores them on the feed's FeedConfigInfo
        (config.yaml sample_feeds / the add-feed API). AnalyticsService.
        process_feed_metrics reads metrics["latitude"/"longitude"] to key the
        TrafficDataCache, so a dict without them is rejected wholesale --
        Dec-3 run: 2,708 "missing latitude or longitude" warnings and a
        near-empty TrafficDataCache.

        CRITICAL ORDERING (the bug that audit found): this backfill used to
        live ONLY in _process_frame_data, which runs solely for the DISPLAY
        dedup-latest frame per feed per 1/video_output.fps window. The
        analytics hook, however, fires per frame from
        _route_safety_and_analytics on the safety queue -- so every
        NON-deduped frame in a burst reached AnalyticsService with no
        coordinates (Feed_2, the burstiest feed, had 91% of the rejections).
        Both paths therefore call this helper; it is idempotent (only fills
        keys that are None) so calling it twice on a shared dict is a no-op,
        and a feed that legitimately supplies its own coords is never
        overwritten.
        """
        if not metrics:
            return
        entry = self.registry.get_entry(feed_id) if self.registry else None
        if not entry:
            return
        cfg = entry.get("config_info")
        if cfg is None:
            return
        lat = getattr(cfg, "latitude", None)
        lon = getattr(cfg, "longitude", None)
        if lat is not None and lon is not None:
            if metrics.get("latitude") is None:
                metrics["latitude"] = lat
            if metrics.get("longitude") is None:
                metrics["longitude"] = lon

    async def _route_safety_and_analytics(self, feed_id, frame_idx, frame_bytes, metrics, vehicles, extra):
        """DB metrics queue + safety/incident hook + recording pump for ONE
        processed frame.

        Runs for every frame, independent of display-FPS dedup (C2/C3): the
        WebSocket broadcast may drop frames, safety events, DB metrics and
        recording may not. (Formerly the hook and pump lived inline in
        _process_frame_data, which the dedup gate could skip entirely.)
        """
        # Geo backfill BEFORE any consumer reads the dict: the analytics
        # worker queue, the analytics hook (TrafficDataCache / incident
        # locations) and the recording pump all key off lat/long.
        self._backfill_geo_coords(feed_id, metrics)
        # Forward to analytics worker for DB persistence of feed_metrics
        if self._analytics_input_queue and metrics:
            try:
                # Format expected by analytics_worker: (feed_id, frame_idx, timestamp, vehicles, lanes, lines, feed_metrics, extra)
                lanes = extra.get("ln", {}).get("lines", []) if extra else []
                bounds = extra.get("ln", {}).get("bounds", []) if extra else []
                self._analytics_input_queue.put_nowait((
                    feed_id,
                    frame_idx,
                    time.time(),
                    vehicles,
                    lanes,
                    bounds,
                    metrics,
                    extra or {}
                ))
            except Exception as e:
                logger.debug(f"Analytics input queue full, dropping frame for {feed_id}: {e}")
        # Route into analytics (SafetyMonitor, incidents, metric history).
        if self._analytics_hook is not None:
            try:
                await self._analytics_hook(feed_id, metrics, vehicles)
            except Exception as e:
                logger.debug(f"Analytics hook error for {feed_id}: {e}")
        # Pump a copy into in-process subscribers (recording, etc.). Per frame,
        # NOT display-gated: a recording must not lose frames the WebSocket
        # legitimately drops. Opt-in no-op when nothing has subscribed.
        if self._subscriber_pump is not None and frame_bytes:
            try:
                await self._subscriber_pump(
                    feed_id=feed_id,
                    frame_idx=frame_idx,
                    frame_bytes=frame_bytes,
                    metrics=metrics,
                    vehicles=vehicles,
                )
            except Exception as e:
                logger.debug(f"Subscriber pump error for {feed_id}: {e}")

    async def _process_frame_data(self, feed_id, frame_idx, frame_bytes, metrics, vehicles, extra):
        """
        Updates metrics and broadcasts the frame to subscribers using Msgpack for binary efficiency.
        """
        try:
            logger.debug(f"[RESULT_PROC] Processing frame data: feed={feed_id}, frame_idx={frame_idx}, frame_bytes_size={len(frame_bytes) if frame_bytes else 0}")

            # 0. Resolve feed geo-coordinates (see _backfill_geo_coords for
            # why this must ALSO run on the per-frame path). Idempotent, so
            # the safety-queue path having already run it is fine.
            self._backfill_geo_coords(feed_id, metrics)
            entry = self.registry.get_entry(feed_id)
            
            # 1. Update registry metrics with Exponential Moving Average (EMA) to smooth spikes.
            # The previous shape only smoothed scalars (isinstance(int,float)) and used a
            # shallow .copy() — so dict-shaped metrics like lane_occupancy (Dict[int,float])
            # and queue_lengths were frozen at their first-frame value forever, and the
            # throttled re-broadcast below re-sent the same stale dict every second. From
            # the frontend's POV (RealtimeStateContext JSON.stringify dedup), the panel
            # either showed first-frame values or never appeared to update.
            #
            # The recursive merge below treats dicts as per-key EMA containers (so each
            # lane_id inside lane_occupancy is smoothed independently), leaves lists and
            # scalars untouched beyond their existing EMA path, and deep-copies on the
            # initial assignment so mutating ema[k] never mutates the live metrics dict.
            if entry and metrics:
                alpha = 1.0 / self.config.get("metrics_averaging_window_seconds", 300)

                if "ema_metrics" not in entry or entry["ema_metrics"] is None:
                    entry["ema_metrics"] = _deep_copy_for_ema(metrics)
                else:
                    ema = entry["ema_metrics"]
                    for k, v in metrics.items():
                        # Counters / identity values bypass EMA and take the
                        # latest value (audit finding #1): smoothing a monotonic
                        # or snapshot count distorts the broadcast KPI forever.
                        if k in _NON_SMOOTHED_METRIC_KEYS:
                            ema[k] = _deep_copy_for_ema(v)
                        else:
                            ema[k] = _ema_merge(ema.get(k), v, alpha)

                entry["latest_metrics"] = _deep_copy_for_ema(entry["ema_metrics"])

                # AUDIT dead-wiring #3 (2026-08-24): populate the per-feed
                # metrics_history deque (created in feed_manager/registry but
                # never written). Append a compact snapshot on the same cadence
                # as the status re-broadcast so history resolution matches what
                # the UI polls; deque maxlen bounds memory.
                history = entry.get("metrics_history")
                if history is not None and time.time() - self._last_hist_append.get(feed_id, 0.0) >= 1.0:
                    self._last_hist_append[feed_id] = time.time()
                    history.append({
                        "ts": time.time(),
                        "avg_speed_kmh": entry["latest_metrics"].get("average_speed_kmh"),
                        "congestion": entry["latest_metrics"].get("congestion_score"),
                        "total_vehicles": entry["latest_metrics"].get("total_vehicles"),
                    })

            # 1b. Re-push a lightweight FEED_STATUS_UPDATE on a fixed cadence so
            # the frontend's ``feeds[*].latest_metrics`` actually carries the
            # freshly-computed metrics (lane_occupancy / queue_lengths for the
            # Lane Metrics widget, per-frame KPIs, etc.). The only other status
            # update is the STARTING->RUNNING transition, which fires BEFORE
            # this block populates entry["latest_metrics"], so without this the
            # widget renders "AWAITING TRAFFIC FLOW..." forever. Throttled by
            # _status_broadcast_interval to avoid a status msg per frame.
            if self.broadcaster and entry.get("status") == FeedOperationalStatusEnum.RUNNING:
                now_b = time.time()
                last_b = self._feed_last_status_broadcast.get(feed_id, 0.0)
                if now_b - last_b >= self._status_broadcast_interval:
                    self._feed_last_status_broadcast[feed_id] = now_b
                    try:
                        from app.models.feeds import FeedStatusData, FeedConfigInfo
                        status_data = FeedStatusData(
                            feed_id=feed_id,
                            config=entry.get("config_info") or FeedConfigInfo(
                                name="Unknown", source_type="unknown", source_identifier=entry["source"]
                            ),
                            source=entry["source"],
                            status=entry["status"],
                            current_fps=entry["timer"].get_fps("loop_total") if entry.get("timer") else None,
                            last_error=entry.get("error_message"),
                            latest_metrics=entry.get("latest_metrics"),
                        )
                        await self.broadcaster.broadcast_feed_update(status_data)
                    except Exception as e:
                        logger.debug(f"[RESULT_PROC] status re-broadcast failed for {feed_id}: {e}")

            # 3. Serialize as Msgpack to match frontend expectations
            # Compact keys: t=type, f=feed_id, i=frame_index, ts=timestamp, v=vehicles, m=metrics, bg=background
            # When adaptive streaming is on, ``extra`` carries a downscaled ``bg``
            # JPEG. We pack TWO payloads -- full-res (crisp, for low-RTT links)
            # and small (bandwidth-light, for high-RTT tunnels) -- and let the
            # broadcaster pick per client by tracked RTT. Both share the same
            # vehicle/metrics payload; only the background JPEG differs, so the
            # frontend (which reads bg/v/m/t) handles either transparently.
            adaptive = bool(self.config.get("video_processing", {}).get("adaptive_streaming", False))
            small_bg = extra.get("bg") if (extra and isinstance(extra, dict)) else None
            lanes_payload = extra.get("ln") if (extra and isinstance(extra, dict)) else None

            # Geo projection for the map page: pull this feed's pixel->lat/lng
            # homography off the registry entry (rebuilt on geo_calibration
            # config updates by FeedManager.update_feed_config).
            geo_H = None
            try:
                entry = self.registry.process_registry.get(feed_id) if self.registry else None
                if entry:
                    geo_H = entry.get("geo_homography")
            except Exception:
                geo_H = None

            compact_full = {
                "t": WebSocketMessageTypeEnum.VIDEO_FRAME.value,
                "f": feed_id,
                "i": frame_idx,
                # Propagate the frame's capture timestamp (injected by the
                # inference worker into extra["ts"]) so the frontend sees
                # end-to-end latency; fall back to broadcast wall-clock.
                "ts": ((extra.get("ts") if isinstance(extra, dict) else None) or time.time()) * 1000,
                "v": _wire_vehicles(vehicles, geo_H),
                "m": _convert_metrics(metrics),
                "bg": frame_bytes,  # full-res; recording pump also uses this
                "ln": lanes_payload,  # normalized lane lines/bounds for lane-flow overlay
            }
            full_data = msgpack.packb(compact_full, use_bin_type=True, default=_to_native)

            if adaptive and small_bg:
                compact_small = dict(compact_full)
                compact_small["bg"] = small_bg
                small_data = msgpack.packb(compact_small, use_bin_type=True, default=_to_native)
            else:
                small_data = full_data

            logger.debug(
                f"[RESULT_PROC] Msgpack packed: feed={feed_id}, frame_idx={frame_idx}, "
                f"full={len(full_data)}, small={len(small_data)}, vehicles_count={len(vehicles) if vehicles else 0}"
            )

            # 3. Broadcast via broadcaster (latency-aware when adaptive)
            if self.broadcaster:
                if adaptive and small_data is not full_data:
                    # Fallback was 120 — stale (config.yaml sets 250). With
                    # config present this never fires; aligning the fallback
                    # keeps code and config from disagreeing on the tunnel tier.
                    threshold = float(self.config.get("video_processing", {}).get("adaptive_latency_threshold_ms", 250))
                    await self.broadcaster.broadcast_to_feed_realtime_bytes_adaptive(
                        feed_id=feed_id,
                        full_data=full_data,
                        small_data=small_data,
                        frame_index=frame_idx,
                        latency_threshold_ms=threshold,
                    )
                else:
                    await self.broadcaster.broadcast_to_feed_realtime_bytes(
                        feed_id=feed_id,
                        data=full_data,
                        frame_index=frame_idx,
                    )
                logger.debug(f"[RESULT_PROC] Broadcast sent: feed={feed_id}, frame_idx={frame_idx}")
            else:
                logger.warning(f"[RESULT_PROC] Broadcaster is None; cannot broadcast frame for {feed_id}")

            # 4. Subscriber pump (recording) moved to _route_safety_and_analytics
            # so it runs per processed frame, outside the display-FPS dedup gate
            # above (C2/C3: display throttling must not drop recording frames).

        except Exception as e:
            logger.error(f"Error broadcasting frame data for {feed_id}: {e}", exc_info=True)

