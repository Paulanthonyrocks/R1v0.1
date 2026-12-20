import os
import sys
import cv2
import logging
import time
import numpy as np
import queue
import signal
import json
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

os.environ["TF_CPP_MIN_LOG_LEVEL"] = "3"
os.environ["TF_FORCE_GPU_ALLOW_GROWTH"] = "true"

from app.config import initialize_config
try:
    from app.config import resolve_project_path as _resolve_project_path
except Exception:  # pragma: no cover - standalone import context
    _resolve_project_path = None
from app.core.core_module import CoreModule
from app.utils.monitoring import TrafficMonitor
from app.utils.process import start_parent_monitor
from .worker_utils import WorkerMetrics, serialize_tracked_vehicles, postprocess_detections
# VRU protection (#7): vulnerable-user predicates available to pipeline.
try:
    from app.services.vru_service import (
        vru_event, is_vru, frame_stats as vru_frame_stats,
        VRU_CLASS_IDS as _VRU_CLASS_IDS,
    )
except Exception:
    _VRU_CLASS_IDS = {0: "person", 1: "bicycle"}
    vru_event = is_vru = vru_frame_stats = None

# Tailgating (same-lane TTC) predicates, same guarded-import pattern.
try:
    from app.services.tailgating import frame_stats as tg_frame_stats
except Exception:
    tg_frame_stats = None

# Behavior events (speeding / illegal parking / lane changes), same pattern.
try:
    from app.services.behavior_events import frame_stats as be_frame_stats
except Exception:
    be_frame_stats = None

# Collision detection (overlapping tracks + brake/stopped signature).
try:
    from app.services.collision import frame_stats as col_frame_stats
except Exception:
    col_frame_stats = None

# Headway analysis (same-lane following distance / steady-following gap).
# Metrics-only companion to tailgating -- pure predicates, no emissions.
try:
    from app.services.headway import frame_stats as hw_frame_stats
except Exception:
    hw_frame_stats = None

# Hard-negative mining (model improvement loop): sample frames whose
# detections sit in the UNCERTAIN BAND for a later labeling pass. Pure
# predicates own the decision; this module owns the capture (jpeg + db
# manifest) because the pixels only exist here.
try:
    from app.services.negative_mining import (
        band_detections, next_sample_allowed, prune_state, sample_record,
    )
except Exception:
    band_detections = next_sample_allowed = prune_state = sample_record = None

logger = logging.getLogger("Inference")

# Warn-once guards: the lane-detection deprecation warnings used to fire on
# every inference frame, flooding the log. Each worker process emits each
# unique warning at most once via this set.
_WARNED_DEPRECATIONS: set = set()


def _warn_once(key: str, message: str) -> None:
    if key in _WARNED_DEPRECATIONS:
        return
    _WARNED_DEPRECATIONS.add(key)
    logger.warning(message)


def _unpack_queue_result(res) -> Tuple[Optional[Any], Any]:
    """Normalise the (msg_id, task) pair returned by different queue backends."""
    if isinstance(res, tuple) and len(res) == 2:
        return res  # Works for both RedisStreamQueue and plain tuples
    if isinstance(res, dict) and "msg_id" in res:
        return res["msg_id"], res
    return None, res


# --- GPU init serialization & CUDA-fatal handling ---------------------------
# 24 pinned workers across 2 T4s = 12 concurrent torch CUDA context creations
# per device at boot. Observed (backend_ml.log 2026-08-13): one cuda:1 context
# came up corrupted, and every subsequent model call on that device failed with
# `cudaErrorIllegalAddress` for the whole run -- 1,038 identical ERROR lines in
# 19s, zero results emitted for the feed. flock() on a per-device lockfile
# serializes model init across the worker processes (spawn'd, separate PIDs,
# shared host filesystem) so only one worker touches a GPU at boot.
#
# 2026-08-16 root-cause update: standalone probes that saw exactly ONE GPU per
# process (CUDA_VISIBLE_DEVICES=1) passed 100% on BOTH T4s -- same engine, same
# warmup call, fresh processes; only the pool's both-GPUs-visible workers fault
# deterministically. The pool manager now pins each worker to one physical GPU
# at spawn (CUDA_VISIBLE_DEVICES + R1_PHYSICAL_GPU_ID, see
# InferencePoolManager._resolve_gpu_pin); _apply_gpu_pin() below is the
# in-process safety net, and the flock serialization remains the second line
# of defense (locking on the PHYSICAL device id, see the lock_dev logic).
_CORE_REBUILD_BACKOFF = 30.0  # seconds between failed CoreModule rebuilds
_CUDA_FATAL_MARKERS = ("illegal memory access", "CUDA error", "CUDA out of memory")


def _apply_gpu_pin() -> None:
    """Give the worker a single-GPU view (see InferencePoolManager._resolve_gpu_pin).

    The pool manager sets R1_PHYSICAL_GPU_ID + CUDA_VISIBLE_DEVICES in the
    parent env before spawn; the child inherits both. This safety net covers
    any spawn path that set only the id. It MUST run before the first
    torch.cuda call in the process: torch fixes its device list at the first
    CUDA init, so a late CUDA_VISIBLE_DEVICES change is ignored.
    """
    phys = os.environ.get("R1_PHYSICAL_GPU_ID")
    if phys is not None and "CUDA_VISIBLE_DEVICES" not in os.environ:
        os.environ["CUDA_VISIBLE_DEVICES"] = phys


def _is_cuda_fatal(err: str) -> bool:
    """True when a CUDA error is permanent for this process' device context
    (illegal-address poisoning, OOM leaving the context unusable). Retrying in
    place cannot recover -- the worker must exit so the watchdog respawns a
    fresh process with a clean context."""
    return any(m in str(err) for m in _CUDA_FATAL_MARKERS)


class _PerDeviceInitLock:
    """Serializes CUDA model initialization per GPU device across the
    multiprocessing worker pool via flock() on /tmp/r1_gpu_init_<dev>.lock.
    Workers block until their device's turn; init then runs one process at a
    time per GPU, eliminating the concurrent-init race that poisoned a cuda:1
    context at boot."""

    def __init__(self, device: str):
        self._path = f"/tmp/r1_gpu_init_{device.replace(':', '_')}.lock"
        self._fh = None

    def acquire(self) -> "_PerDeviceInitLock":
        import fcntl

        self._fh = open(self._path, "w")
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def release(self) -> None:
        import fcntl

        try:
            if self._fh is not None:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
        finally:
            if self._fh is not None:
                self._fh.close()
                self._fh = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


def _exit_worker_fatal(worker_id: int, feed_id: str, err: str) -> None:
    """Logs a CUDA-fatal init failure once and exits the worker so the
    FeedWatchdog respawns it (exponential backoff, feed_watchdog.py:91-113).
    Previously the poisoned context was retried on EVERY frame -- the
    1,038-line `Failed to load model: CUDA error: an illegal memory access`
    storm -- with zero chance of recovery in place."""
    logger.error(
        f"[Worker {worker_id}] Feed {feed_id}: CUDA-fatal error during model "
        f"init: {err}. The device context is poisoned for this process; "
        f"exiting (code 42) so the watchdog respawns a fresh worker with a "
        f"clean CUDA context."
    )
    try:
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(42)


# Last known decoded-frame dimensions per feed, set by the detect path. Skip/
# passthrough frames re-serialize persisted tracks and need the same dims to
# normalize bbox coordinates consistently.
_FRAME_DIMS_BY_FEED: Dict[str, tuple] = {}


def _capture_hard_negative(
    frame,
    formatted_dets: List,
    feed_id: str,
    frame_index: int,
    config: Dict[str, Any],
    db_queue,
) -> bool:
    """Capture one uncertain-band frame for the training corpus.

    Decides via the pure negative_mining predicates (band + per-feed
    cooldown + rolling hourly cap); on capture writes the jpeg under
    negative_mining.output_dir (gitignored data/) and enqueues the db
    manifest row through the single-writer q:db_writes path. Best-effort:
    any failure returns False and never propagates into the track path.
    Privacy note: samples are RAW pixels (a trainable corpus needs the
    blur-free frame), gated behind the config flag the operator opts into
    -- documented in the config comment and the manifest meta.
    """
    cfg = config.get("negative_mining", {}) or {}
    if not cfg.get("enabled", False):
        return False
    # Guarded-import union narrowing (same pattern as the other analyzers):
    # every call site below is covered by this single early return.
    if band_detections is None or next_sample_allowed is None or sample_record is None:
        return False
    try:
        band = band_detections(
            formatted_dets,
            float(cfg.get("band_low", 0.10)),
            float(cfg.get("band_high", 0.30)),
        )
        if not band:
            return False
        now = time.time()
        if not next_sample_allowed(
            feed_id, now, _NM_STATE_BY_FEED,
            cooldown_seconds=float(cfg.get("sample_cooldown_seconds", 5.0)),
            max_per_hour=int(cfg.get("max_samples_per_feed_per_hour", 240)),
        ):
            return False
        raw_out_dir = cfg.get("output_dir", "data/hard_negatives")
        if _resolve_project_path is not None:
            out_dir = Path(_resolve_project_path(raw_out_dir, config.get("project_root_dir")))
        else:
            out_dir = Path(raw_out_dir)
            if not out_dir.is_absolute():
                root = Path(config.get("project_root_dir", "."))
                backend_dir = root / "backend"
                if out_dir.parts and out_dir.parts[0] == "data" and backend_dir.is_dir():
                    out_dir = backend_dir / out_dir
                else:
                    out_dir = root / out_dir
        feed_dir = out_dir / feed_id
        feed_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{feed_id}_{frame_index}_{int(now * 1000)}.jpg"
        out_path = feed_dir / fname
        jpeg_quality = int(cfg.get("jpeg_quality", 85))
        ok, buf = cv2.imencode(".jpg", frame,
                               [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_quality])
        if not ok:
            return False
        out_path.write_bytes(buf.tobytes())
        rec = sample_record(feed_id, frame_index, now, band, formatted_dets,
                            image_relpath=str(out_path))
        if db_queue is not None:
            db_queue.put_nowait({"type": "negative_sample", "data": rec})
        logger.info(
            f"[{feed_id}] hard-negative sample captured: {fname} "
            f"({rec['n_band_detections']}/{rec['n_detections']} band dets)"
        )
        return True
    except Exception as e:
        logger.debug(f"[{feed_id}] hard-negative capture failed: {e}")
        return False


def _plate_boxes_for_sidecar(core, frame_dims) -> list:
    """Derive plate-region boxes from a core module's live tracks.

    Returns [x1, y1, x2, y2] in SNAPSHOT pixel coords. Only vehicle classes
    are considered, and the box is the lower-centre band of the vehicle where a
    plate physically sits -- mirroring core_module._locate_plate_region's
    fallback band. This deliberately does NOT claim to be a localized plate
    rect: it is the region to blur, which is what privacy masking needs.
    """
    if core is None:
        return []
    try:
        data = getattr(getattr(core, "tracker", None), "vehicle_data", None) or {}
    except Exception:
        return []
    if not data:
        return []

    # Live tracks only: lost/stale-status entries must not contribute blur
    # boxes (their bboxes no longer match the snapshot). Over-inclusion errs
    # toward masking more, the safe direction for privacy.
    live_statuses = {"active", "predicting"}
    # Only motor vehicles carry readable plates; pedestrians must not be
    # blurred as "plate" regions, and person boxes are handled separately.
    vehicle_classes = {2, 3, 5, 7}  # COCO: car, motorcycle, bus, truck
    out = []
    for _tid, trk in data.items():
        try:
            _st = trk.get("status")
            if _st is not None and _st not in live_statuses:
                continue
            bbox = trk.get("bbox")
            if not bbox or len(bbox) < 4:
                continue
            if int(trk.get("class_id", 2)) not in vehicle_classes:
                continue
            x1, y1, x2, y2 = (float(v) for v in bbox[:4])
            if x2 <= x1 or y2 <= y1:
                continue
            vw = x2 - x1
            # Bottom-centre band, as a fraction of the vehicle box.
            bx1 = x1 + 0.15 * vw
            bx2 = x2 - 0.15 * vw
            by1 = y1 + 0.60 * (y2 - y1)
            by2 = y1 + 0.92 * (y2 - y1)
            if bx2 - bx1 < 2 or by2 - by1 < 2:
                continue
            out.append([int(bx1), int(by1), int(bx2), int(by2)])
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def _write_mask_sidecar(snapshot_path: str, core, config, snapshot_meta: Optional[Dict] = None) -> bool:
    """Write `<snapshot>.boxes.json` for PrivacyService to consume.

    Returns True when a sidecar was written. When there are no boxes it
    returns False and writes NOTHING: an empty sidecar is worse than none,
    because it reads as "the detector ran and found no plates" when in fact
    there was nothing to report. PrivacyService treats a missing sidecar as
    "unmasked, no boxes" and says so.
    """
    if not (config.get("privacy", {}) or {}).get("enabled", False):
        return False

    path = Path(snapshot_path)
    frame_dims = _FRAME_DIMS_BY_FEED.get(getattr(core, "feed_id", None))
    boxes = _plate_boxes_for_sidecar(core, frame_dims)
    if not boxes:
        return False

    sidecar = path.with_suffix(path.suffix + ".boxes.json")
    try:
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(json.dumps({
            "boxes": boxes,
            "source": "inference_worker.vehicle_data",
            "frame_dims": list(frame_dims) if frame_dims else None,
            # Honest provenance. The snapshot image is written by the
            # INGESTION worker from a frame the kernel published as
            # processed (kernel:last_processed:<feed_id> -- see
            # _select_snapshot_frame), and these boxes are this worker's
            # live tracks: "exact" means both indices are the SAME frame.
            # The residual "approximate" case is a predict-only frame:
            # the tracker is time-advanced to the snapshot frame, so the
            # boxes are its positions, not the last detection's. A box
            # that lands slightly off still errs toward masking a wider
            # region, never a narrower one.
            "frame_alignment": (
                "exact"
                if (snapshot_meta or {}).get("frame_index")
                == _LAST_FRAME_IDX_BY_FEED.get(getattr(core, "feed_id", None) or "")
                else "approximate"
            ),
            # Frame-index provenance: the image's frame index vs the
            # frame these boxes were derived from (equal in the normal
            # case; recorded so any drift is visible, never silent).
            "snapshot_frame_index": (snapshot_meta or {}).get("frame_index"),
            "sidecar_frame_index": _LAST_FRAME_IDX_BY_FEED.get(getattr(core, "feed_id", None) or ""),
            "written_at": time.time(),
        }))
        logger.debug(f"Mask sidecar written: {sidecar} ({len(boxes)} plate region(s))")
        return True
    except OSError as e:
        logger.warning(f"Mask sidecar write failed {sidecar}: {e}")
        return False

# Per-feed last-track-id set (churn telemetry). The aggregate vehicles_count is
# BLIND to churn: a churned track gets re-detected next frame, so the count stays
# flat while individual boxes flicker. Counting NEW track ids per detect frame
# is the direct measure of the vanish/jitter churn -- a high new-per-frame with
# a steady aggregate count is exactly the "moving car loses its track" symptom.
_TRACK_IDS_BY_FEED: Dict[str, set] = {}
# Normalized bbox center per track id, persisted per feed, so when a track
# vanishes we know WHERE its last detection was (the "detected only halfway to
# the exit" diagnostic): vanish at frame center == detection stops mid-frame;
# vanish at the edge == association/timing, not detectability.
_TRACK_CENTERS_BY_FEED: Dict[str, Dict[str, tuple]] = {}
# Per-feed VRU near-miss emission state: cumulative pair count + last fire
# time (per-feed cooldown, see vru_analysis.feed_cooldown_seconds).
_VRU_NM_TOTAL_BY_FEED: Dict[str, int] = {}
_VRU_NM_LAST_FIRE_BY_FEED: Dict[str, float] = {}
_TG_TOTAL_BY_FEED: Dict[str, int] = {}
_TG_LAST_FIRE_BY_FEED: Dict[str, float] = {}
# Behavior events: per-feed analysis state + emission throttle.
# state {feed: {tid: {"lane": last committed lane, "seen": n}}} is mutated in
# place by behavior_events.frame_stats over the tracker's persistent dicts.
_BE_STATE_BY_FEED: Dict[str, Dict[str, Any]] = {}
_BE_TOTAL_BY_FEED: Dict[str, Dict[str, int]] = {}
_BE_LAST_BY_FEED: Dict[str, Dict[str, float]] = {}
_COL_TOTAL_BY_FEED: Dict[str, int] = {}
_COL_LAST_FIRE_BY_FEED: Dict[str, float] = {}
# Headway metrics: per-feed cumulative violating-pair count (metrics only,
# headway never emits anomalies -- tailgating owns the incident path).
_HW_TOTAL_BY_FEED: Dict[str, int] = {}
# Hard-negative mining per-feed capture state {feed_id: {"last_sample",
# "hour_samples"}} (cooldown + rolling hourly cap), module-level like the
# other per-feed analyzers; the image dir resolves per capture from config.
_NM_STATE_BY_FEED: Dict[str, Dict[str, Any]] = {}
# Last processed frame index per feed (snapshot sidecar provenance).
_LAST_FRAME_IDX_BY_FEED: Dict[str, int] = {}
# Throttle state for publishing the processed-frame frontier above. The
# frontier is the SNAPSHOT PROVENANCE AUTHORITY: the ingestion worker
# saves incident snapshots only from frames at or behind it (see
# _select_snapshot_frame in ingestion_worker), so the privacy-mask
# sidecar's boxes provably describe the saved image. The value only moves
# forward; publishing is bounded to _LAST_IDX_PUB_INTERVAL_S per feed.
_LAST_IDX_PUB_TS_BY_FEED: Dict[str, float] = {}
_LAST_IDX_PUB_INTERVAL_S = 0.25
KERNEL_LAST_PROCESSED_KEY = "kernel:last_processed:{feed_id}"


def _forward_frame(central_output_queue, meta: Dict, metrics_obj, worker_id: int) -> None:
    """Forward a frame's raw bytes downstream without running detection.

    Used for skip-frames (decoded as None) and as a best-effort passthrough
    when a frame's detection/tracking throws, so the live stream never stalls
    on a single bad frame (audit findings #2 / #8).

    On skip-frames the previous implementation emitted an empty vehicles
    list -- this surfaces on the frontend as "vehicle count drops to 0"
    every (skip_frames + 1)th frame, even though the tracker is still
    tracking them through the per-feed CoreModule. To keep the overlay
    continuous we now read the persisted ``core.tracker.vehicle_data`` (if
    available) and serialize the live tracks as the vehicles payload for
    this skip-frame, so KPIs / bounding boxes hold steady until the next
    detect-frame refreshes them. Falls back to empty when the tracker is
    not yet primed (e.g. first few frames before the initial detect) --
    in that case emitting zero is correct: there are no live tracks to
    carry forward.
    """
    if meta.get("frame_bytes") is None:
        return
    try:
        combined_metrics = metrics_obj.to_dict() if metrics_obj is not None else {}

        # Traffic telemetry on skip/passthrough frames. The detect path
        # merges ``monitor.get_metrics()`` into the payload; without the
        # same merge here, skip-frames (and detection-failure passthroughs)
        # carry ONLY operational WorkerMetrics (fps/drops/errors). Every
        # traffic key the frontend MetricsPanel reads (total_vehicles*,
        # average_speed_kmh, session_*, congestion_*) is then absent, the
        # panel falls back to 0, and the telemetry readout "resets" on
        # every skip frame even though the tracker state hasn't changed.
        # The monitor persists across frames, so this emits the
        # last-detected traffic state -- the same values the next detect
        # frame refreshes -- keeping the panel continuous. A metrics
        # failure must never stall the forward, so it degrades to
        # ops-only rather than skipping the put.
        monitor = meta.get("monitor")
        if monitor is not None:
            try:
                combined_metrics.update(monitor.get_metrics())
            except Exception:
                pass

        # Live-status universe -- must mirror VALID_STATUSES in worker_utils
        # (which serialize_tracked_vehicles uses as its own gate) and the
        # status filter in core_module.transform_tracks. We pre-filter here
        # only to avoid handing a huge dict to the serializer when the
        # tracker is full of stale/lost entries; the serializer will still
        # enforce its own gate.
        _LIVE_TRACK_STATUSES = {"active", "predicting"}

        # Pull live tracks from the per-feed CoreModule so the skip-frame
        # payload keeps the freshly-last-detected vehicles on the wire
        # instead of zeroing out. Tracker state persists across detect/skip
        # frames by design; serializing it on skip-frames makes the frontend
        # KPI / bbox layer stable until the next detect refresh.
        #
        # The outer try/except is intentionally broad: a broken
        # ``vehicle_data`` property (e.g. a buggy tracker that raises
        # mid-access) must never propagate out of the forwarder -- the
        # passthrough is the safety net the whole skip-frame branch exists
        # to provide. ``hasattr``-style probes above the try block catch
        # AttributeError but NOT Runtime/Value errors buried inside a
        # property accessor.
        serialized_v: List[Dict[str, Any]] = []
        core = meta.get("core")
        if core is not None and hasattr(core, "tracker"):
            try:
                tracker = core.tracker
                vehicle_data = getattr(tracker, "vehicle_data", None)
                if isinstance(vehicle_data, dict):
                    # Use the same source timestamp as detect_and_track, not
                    # processing time (queued frames can be substantially old).
                    # All passthrough tracks are held estimates, even "active":
                    # a failed tracker update may never change that status.
                    # Expire both without advancing/mutating tracker state.
                    current_time = meta.get("timestamp")
                    if current_time is None:
                        current_time = time.time()
                    predict_timeout = getattr(core, "predict_timeout", 0.4)
                    live_tracks = {}
                    for tid, track in vehicle_data.items():
                        if not isinstance(track, dict) or track.get("status") not in _LIVE_TRACK_STATUSES:
                            continue
                        try:
                            age = current_time - track["last_seen"]
                            if 0 <= age < predict_timeout:
                                live_tracks[str(tid)] = track
                        except (KeyError, TypeError, ValueError):
                            # Malformed age must not hide healthy sibling tracks
                            # or turn an unknown last_seen into an infinite hold.
                            continue
                    if live_tracks:
                        _fw, _fh = _FRAME_DIMS_BY_FEED.get(meta.get("feed_id"), (None, None))
                        serialized_v = serialize_tracked_vehicles(
                            live_tracks,
                            vehicle_type_map=getattr(core, "vehicle_type_map", None),
                            norm_width=_fw, norm_height=_fh,
                        )
            except Exception:
                # Tracker access must never raise out of the forwarder --
                # any exception falls back to empty and the next detect
                # frame will repopulate the wire payload.
                serialized_v = []

        extra: Dict[str, Any] = {"ts": meta.get("timestamp")}
        central_output_queue.put(
            (meta["feed_id"], meta["frame_index"], meta["frame_bytes"], combined_metrics, serialized_v, extra),
            timeout=0.05,
        )
    except queue.Full:
        if metrics_obj is not None:
            metrics_obj.frames_dropped += 1
            metrics_obj.drops_output_full += 1
    except Exception:
        # Forwarding must never raise out of the per-item handler.
        pass


def inference_worker(
    worker_id: int,
    central_input_queue: Any,
    command_queue: Any,
    stop_event: Any,
    config: Dict[str, Any],
    db_queue: Optional[Any] = None,
    frame_buffer: Any = None,
    pipeline_pressure: Any = None,
    slots: List[int] = None,
):
    """
    Heavyweight AI process that processes frames from the central queue.
    
    This worker manages:
    1. Command handling (config updates).
    2. Batching frames from multiple slots to optimize GPU inference.
    3. Coordinating with CoreModule for detection and tracking.
    4. Forwarding results to the central output queue.
    
    Args:
        worker_id: Unique identifier for this process.
        central_input_queue: List of queues (slots) containing frame tasks.
        command_queue: Queue for receiving control messages.
        stop_event: Signal to trigger graceful shutdown.
        config: Global application configuration.
        db_queue: Queue for asynchronous database writes.
        frame_buffer: Shared memory manager for frame access.
        pipeline_pressure: RedisValue indicating system-wide congestion.
        slots: List of slot indices assigned to this worker.
    """
    print(
        f"[INFERENCE-BOOT] Worker {worker_id} PID={os.getpid()} slots={slots} starting...",
        file=sys.stderr,
        flush=True,
    )

    initialize_config()

    import logging.config as logging_config

    try:
        logging_config.dictConfig(config["logging"])
    except Exception as e:
        print(f"Logging configuration failed: {e}", file=sys.stderr)
        logging.basicConfig(level=logging.INFO)

    logger.info(f"[Worker {worker_id}] Process initialized. PID={os.getpid()}")
    logger.info(
        f"[Worker {worker_id}] Queue list type: {type(central_input_queue)}, "
        f"length: {len(central_input_queue) if hasattr(central_input_queue, '__len__') else 'N/A'}"
    )
    logger.info(f"[Worker {worker_id}] Slots assigned: {slots}")

    from app.utils.redis_client import get_redis_client
    from app.utils.distributed_queue import RedisStreamQueue

    redis_client = get_redis_client()
    central_output_queue = RedisStreamQueue("central_output", group_name="output-readers")

    # NOTE (audit #3): we do NOT delete("signal:pipeline_stop") here. The
    # global stop signal is write-once-per-lifecycle and owned exclusively by
    # the orchestrator (feed_manager: before scaling / startup / auto-scaling,
    # lines 296/718/1172), which clears stale signals at controlled points.
    # A child deleting it on boot could race with an in-progress shutdown and
    # silently cancel it for every other process watching the key (design #3b).
    # Workers only ever *read* the key (via should_stop()), never clear it.

    # NOTE (audit #3): we deliberately do NOT call stop_event.clear() here.
    # If stop_event is a per-spawn Event it is already unset; if it is shared
    # across the worker pool, clearing it would un-signal every other process
    # watching that same object -- silently cancelling a shutdown in progress.
    # Ownership of stale-signal clearing belongs to the orchestrator, not the
    # child. See design sketch #3(b).

    slots = slots or []

    signal_stop = False

    # Adaptive backpressure state (per-worker, persists across loop iterations).
    # None => not yet synced; synced to the configured skip cadence on the
    # first loop iteration so steady-state detection frequency is unchanged.

    def should_stop() -> bool:
        nonlocal signal_stop
        if signal_stop:
            return True
        if stop_event and getattr(stop_event, "is_set", lambda: False)():
            return True
        if redis_client and redis_client.exists("signal:pipeline_stop"):
            return True
        return False

    def signal_handler(signum, frame):
        nonlocal signal_stop
        logger.info(f"[Worker {worker_id}] Received signal {signum}, setting local stop flag.")
        signal_stop = True

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    pid = os.getpid()
    try:
        redis_client.set(f"worker:{worker_id}:pid", pid)
        redis_client.set(f"worker:{worker_id}:status", "initializing")
    except Exception:
        pass

    logger.debug(f"[Worker {worker_id}] Starting parent monitor...")
    start_parent_monitor(stop_event, f"Inference-{worker_id}")

    # Per-feed state (lazy-initialised)
    core_modules: Dict[str, CoreModule] = {}
    traffic_monitors: Dict[str, TrafficMonitor] = {}
    pending_configs: Dict[str, Dict] = {}
    # Per-feed last applied config_version from the command/config plane
    # (feed_manager.update_feed_config -> _send_config_to_workers). The
    # control->data write is a declared ordered protocol: a push with a
    # version <= the last applied one is a duplicate or stale replay and is
    # dropped instead of re-applying live parameter mutations.
    _applied_cfg_version: Dict[str, int] = {}
    metrics_map: Dict[str, WorkerMetrics] = {}
    # Scene-motion adaptive skip state: last DETECTED frame's downscaled
    # grayscale per feed (reference for the motion diff). One entry per
    # feed; cleared when the feed tears down.
    _last_motion_gray: Dict[str, "np.ndarray"] = {}
    # feed_id -> {"ts": float, "error": str}; failed CoreModule builds are
    # cached here so a broken init is retried on a backoff, not per frame.
    core_fail_state: Dict[str, Dict] = {}
    shared_model = None

    from app.services.reid_manager import GlobalReIDManager
    local_reid_manager = GlobalReIDManager(config)
    # DB warm start (F-live fix): without this, worker instances cold-start
    # with an EMPTY gallery after a restart and only converge via the throttled
    # 30s Redis full sync -- on the Kaggle box Redis restarts WITH the backend,
    # so that path is also cold, and re-entering vehicles re-register as NEW
    # global ids during the window. Warm-starting from the persistent
    # reid_identities table closes the restart recognition gap immediately.
    try:
        from app.utils.database import DatabaseManager
        local_reid_manager.set_db_manager(DatabaseManager(config))
        logger.info(f"[Worker {worker_id}] ReID manager DB warm start connected.")
    except Exception as e:
        logger.warning(f"[Worker {worker_id}] ReID DB warm start unavailable: {e}")

    from app.utils.shared_frame_buffer import SharedFrameBuffer

    if frame_buffer is None:
        frame_buffer = SharedFrameBuffer(
            pool_size=config.get("performance", {}).get("shm_pool_size", 100),
            # Size segments to the FRAME (~1.5MB for 640x480 RGB) instead of the
            # 10MB default. With 10MB, shm_pool_size 6000 plans 60GB (> /dev/shm),
            # so only ~1400 segments materialize and the shed valve computes
            # free_fraction against an unreachable 6000 denominator -> perpetually
            # under the resume floor -> "skip decode" stalls (0.1 fps).
            max_frame_size=int(config.get("performance", {}).get("shm_frame_size", 1500000)),
            read_only=False,
        )

    vehicle_det_cfg = config.get("vehicle_detection", {})
    inference_cfg = config.get("inference", {})
    target_fps = config.get("video_processing", {}).get("target_fps", 15)
    ocr_cfg = config.get("ocr_engine", {})
    stream_res = tuple(config.get("video_output", {}).get("stream_resolution", (640, 480)))
    # Read skip_frames from inference section (preferred) or vehicle_detection (fallback)
    skip_frames = inference_cfg.get("skip_frames", vehicle_det_cfg.get("skip_frames", 2))
    skip_frames_base = skip_frames  # baseline cadence; adaptive skip multiplies this
    # JPEG quality for the WIRE copy the worker re-encodes from a raw SHM
    # frame (perception runs on the raw pixels, not on this JPEG). Defaults
    # to the historical 70 so tunnel payload size is unchanged.
    _wire_jpeg_params = [int(cv2.IMWRITE_JPEG_QUALITY), int(config.get("video_output", {}).get("wire_jpeg_quality", 70))]
    skip_factor = 1.0  # baseline cadence; adaptive skip multiplies this. Initialised at boot, not lazily in the loop.
    # Scene-motion adaptive skip (inference.motion_skip): a cadence-detect
    # frame whose downscaled grayscale mean-abs-diff vs the last DETECTED
    # frame is below diff_threshold is forwarded as a passthrough without
    # GPU inference and counted in frames_skipped. Off by default; the
    # backlog-driven skip_factor above stays the load-shedding valve.
    motion_cfg = inference_cfg.get("motion_skip", {}) or {}
    motion_skip_enabled = bool(motion_cfg.get("enabled", False))
    motion_diff_threshold = float(motion_cfg.get("diff_threshold", 2.0))
    motion_resize = tuple(motion_cfg.get("resize", [96, 54]))
    is_trt_engine = False  # set True once a static-batch TensorRT engine is loaded
    model_path = vehicle_det_cfg.get("model_path")

    # Keep ByteTrack's low-confidence recovery candidates through detection.
    # TrackingManager alone decides which high-confidence boxes may spawn;
    # confidence-sorted caps below bound work and prioritize those boxes.
    vehicle_class_ids = set(vehicle_det_cfg.get("vehicle_class_ids", [2, 3, 5, 7]))
# VRU wiring (#7): COCO classes 0 (person) / 1 (bicycle) are DETECTED alongside
# vehicles but kept OUT of the vehicle tracker -- they must not inflate vehicle
# counts, consume ReID budget, or trigger wrong-way/hard-braking logic. The
# worker runs vru_service.frame_stats on them separately (near-miss pairs).
    vru_class_ids = {c for c in vehicle_class_ids if c in _VRU_CLASS_IDS}
    vru_cfg = config.get("vru_analysis", {}) or {}
    vru_enabled = bool(vru_cfg.get("enabled", True)) and vru_frame_stats is not None and bool(vru_class_ids)
    tg_cfg = config.get("tailgating", {}) or {}
    tg_enabled = bool(tg_cfg.get("enabled", True)) and tg_frame_stats is not None
    be_cfg = config.get("behavior_events", {}) or {}
    be_enabled = bool(be_cfg.get("enabled", True)) and be_frame_stats is not None
    col_cfg = config.get("collision_detection", {}) or {}
    col_enabled = bool(col_cfg.get("enabled", True)) and col_frame_stats is not None
    hw_cfg = config.get("headway", {}) or {}
    hw_enabled = bool(hw_cfg.get("enabled", True)) and hw_frame_stats is not None
    display_conf_floor = float(vehicle_det_cfg.get("confidence_threshold", 0.25))
    low_conf_floor = float(vehicle_det_cfg.get("low_confidence_threshold", 0.1))
    batch_conf_floor = min(display_conf_floor, low_conf_floor)
    # Hard cap on detections per frame after class/ROI filtering. Sorted by
    # descending confidence; the top-N win. Default 100 is a generous ceiling
    # for a 320x240 highway scene with imgsz tuned down to 320 (audit #3b).
    max_detections_per_frame = max(1, int(vehicle_det_cfg.get("max_detections_per_frame", 100)))

    # --- Shared model loading ---
    shared_reid_embedder = None
    device = "cpu"  # Default; overridden below if GPU is available

    if model_path:
        # Worker always loads models on boot. should_stop() is checked in the
        # main processing loop only -- not during init -- to prevent premature
        # exits from stale Redis stop signals left by prior runs.
        try:
            logger.info(f"[Worker {worker_id}] Loading shared models...")
            root_dir = config.get("project_root_dir", "")
            # Models live under <root>/backend/models/ (export_tensorrt.py writes
            # the TensorRT engine there). project_root_dir defaults to the repo
            # root (config.py:86), so a bare "models/..." path would resolve to
            # <root>/models/... and miss the real <root>/backend/models/ dir.
            # YOLO silently auto-downloads the .pt when the path is wrong, which
            # hides the bug for the weights but exposes it for the .engine (which
            # does NOT auto-download) -> the "engine NOT found" warning. Resolve
            # backend-aware: prefer <root>/backend/<model_path> when the plain
            # join doesn't exist. Mirrors main.py:215's path convention.
            full_model_path = str(Path(root_dir) / model_path)
            backend_variant = str(Path(root_dir) / "backend" / model_path)
            if not Path(full_model_path).exists() and Path(backend_variant).exists():
                full_model_path = backend_variant
            use_gpu = config.get("performance", {}).get("gpu_acceleration", False)

            # Apply the pool manager's GPU pin (single-GPU view) BEFORE any
            # torch.cuda call -- torch fixes its device list at first CUDA
            # init, so this must precede ultralytics import and is_available().
            _apply_gpu_pin()

            try:
                from ultralytics import YOLO
            except ImportError as e:
                logger.critical(f"[Worker {worker_id}] Failed to import 'ultralytics' package: {e}. Ensure it is installed in the environment.")
                return

            import torch

            # Multi-GPU support: distribute workers across available GPUs
            use_gpu = config.get("performance", {}).get("gpu_acceleration", False)
            gpu_id = 0  # default; reassigned in the GPU branch below
            if use_gpu and torch.cuda.is_available():
                num_gpus = torch.cuda.device_count()
                # Assign worker to GPU in round-robin fashion
                gpu_id = worker_id % num_gpus
                device = f"cuda:{gpu_id}"
                pinned = os.environ.get("R1_PHYSICAL_GPU_ID")
                if pinned is not None:
                    # Pool-manager pin: this process sees exactly ONE GPU
                    # (CUDA_VISIBLE_DEVICES set at spawn), so device is
                    # cuda:0 and the PHYSICAL gpu id is what logs and the
                    # init lock must use.
                    logger.info(
                        f"[Worker {worker_id}] Multi-GPU: pinned to physical GPU {pinned} "
                        f"(CUDA_VISIBLE_DEVICES={os.environ.get('CUDA_VISIBLE_DEVICES')}, "
                        f"logical device {device})"
                    )
                else:
                    logger.info(f"[Worker {worker_id}] Multi-GPU: using GPU {gpu_id}/{num_gpus} ({torch.cuda.get_device_name(gpu_id)})")
            else:
                device = "cpu"
            # Serialize per-device model init across the worker pool: 12
            # workers boot on each T4, and 12 concurrent CUDA context
            # creations corrupted one cuda:1 context at boot (illegal memory
            # access, permanent for the process). Hold the per-device flock
            # for the entire YOLO + ReID load so init runs one-at-a-time per
            # GPU.
            _init_lock = None
            if use_gpu and torch.cuda.is_available():
                # Lock on the PHYSICAL device: pinned workers all see "cuda:0"
                # logically, but init must serialize per physical GPU so lock
                # names stay stable between pinned and unpinned workers.
                lock_dev = f"cuda:{os.environ.get('R1_PHYSICAL_GPU_ID', gpu_id)}"
                _init_lock = _PerDeviceInitLock(lock_dev)
                _init_lock.acquire()
                logger.info(f"[Worker {worker_id}] Acquired GPU init lock for {lock_dev}")

            try:
                engine_path = Path(full_model_path).with_suffix(".engine")

                if engine_path.exists():
                    logger.info(f"[Worker {worker_id}] Found TensorRT engine: {engine_path}")
                    try:
                        # Load the TRT engine with an EXPLICIT task. A bare
                        # YOLO(str(engine_path)) makes ultralytics guess the task off
                        # the file, it cannot read task metadata from an engine, so it
                        # warns ("Unable to automatically guess model task") and then
                        # falls into the *.pt-only code path -> "should be a *.pt
                        # PyTorch model" -> the whole worker dies (CRITICAL -> Exiting
                        # -> watchdog respawn loop, never recovering). Passing
                        # task="detect" skips the guess and uses the engine correctly
                        # (see ultralytics GH issue #7644, maintainer-confirmed).
                        shared_model = YOLO(str(engine_path), task="detect")
                        # TensorRT engines are shape-locked to the batch they were
                        # exported with (export_tensorrt.py builds batch=1). Feeding
                        # a multi-frame list to a static-batch engine errors or
                        # silently drops all but the first frame, so force per-frame
                        # inference.
                        is_trt_engine = True
                        logger.info(f"[Worker {worker_id}] TensorRT engine loaded successfully.")
                    except Exception as e:
                        logger.warning(
                            f"[Worker {worker_id}] TensorRT engine load FAILED: {e}. "
                            f"Falling back to float32 PyTorch ({device}) -- expect "
                            f"~0.7-3 fps/worker vs 5-10x with a working TRT engine. "
                            f"Rebuild it on the GPU box: python scripts/export_tensorrt.py "
                            f"(FP16, imgsz from vehicle_detection.yolo_imgsz, batch=1). "
                            f"If the engine was exported "
                            f"with a different ultralytics/TensorRT version than the "
                            f"runtime, re-export it on the target box."
                        )
                        shared_model = YOLO(full_model_path)
                        is_trt_engine = False
                else:
                    # TENSORRT ENGINE ABSENT -> we fall back to float32 PyTorch on
                    # the T4. This is the single biggest throughput lever in the
                    # system: a static-batch TensorRT engine (built by
                    # scripts/export_tensorrt.py on the GPU box, FP16 / imgsz from
                    # config / 
                    # batch=1) typically yields 5-10x the inference fps of raw
                    # PyTorch. Without it, inference runs at ~0.7-3 fps/worker
                    # while ingestion delivers 8 fps/feed, producing low/choppy
                    # video. This is expected on a fresh deploy (the .engine must
                    # be built ON the target GPU, which needs nvidia-tensorrt +
                    # CUDA), but we warn loudly so the gap is never silent.
                    #
                    # NOTE on the path: engine_path is derived as
                    # Path(full_model_path).with_suffix(".engine"), where
                    # full_model_path is now resolved backend-aware (see the
                    # root_dir handling above). So when model_path = "models/...",
                    # engine_path resolves to "<root>/backend/models/<name>.engine"
                    # -- exactly where scripts/export_tensorrt.py writes it. This
                    # warning now means one of: (a) the .engine truly hasn't been
                    # built yet on this GPU box, or (b) project_root_dir is wrong.
                    # It is no longer a "models/ prefix" trap.
                    logger.warning(
                        f"[Worker {worker_id}] TensorRT engine NOT found at {engine_path}. "
                        f"Falling back to float32 PyTorch ({device}) -- expect ~0.7-3 fps/worker "
                        f"vs 5-10x with a TRT engine. Build it on the GPU box: "
                        f"python scripts/export_tensorrt.py (FP16, imgsz from "
                        f"vehicle_detection.yolo_imgsz, batch=1). "
                        f"Requires model_path to keep its 'models/' prefix so the "
                        f".engine path resolves."
                    )
                    shared_model = YOLO(full_model_path)
                    is_trt_engine = False

                if not is_trt_engine:
                    shared_model.to(device)
                logger.info(f"[Worker {worker_id}] Shared model loaded on {device}.")

                if vehicle_det_cfg.get("reid_enabled", True):
                    from app.ml.reid_model import ReIDEmbedder

                    logger.info(f"[Worker {worker_id}] Pre-loading ReID Embedder on {device}...")
                    shared_reid_embedder = ReIDEmbedder(config, device=device)
                    logger.info(f"[Worker {worker_id}] ReID Embedder pre-loaded.")
            finally:
                if _init_lock is not None:
                    _init_lock.release()
                    logger.info(f"[Worker {worker_id}] Released GPU init lock for {device}")

            # Signal readiness to FeedManager
            try:
                redis_client.set(f"worker:{worker_id}:ready", "1")
                redis_client.set(f"worker:{worker_id}:status", "ready")
                # Add to ready set for robust counting by FeedManager
                # Store as string to ensure consistent deserialization
                redis_client.sadd("workers:ready_set", str(worker_id))
                logger.info(f"[Worker {worker_id}] Readiness signal sent to Redis.")
            except Exception as e:
                logger.warning(f"[Worker {worker_id}] Failed to send readiness signal: {e}")

        except Exception as e:
            logger.error(f"[Worker {worker_id}] Shared model load exception: {e}")
            logger.critical(f"[Worker {worker_id}] Shared model load failed. Exiting.")
            return

    # --- Command handler ---
    def handle_command(cmd: Dict) -> None:
        if not cmd:
            return
        try:
            cmd_type = cmd.get("type")
            if cmd_type == "config_update":
                data = cmd.get("data", {})
                feed_id_cmd = data.get("feed_id") or cmd.get("feed_id")
                if feed_id_cmd:
                    # Version gate: apply strictly in order, drop
                    # duplicates/stale replays. A fresh (re)spawned worker
                    # starts at 0, so the first push always applies.
                    version = cmd.get("config_version")
                    if version is not None:
                        try:
                            version = int(version)
                        except (TypeError, ValueError):
                            version = None
                    if version is not None:
                        last_applied = _applied_cfg_version.get(feed_id_cmd, 0)
                        if version <= last_applied:
                            logger.debug(
                                f"[Worker {worker_id}] stale config_update "
                                f"v{version} for {feed_id_cmd} (applied "
                                f"v{last_applied}); ignoring."
                            )
                            return
                        _applied_cfg_version[feed_id_cmd] = version
                    if feed_id_cmd not in core_modules:
                        pending_configs.setdefault(feed_id_cmd, {}).update(data)
                    else:
                        core_modules[feed_id_cmd].update_config(data)
        except Exception as e:
            logger.error(f"[Worker {worker_id}] Command error: {e}")

    last_metrics_log = time.time()
    # Per-stage timing accumulators (Sep-09 throughput work): seconds spent in
    # each hot-path stage since the last METRICS log. Emitted on the same 30s
    # cadence so a slow worker is attributable (GPU forward vs tracking vs
    # ReID vs decode) instead of guessed at from fps alone. Reset after emit.
    _stage_totals: Dict[str, float] = {"shm_read_decode": 0.0, "batch_infer": 0.0,
                                       "track_post": 0.0, "reid": 0.0, "forward": 0.0}
    _stage_frames: int = 0

    try:
        while True:
            if should_stop():
                logger.info(f"[Worker {worker_id}] Stop signal received. Exiting main loop.")
                break

            # Drain command queue
            try:
                while True:
                    cmd = command_queue.get_nowait()
                    handle_command(cmd)
            except queue.Empty:
                pass

            # --- Batching ---
            batch_tasks = []
            # Must be initialised BEFORE the batch-fill loop: the smart-skip
            # backpressure path (below) calls acked_msgs.add() under queue
            # pressure, and acked_msgs was previously first defined only after
            # that loop -> NameError crash on the worker under backlog.
            acked_msgs: set = set()
            q_depth = sum(central_input_queue[s].qsize() for s in slots)

            # Read batch config from inference section (performance.batch_size is for ingestion)
            batch_size = config.get("inference", {}).get("batch_size", config.get("performance", {}).get("batch_size", 1))

            # Adaptive backpressure relief. The pipeline_pressure arg is ALWAYS
            # None here (the pool manager passes None and the worker reads
            # pressure from Redis instead), so the upstream pressure_val block
            # was dead code and batch_size never shrank. Derive real pressure
            # from THIS worker's own queue depth vs the configured ceiling so
            # the autoscaler stops fighting an unbounded backlog by spawning
            # more workers that only contend on the 2 GPUs.
            perf_cfg = config.get("performance", {})
            queue_max = float(perf_cfg.get("queue_max_size", 500))
            fullness = min(1.0, q_depth / queue_max) if queue_max > 0 else 0.0

            # Half the batch under heavy backlog so GPU forward calls stay
            # cheap and the queue drains instead of growing.
            if fullness > 0.7:
                batch_size = max(1, batch_size // 2)
                logger.debug(
                    f"[Worker {worker_id}] Queue fullness {fullness:.2f} "
                    f"(depth {q_depth}). Batch size -> {batch_size}"
                )

            # Grow skip_frames under sustained backlog (detect less often, more
            # tracks per YOLO call) to shed per-frame YOLO+ReID cost. The
            # `global_skip_factor` in config is a MULTIPLIER on the configured
            # baseline skip cadence (1.0x = normal, 2.0x = detect half as
            # often), bounded by min/max so detection cadence never collapses.
            # The warm-up frame (first_detect) always forces a detect regardless
            # of skip, so tracking stays alive.
            min_skip = float(perf_cfg.get("min_global_skip_factor", 1.0))
            max_skip = float(perf_cfg.get("max_global_skip_factor", 2.0))
            increase_step = float(perf_cfg.get("skip_factor_increase_step", 0.1))
            decrease_step = float(perf_cfg.get("skip_factor_decrease_step", 0.05))
            if fullness > perf_cfg.get("queue_fullness_threshold_for_skip_increase", 0.8):
                skip_factor = min(max_skip, skip_factor + increase_step)
            else:
                skip_factor = max(min_skip, skip_factor - decrease_step)
            skip_frames = int(round(skip_frames_base * skip_factor))
            batch_size = min(batch_size, 8)
            if is_trt_engine:
                batch_size = 1  # static-batch=1 engine; multi-frame lists break it
            # Read inference_timeout from inference section
            inference_timeout = config.get("inference", {}).get("inference_timeout", config.get("performance", {}).get("inference_timeout", 0.05))

            # Initial poll of each slot
            for slot_id in slots:
                try:
                    res = central_input_queue[slot_id].get_nowait()
                    if res:
                        msg_id, task = _unpack_queue_result(res)
                        batch_tasks.append((msg_id, task, central_input_queue[slot_id]))
                except (queue.Empty, IndexError):
                    continue
                except Exception as poll_err:
                    # Audit M3 (2026-08-23): RedisStreamQueue.get_nowait can raise
                    # redis.ConnectionError/TimeoutError from xreadgroup. Those used
                    # to escape to the outermost handler and KILL the worker ->
                    # watchdog respawn -> full YOLO+ReID reload churn per transient
                    # Redis blip. A transient poll failure just means this tick
                    # finds nothing; back off briefly and retry next loop.
                    logger.warning(
                        f"[Worker {worker_id}] Transient slot-{slot_id} poll error "
                        f"({type(poll_err).__name__}: {poll_err}); skipping this tick."
                    )
                    time.sleep(0.05)
                    continue

            if not batch_tasks:
                time.sleep(0.01)
                continue

            logger.debug(f"[Worker {worker_id}] Received {len(batch_tasks)} tasks from inference queue")

            # Fill batch up to batch_size within timeout
            start_wait = time.time()
            skip_threshold = config.get("performance", {}).get("skip_threshold", 200)
            while len(batch_tasks) < batch_size and (time.time() - start_wait < inference_timeout):
                for slot_id in slots:
                    try:
                        slot_q = central_input_queue[slot_id]
                        res = slot_q.get_nowait()
                        if not res:
                            continue
                        msg_id, task = _unpack_queue_result(res)

                        # Smart skip: drop non-control frames under heavy queue pressure
                        if q_depth > skip_threshold and isinstance(task, (tuple, list)) and len(task) >= 4:
                            t_feed_id, t_frame_idx = task[0], task[1]
                            shm_ref = task[2]
                            if t_frame_idx not in (-888, -999):
                                if t_frame_id in core_modules and getattr(
                                    core_modules[t_feed_id], "_first_detection_done", False
                                ):
                                    if msg_id and hasattr(slot_q, "ack"):
                                        slot_q.ack(msg_id)
                                        acked_msgs.add(msg_id)
                                    if frame_buffer:
                                        # Never read() this ref, so ownership is
                                        # unverified: a plain release() here could
                                        # strip a recycled segment's NEW owner's
                                        # acquired-set claim (audit #1 cross-feed
                                        # corruption). release_if_owner checks the
                                        # header feed_hash first.
                                        frame_buffer.release_if_owner(shm_ref, t_feed_id)
                                    continue

                        batch_tasks.append((msg_id, task, slot_q))
                    except (queue.Empty, IndexError):
                        continue
                    except Exception as poll_err:
                        # Audit M3: transient Redis error during batch fill — same
                        # treatment as the initial poll above. Log, back off, keep
                        # the worker alive with whatever the batch already holds.
                        logger.warning(
                            f"[Worker {worker_id}] Transient slot poll error during "
                            f"batch fill ({type(poll_err).__name__}); using partial batch."
                        )
                        break
                time.sleep(0.0005)

            # --- Process batch ---
            batch_meta: List[Dict] = []
            frames_to_infer: List[np.ndarray] = []
            inference_indices: List[int] = []

            try:
                for msg_id, task, slot_q_ref in batch_tasks:
                    # Defensive unpacking: payloads are 4-tuples
                    # (feed_id, frame_index, shm_ref, extra_payload), but
                    # tolerate malformed ones from a misbehaving producer
                    # instead of raising ValueError and killing the whole batch.
                    if not isinstance(task, (tuple, list)) or len(task) < 4:
                        logger.error(
                            f"[Worker {worker_id}] Malformed task payload: {task!r}"
                        )
                        if msg_id and hasattr(slot_q_ref, "ack"):
                            slot_q_ref.ack(msg_id)
                        continue
                    feed_id, frame_index, shm_ref, extra_payload = task
                    if frame_index == -888:
                        metrics_map.setdefault(feed_id, WorkerMetrics(feed_id))
                        if feed_id in core_modules:
                            core_modules[feed_id]._first_detection_done = False
                        if msg_id and hasattr(slot_q_ref, "ack"):
                            slot_q_ref.ack(msg_id)
                            acked_msgs.add(msg_id)
                        continue

                    if frame_index == -999:
                        # Sentinel collision guard: ingestion reuses -999 for
                        # BOTH feed_ended and snapshot_saved (the snapshot
                        # path puts (feed_id, -999, b"", {"type":
                        # "snapshot_saved"})). Tearing down the CoreModule on
                        # a snapshot killed ReID/OCR/lane state + metrics_map
                        # and forced a full warm-up rebuild (~90s churn +
                        # worker uptime reset per snapshot). Only a genuine
                        # feed_ended tears down; snapshot_saved is just acked.
                        _ctrl_type = (
                            extra_payload.get("type")
                            if isinstance(extra_payload, dict)
                            else None
                        )
                        if _ctrl_type == "snapshot_saved":
                            # Write the privacy-mask sidecar. This is the ONLY
                            # point where the saved snapshot's path and the live
                            # detection boxes exist in the same process: the
                            # ingestion worker writes the jpg but has no boxes,
                            # and it emits this control message precisely so the
                            # worker that ran detection can act on it. Without
                            # the sidecar, PrivacyService.mask_evidence_snapshot
                            # finds no boxes and releases the image UNMASKED
                            # (reported honestly, but unmasked) -- so this write
                            # is what actually makes blur-on-export work.
                            try:
                                _snap_path = (
                                    extra_payload.get("snapshot_path")
                                    if isinstance(extra_payload, dict) else None
                                )
                                if _snap_path:
                                    _write_mask_sidecar(
                                        _snap_path,
                                        core_modules.get(feed_id),
                                        config,
                                        extra_payload,
                                    )
                            except Exception as e:
                                # Best-effort: a missing sidecar degrades to an
                                # honestly-unmasked release, never a crash and
                                # never a false claim of masking.
                                logger.debug(
                                    f"[Worker {worker_id}] mask sidecar write failed "
                                    f"for feed {feed_id}: {e}"
                                )
                            if msg_id and hasattr(slot_q_ref, "ack"):
                                slot_q_ref.ack(msg_id)
                                acked_msgs.add(msg_id)
                            continue
                        if feed_id in core_modules:
                            core_modules[feed_id].cleanup()
                            del core_modules[feed_id]
                        traffic_monitors.pop(feed_id, None)
                        pending_configs.pop(feed_id, None)
                        _applied_cfg_version.pop(feed_id, None)
                        metrics_map.pop(feed_id, None)
                        _last_motion_gray.pop(feed_id, None)
                        # Per-feed module-global telemetry/analyzer state, so a
                        # recycled feed_id never inherits the previous owner's.
                        for _d in (_FRAME_DIMS_BY_FEED, _TRACK_IDS_BY_FEED,
                                   _TRACK_CENTERS_BY_FEED, _VRU_NM_TOTAL_BY_FEED,
                                   _VRU_NM_LAST_FIRE_BY_FEED, _TG_TOTAL_BY_FEED,
                                   _TG_LAST_FIRE_BY_FEED, _BE_STATE_BY_FEED,
                                   _BE_TOTAL_BY_FEED, _BE_LAST_BY_FEED,
                                   _COL_TOTAL_BY_FEED, _COL_LAST_FIRE_BY_FEED,
                                   _HW_TOTAL_BY_FEED,
                                   _NM_STATE_BY_FEED,
                                   _LAST_FRAME_IDX_BY_FEED, _LAST_IDX_PUB_TS_BY_FEED):
                            _d.pop(feed_id, None)
                        if msg_id and hasattr(slot_q_ref, "ack"):
                            slot_q_ref.ack(msg_id)
                            acked_msgs.add(msg_id)
                        continue

                    # Read frame from shared memory
                    _t0 = time.perf_counter()
                    raw_arr = None
                    if frame_buffer:
                        try:
                            res = frame_buffer.read(shm_ref, expected_feed_id=feed_id)
                        except Exception as e:
                            logger.error(f"[Worker {worker_id}] SHM read failed for ref {shm_ref}: {e}")
                            if msg_id and hasattr(slot_q_ref, "ack"):
                                slot_q_ref.ack(msg_id)
                            acked_msgs.add(msg_id)
                            # CRITICAL (audit #1): do NOT release here. On a SHM
                            # read failure the segment may already have been
                            # recycled to another feed by the time we get here.
                            # Releasing would srem the *new* owner's acquired-set
                            # claim and push a phantom duplicate into the free
                            # pool -- the very cross-feed corruption the
                            # acquired-set was added to prevent. The real owner
                            # releases it on its own.
                            continue

                        if res is None:
                            # SHM read returns None when the segment was recycled
                            # (feed mismatch) or is stale. Normal under high load.
                            # CRITICAL (audit #1): the segment is no longer ours --
                            # some other producer already re-acquired it. Releasing
                            # would strip that owner's acquired-set entry and push a
                            # duplicate name into the free pool, letting two
                            # producers write the same segment concurrently (silent
                            # cross-feed corruption). The real owner releases it.
                            if feed_id in metrics_map:
                                metrics_map[feed_id].frames_dropped += 1
                                metrics_map[feed_id].drops_shm_recycled += 1
                            if msg_id and hasattr(slot_q_ref, "ack"):
                                slot_q_ref.ack(msg_id)
                            continue
                        if isinstance(res, tuple) and len(res) == 2:
                            frame_bytes, dims = res
                            # Raw BGR payload (SHM header channels > 0): perception
                            # consumes the array directly -- no JPEG round-trip.
                            # Encode ONE JPEG for the wire so the central_output
                            # payload size stays identical to the old path.
                            if dims and len(dims) == 3 and dims[2] > 0 and frame_bytes:
                                try:
                                    raw_arr = np.frombuffer(frame_bytes, dtype=np.uint8).reshape(
                                        dims[1], dims[0], dims[2]
                                    ).copy()
                                except Exception as e:
                                    logger.warning(f"[Worker {worker_id}] raw SHM reshape failed for {feed_id}: {e}")
                                    raw_arr = None
                                if raw_arr is not None:
                                    try:
                                        _ok, _buf = cv2.imencode(".jpg", raw_arr, _wire_jpeg_params)
                                        frame_bytes = _buf.tobytes() if _ok else b""
                                    except Exception:
                                        frame_bytes = b""
                        else:
                            logger.error(
                                f"[Worker {worker_id}] SHM read unexpected format: {type(res)}"
                            )
                            if msg_id and hasattr(slot_q_ref, "ack"):
                                slot_q_ref.ack(msg_id)
                                acked_msgs.add(msg_id)
                            # CRITICAL (audit #1A): do NOT release here. An
                            # unexpected-format result means read() did not hand
                            # us a live segment we own -- releasing would strip
                            # the real owner's acquired-set claim and push a
                            # phantom duplicate into the free pool. The real
                            # owner releases it. (Dead-code today: read() only
                            # returns None/(data,dims)/raises, never a third
                            # shape, but left as a trap if its contract changes.)
                            continue
                    else:
                        raise RuntimeError(f"[Worker {worker_id}] Frame buffer is missing but SHM reference {shm_ref} was provided.")

                    timestamp = extra_payload if isinstance(extra_payload, (int, float)) else time.time()

                    metrics_map.setdefault(feed_id, WorkerMetrics(feed_id))

                    if feed_id not in core_modules:
                        # Rebuild guard: a failed CoreModule build (e.g. the
                        # detector warm-up hitting a poisoned CUDA context)
                        # used to be re-attempted on EVERY frame -- observed
                        # 1,038 identical "Failed to load model: CUDA error:
                        # an illegal memory access" lines in backend_ml.log
                        # over 19s with zero results for the feed. Cache the
                        # failure and retry on a backoff; a CUDA-fatal error
                        # is permanent for this process, so exit and let the
                        # watchdog respawn a fresh worker instead.
                        _now = time.time()
                        _last_fail = core_fail_state.get(feed_id)
                        if _last_fail is not None and (_now - _last_fail.get("ts", 0.0)) < _CORE_REBUILD_BACKOFF:
                            if msg_id and hasattr(slot_q_ref, "ack"):
                                slot_q_ref.ack(msg_id)
                                acked_msgs.add(msg_id)
                            # SHM read already succeeded above, so this segment
                            # is still ours -- release it (Sep-05: missing
                            # releases on post-read continues fed the
                            # acquired-set limbo the in-flight guard then
                            # skipped forever).
                            if frame_buffer:
                                try:
                                    frame_buffer.release(shm_ref)
                                except Exception:
                                    pass
                            continue
                        try:
                            core_modules[feed_id] = CoreModule(
                                feed_id=feed_id,
                                model_path=vehicle_det_cfg.get("model_path"),
                                config=config,
                                fps=target_fps,
                                db_queue=db_queue,
                                gemini_api_key=ocr_cfg.get("gemini_api_key"),
                                model_type=vehicle_det_cfg.get("model_type", "yolo"),
                                preloaded_model=shared_model,
                                preloaded_reid=shared_reid_embedder,
                                device=device,
                            )
                            core_modules[feed_id]._first_detection_done = False
                            core_fail_state.pop(feed_id, None)
                            traffic_monitors[feed_id] = TrafficMonitor(config)
                            if feed_id in pending_configs:
                                core_modules[feed_id].update_config(pending_configs.pop(feed_id))
                        except Exception as e:
                            _err = str(e)
                            core_fail_state[feed_id] = {"ts": _now, "error": _err}
                            if _is_cuda_fatal(_err):
                                _exit_worker_fatal(worker_id, feed_id, _err)
                            logger.error(
                                f"[Worker {worker_id}] Failed to initialize "
                                f"CoreModule for {feed_id}: {_err}. Retrying in "
                                f"{int(_CORE_REBUILD_BACKOFF)}s."
                            )
                            if msg_id and hasattr(slot_q_ref, "ack"):
                                slot_q_ref.ack(msg_id)
                                acked_msgs.add(msg_id)
                            # Same ownership as the backoff path above: the
                            # frame was read successfully, so release it.
                            if frame_buffer:
                                try:
                                    frame_buffer.release(shm_ref)
                                except Exception:
                                    pass
                            continue

                    core = core_modules[feed_id]
                    monitor = traffic_monitors[feed_id]
                    metrics_obj = metrics_map[feed_id]

                    first_detect = not getattr(core, "_first_detection_done", False)
                    should_detect = (frame_index % (skip_frames + 1) == 0) or (
                        first_detect and not core.tracker.vehicle_data
                    )

                    # Lane detection admission gate (audit #6).
                    # `enabled` gates whether lane detection can ever fire;
                    # `frame_interval` is a CHEAP, FRAME-COUNTED admission filter
                    # -- it forces a frame to decode on a cycle the object
                    # detector's `skip_frames` would otherwise skip, so lane
                    # lines keep refreshing even when vehicle detection is
                    # skipped. It is intentionally frame-counted, NOT wall-clock:
                    # that is CoreModule.detect_and_track's `detection_interval_seconds`
                    # (see core_module.py:543), which throttles the *expensive CV
                    # recompute* in real time. Do NOT collapse these two into one
                    # number -- they measure different things and the mismatch
                    # grows as frame rate varies (and `skip_factor` adapts).
                    # Old keys (dynamic_lane_detection_enabled / lane_detection_interval)
                    # are read as a fallback for one release with a deprecation
                    # warning, then removed.
                    lane_cfg = config.get("lane_detection", {})
                    lane_enabled = lane_cfg.get("enabled", lane_cfg.get("dynamic_lane_detection_enabled", False))
                    if "dynamic_lane_detection_enabled" in lane_cfg:
                        _warn_once(
                            "dynamic_lane_detection_enabled",
                            "lane_detection.dynamic_lane_detection_enabled is deprecated; "
                            "use lane_detection.enabled instead.",
                        )
                    lane_frame_interval = int(lane_cfg.get("frame_interval", lane_cfg.get("lane_detection_interval", 10)))
                    if "lane_detection_interval" in lane_cfg:
                        _warn_once(
                            "lane_detection_interval",
                            "lane_detection.lane_detection_interval is deprecated; "
                            "use lane_detection.frame_interval instead.",
                        )
                    is_lane_frame = lane_enabled and (frame_index % lane_frame_interval == 0)

                    frame = None
                    if should_detect or is_lane_frame:
                        if raw_arr is None and not frame_bytes:
                            logger.error(f"[Worker {worker_id}] frame_bytes is None for ref {shm_ref}")
                            if msg_id and hasattr(slot_q_ref, "ack"):
                                slot_q_ref.ack(msg_id)
                                acked_msgs.add(msg_id)
                            # Read succeeded (frame_bytes came from it), so the
                            # segment is ours and the finally-block below never
                            # sees it (no meta_entry) -- release here.
                            if frame_buffer:
                                try:
                                    frame_buffer.release(shm_ref)
                                except Exception:
                                    pass
                            continue

                        if raw_arr is not None:
                            frame = raw_arr
                        elif isinstance(frame_bytes, memoryview):
                            frame = cv2.imdecode(
                                np.frombuffer(frame_bytes, dtype=np.uint8), cv2.IMREAD_COLOR
                            )
                        elif isinstance(frame_bytes, np.ndarray):
                            frame = frame_bytes
                        else:
                            frame = cv2.imdecode(
                                np.frombuffer(frame_bytes, np.uint8), cv2.IMREAD_COLOR
                            )

                        if frame is None:
                            metrics_obj.errors += 1
                            if msg_id and hasattr(slot_q_ref, "ack"):
                                slot_q_ref.ack(msg_id)
                                acked_msgs.add(msg_id)
                            try:
                                frame_buffer.release(shm_ref)
                            except Exception:
                                pass
                            continue

                        core.last_activity = time.time()

                    # Scene-motion adaptive skip: decode happened because the
                    # cadence said "detect" (or lane frame). Compare against
                    # the last DETECTED frame; if the scene is static, drop
                    # this frame to the passthrough path (frame=None below)
                    # and count it as a deliberate skip, not a drop.
                    if motion_skip_enabled and should_detect and frame is not None:
                        try:
                            _g = cv2.resize(
                                cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY),
                                (int(motion_resize[0]), int(motion_resize[1])),
                            )
                            _prev = _last_motion_gray.get(feed_id)
                            if _prev is not None and _prev.shape == _g.shape:
                                _diff = float(np.mean(np.abs(
                                    _g.astype(np.float32) - _prev.astype(np.float32)
                                )))
                                if _diff < motion_diff_threshold:
                                    should_detect = False
                                    metrics_obj.frames_skipped += 1
                                    # Static scene: the vehicles are still there,
                                    # just not re-detected. Refresh last_seen so
                                    # the passthrough overlay (_forward_frame's
                                    # age filter) and the tracker timeout don't
                                    # expire live tracks during long static holds.
                                    _vd = getattr(getattr(core, "tracker", None), "vehicle_data", None) or {}
                                    for _t in _vd.values():
                                        if isinstance(_t, dict) and _t.get("status") in ("active", "predicting"):
                                            _t["last_seen"] = timestamp
                                    # Lane frames keep the decoded image (lane
                                    # detection still runs predict-only); pure
                                    # detect frames fall to the passthrough path.
                                    if not is_lane_frame:
                                        frame = None
                                else:
                                    _last_motion_gray[feed_id] = _g
                            else:
                                _last_motion_gray[feed_id] = _g
                        except Exception as e:
                            # Motion probe is best-effort; never fail the frame.
                            logger.debug(f"[Worker {worker_id}][{feed_id}] motion probe failed: {e}")

                    _stage_totals["shm_read_decode"] += time.perf_counter() - _t0
                    _LAST_FRAME_IDX_BY_FEED[feed_id] = frame_index
                    # Publish the processed-frame frontier (throttled) as the
                    # snapshot provenance authority. Best-effort: a Redis
                    # failure only degrades snapshot alignment to the honest
                    # fallback path in ingestion_worker._select_snapshot_frame.
                    _pub_now = time.time()
                    if _pub_now - _LAST_IDX_PUB_TS_BY_FEED.get(feed_id, 0.0) >= _LAST_IDX_PUB_INTERVAL_S:
                        _LAST_IDX_PUB_TS_BY_FEED[feed_id] = _pub_now
                        try:
                            redis_client.set(
                                KERNEL_LAST_PROCESSED_KEY.format(feed_id=feed_id),
                                frame_index,
                                ex=300,
                            )
                        except Exception as e:
                            logger.debug(
                                f"[Worker {worker_id}] last-processed publish failed "
                                f"for {feed_id}: {e}"
                            )
                    meta_entry = {
                        "msg_id": msg_id,
                        "slot_q": slot_q_ref,
                        "shm_ref": shm_ref,
                        "frame_bytes": frame_bytes,
                        "feed_id": feed_id,
                        "frame_index": frame_index,
                        "frame": frame,
                        "timestamp": timestamp,
                        "core": core,
                        "monitor": monitor,
                        "metrics": metrics_obj,
                        "should_detect": should_detect,
                        "first_detect": first_detect,
                    }

                    if should_detect and frame is not None:
                        proc_frame, roi_enabled, x_off, y_off = core._preprocess_frame(frame)
                        frames_to_infer.append(proc_frame)
                        inference_indices.append(len(batch_meta))
                        meta_entry["crop_offsets"] = (x_off, y_off) if roi_enabled else (0, 0)

                    batch_meta.append(meta_entry)

                # Batch inference
                batch_detections_map: Dict[int, List] = {}
                # VRU detections (person/bicycle) split out of the vehicle stream
                batch_vru_map: Dict[int, List] = {}
                # Flagged True if the batched model call itself raises (CUDA
                # OOM, malformed batch, driver hiccup). In that case downstream
                # frames fall back to CoreModule's own detector instead of being
                # silently reported as an empty road (audit finding #5).
                batch_inference_failed = False
                if frames_to_infer and shared_model is not None:
                    _t_infer = time.perf_counter()
                    try:
                        # Audit #3b: passing imgsz explicitly caps YOLO's
                        # internal letterbox at the input frame's longest
                        # edge instead of letting Ultralytics select the
                        # training shape (640 for yolov8n). On 320x240
                        # sample-traffic input this is ~2.5-3x faster per call
                        # with negligible mAP loss on vehicles. We clamp to
                        # the configured `yolo_imgsz` as a ceiling so we never
                        # upscale beyond the operator's accuracy budget.
                        batch_h = max(f.shape[0] for f in frames_to_infer)
                        batch_w = max(f.shape[1] for f in frames_to_infer)
                        yolo_imgsz_cap = int(vehicle_det_cfg.get("yolo_imgsz", 640))
                        # TensorRT engines are shape-locked to their export
                        # imgsz, which is the SAME config value --
                        # export_tensorrt.py reads vehicle_detection.yolo_imgsz.
                        # For an engine we MUST pass exactly that size (the
                        # letterbox feeds the engine's baked input shape); the
                        # frame-edge clamp below is only for the dynamic
                        # PyTorch path. A size mismatch ("input size != max
                        # model size") errors EVERY detect frame. CONTRACT:
                        # re-export the engine after changing yolo_imgsz.
                        if is_trt_engine:
                            runtime_imgsz = yolo_imgsz_cap
                        else:
                            runtime_imgsz = min(max(64, yolo_imgsz_cap), max(batch_h, batch_w))
                        results = shared_model(
                            frames_to_infer, conf=batch_conf_floor, imgsz=runtime_imgsz,
                            classes=sorted(vehicle_class_ids), max_det=max_detections_per_frame,
                            verbose=False, stream=False,
                        )
                        for i, result in enumerate(results):
                            meta_idx = inference_indices[i]
                            meta = batch_meta[meta_idx]
                            boxes_data = result.boxes.data.cpu().numpy()
                            x_off, y_off = meta.get("crop_offsets", (0, 0))
                            detector = meta["core"].detector
                            formatted_dets = []
                            # Detection telemetry (debug): split WHERE detections
                            # are lost so a free-lane vanish is attributable to
                            # (a) the model found few, (b) class/conf floor cut
                            # them, (c) ROI dropped them, or (d) the cap clipped
                            # them -- instead of guessing between association vs
                            # detection. Logged at DEBUG to stay out of steady-state.
                            _n_raw = 0
                            _n_vehicle_conf = 0
                            for row in boxes_data:
                                _n_raw += 1
                                rx1, ry1, rx2, ry2, conf, cls_id = row
                                # Restrict to vehicle classes (parity with DetectionEngine.detect)
                                if int(cls_id) not in vehicle_class_ids:
                                    continue
                                # Preserve low-confidence recovery evidence; it
                                # cannot spawn tracks in TrackingManager.
                                if float(conf) < batch_conf_floor:
                                    continue
                                _n_vehicle_conf += 1
                                bbox = (rx1 + x_off, ry1 + y_off, rx2 + x_off, ry2 + y_off)
                                # ROI filtering (parity with DetectionEngine.detect)
                                if not detector.is_in_roi(np.array(bbox)):
                                    continue
                                formatted_dets.append((bbox, cls_id, conf))
                            # Audit #3: cap detections per frame by confidence
                            # so busiest scenes (314+ boxes on sample traffic)
                            # do not pin the worker on serialize / ws broadcast.
                            # Sort is in-place; slicing keeps top-N.
                            _n_after_roi = len(formatted_dets)
                            if max_detections_per_frame > 0 and len(formatted_dets) > max_detections_per_frame:
                                formatted_dets.sort(key=lambda d: d[2], reverse=True)
                                formatted_dets = formatted_dets[:max_detections_per_frame]
                            _n_capped = len(formatted_dets)  # true post-cap count, pre-postprocess
                            # Post-NMS cleanup: drop implausible geometry (thin/
                            # elongated lane-marker false positives) and merge
                            # same-class SPLIT detections (a truck seen as cab +
                            # trailer) so one vehicle is not counted twice.
                            # Conservative by default: gap-merge OFF (merge_gap_px=0)
                            # and a strong IoU (0.5) so DISTINCT cars driving close
                            # together are NOT grouped into one box. Tune via the
                            # `detection_postprocess` config block.
                            _pp = config.get("detection_postprocess", {}) or {}
                            if _pp.get("enabled", True):
                                formatted_dets = postprocess_detections(
                                    formatted_dets,
                                    max_aspect=float(_pp.get("max_aspect", 6.0)),
                                    min_dim=float(_pp.get("min_dim", 6.0)),
                                    merge_iou=float(_pp.get("merge_iou", 0.50)),
                                    merge_gap_px=float(_pp.get("merge_gap_px", 0.0)),
                                    merge_gap_classes=set(
                                        _pp.get("merge_gap_classes", []) or []
                                    ),
                                )
                            # Detection-quality funnel (dec-2026): cumulative
                            # counters persist where detections are lost
                            # (geometry filter, split merge, per-frame cap)
                            # so detector tuning has DB evidence instead of
                            # DEBUG-only "det frame=" lines.
                            metrics_obj.dets_raw += _n_raw
                            metrics_obj.dets_after_roi += _n_after_roi
                            metrics_obj.dets_postproc += len(formatted_dets)
                            if meta["frame_index"] % 25 == 0:
                                # Detection reachability probe: the furthest-right
                                # detection center (post-ROI). If a feed's detections
                                # never pass ~0.66 here, the MODEL isn't firing at the
                                # periphery (detection-reachability problem); if they
                                # reach ~0.9+, the periphery IS being detected and the
                                # vanish is elsewhere (tracking/association).
                                _xmax = 0.0
                                if formatted_dets and frame is not None:
                                    _fh2, _fw2 = frame.shape[:2]
                                    for _dd in formatted_dets:
                                        _db = _dd[0]
                                        if len(_db) == 4 and _fw2:
                                            _xmax = max(
                                                _xmax,
                                                ((_db[0] + _db[2]) / 2.0) / _fw2,
                                            )
                                logger.debug(
                                    f"[Worker {worker_id}][{meta['feed_id']}] det frame={meta['frame_index']} "
                                    f"raw={_n_raw} vehicle_conf={_n_vehicle_conf} after_roi={_n_after_roi} "
                                    f"xmax={_xmax:.2f} "
                                    f"capped={_n_capped} postproc={len(formatted_dets)} cap={max_detections_per_frame}"
                                )
                            batch_detections_map[meta_idx] = [d for d in formatted_dets if int(d[1]) not in vru_class_ids]
                            batch_vru_map[meta_idx] = [d for d in formatted_dets if int(d[1]) in vru_class_ids] if vru_enabled else []
                            # Hard-negative mining: capture this frame when it
                            # carries uncertain-band detections (pure-predicate
                            # decision + cooldown/cap inside). Runs here because
                            # the RAW pixels and the post-filter detection list
                            # only coexist in this worker.
                            _capture_hard_negative(
                                meta.get("frame"), formatted_dets,
                                meta["feed_id"], meta["frame_index"],
                                config, db_queue,
                            )
                            # VRU activation (#7): class IDs 0/1 detected via the
                            # config class list; vru_service.frame_stats consumes the
                            # split-out VRU dets after tracking (see below).
                    except Exception as e:
                        batch_inference_failed = True
                        logger.error(f"[Worker {worker_id}] Batch inference failed: {e}")
                        # A CUDA-fatal error (illegal address / OOM) means the
                        # device context is poisoned -- the per-frame fallback
                        # below would fail identically on every frame. Exit so
                        # the watchdog respawns a fresh worker.
                        if _is_cuda_fatal(str(e)):
                            _exit_worker_fatal(worker_id, "*batch*", str(e))
                    finally:
                        _stage_totals["batch_infer"] += time.perf_counter() - _t_infer

                # Tracking & output
                for i, meta in enumerate(batch_meta):
                    # Per-item fault isolation (audit finding #8): a single bad
                    # frame -- a malformed bbox hitting monitor.update_vehicles,
                    # a Re-ID call throwing -- must not abort the loop and drop
                    # the frames from *other feeds* that share this batch. We
                    # still always forward the raw frame bytes downstream so the
                    # stream never stalls (see finally-bypass below), but a
                    # detection/tracking exception only costs that one frame.
                    try:
                        core = meta["core"]
                        monitor = meta["monitor"]
                        metrics_obj = meta["metrics"]
                        frame = meta["frame"]
                        f_idx = meta["frame_index"]

                        if frame is None:
                            # Skip-frames (and any lane-only frame) are decoded
                            # as None. The raw JPEG (meta["frame_bytes"]) is
                            # still valid and is what gets forwarded, so the
                            # live stream keeps running at the full ingestion
                            # rate instead of 1/(skip_frames+1) (audit #2).
                            # We cannot run detection/tracking on a None frame,
                            # so we forward it as a passthrough and have
                            # _forward_frame re-serialize the persisted live
                            # tracks from core.tracker.vehicle_data -- this
                            # keeps the frontend KPI / bbox overlay stable
                            # between detect refreshes instead of blinking
                            # back to "0 vehicles" every skip cycle.
                            _forward_frame(
                                central_output_queue, meta, metrics_obj, worker_id
                            )
                            continue

                        # When the batched model call itself failed (CUDA OOM,
                        # malformed batch, driver hiccup) we must NOT report an
                        # empty road. Pass external_detections=None so
                        # CoreModule falls back to its own detector -- an outage
                        # is then visible as either a detection or an error,
                        # not as "0 vehicles, free flow" (audit finding #5).
                        if batch_inference_failed:
                            detections: Optional[List] = None
                        else:
                            detections = batch_detections_map.get(i, []) if meta["should_detect"] else []

                        _t_track = time.perf_counter()
                        vis_tracks, lane_bounds, lane_lines = core.detect_and_track(
                            frame, f_idx, external_detections=detections, timestamp=meta.get("timestamp")
                        )

                        # Churn telemetry: NEW track ids per detect frame (per feed).
                        # High new-per-frame while the aggregate vehicles_count stays
                        # flat == tracks vanishing + re-creating (the free-lane vanish).
                        # This is the direct, count-independent measure of the churn.
                        # Also log WHERE new tracks FIRST appear (normalized bbox
                        # center) so the "detected only halfway into the lane" report
                        # is attributable: new tracks at the frame EDGE (x/y near 0/1)
                        # = detection reaches the entry; new tracks ONLY near the
                        # center = the ROI-crop / edge-detectability is cutting them.
                        _feed_key = meta["feed_id"]
                        _prev_ids = _TRACK_IDS_BY_FEED.get(_feed_key, set())
                        _cur_ids = set(vis_tracks.keys()) if vis_tracks else set()
                        _new_ids = _cur_ids - _prev_ids
                        _vanish_ids = _prev_ids - _cur_ids
                        _n_new = len(_new_ids)
                        # Current-frame normalized centers, persisted per feed so we
                        # can report the LAST position of tracks that vanish next
                        # frame (the "detected only halfway to the exit" probe).
                        _center_map: Dict[str, tuple] = {}
                        _frm = frame
                        if vis_tracks and _frm is not None:
                            _fh, _fw = _frm.shape[:2]
                            for _tid, _tr in vis_tracks.items():
                                _tb = _tr.get("bbox")
                                if _tb and len(_tb) == 4 and _fw and _fh:
                                    _center_map[_tid] = (
                                        round(((_tb[0] + _tb[2]) / 2) / _fw, 2),
                                        round(((_tb[1] + _tb[3]) / 2) / _fh, 2),
                                    )
                        _vx, _vy = [], []
                        _prev_centers = _TRACK_CENTERS_BY_FEED.get(_feed_key, {})
                        for _vtid in _vanish_ids:
                            _c = _prev_centers.get(_vtid)
                            if _c:
                                _vx.append(_c[0])
                                _vy.append(_c[1])
                        _TRACK_IDS_BY_FEED[_feed_key] = _cur_ids
                        _TRACK_CENTERS_BY_FEED[_feed_key] = _center_map
                        if f_idx % 25 == 0:
                            _cx, _cy = [], []
                            for _ntid in _new_ids:
                                _c = _center_map.get(_ntid)
                                if _c:
                                    _cx.append(_c[0])
                                    _cy.append(_c[1])
                            logger.debug(
                                f"[Worker {worker_id}][{_feed_key}] churn frame={f_idx} "
                                f"live={len(_cur_ids)} new={_n_new} new_cx={_cx[:8]} new_cy={_cy[:8]} "
                                f"vanish={len(_vanish_ids)} vx={_vx[:8]} vy={_vy[:8]}"
                            )

                        if vis_tracks and meta["first_detect"]:
                            core._first_detection_done = True

                        # Re-ID matching (guarded by config)
                        _stage_totals["track_post"] += time.perf_counter() - _t_track
                        _stage_frames += 1
                        _t_reid = time.perf_counter()
                        if vehicle_det_cfg.get("reid_enabled", True):
                            # Per-frame MATCH budget. With appearance tracking on,
                            # many new tracks carry embeddings every frame, and
                            # each match_or_register for a genuinely new track
                            # pays ~5 synchronous Redis calls (hget + incr + set
                            # + hset + rpush/publish), plus a throttled full
                            # gallery re-pull (~1s) every 30s. Unbounded, that
                            # storm pinned workers to ~1 fps/feed on dense scenes
                            # (130-180 vehicles). Cap attempts per frame; the
                            # remaining unassigned tracks are matched on
                            # subsequent frames as earlier ones get ids.
                            observed_ids = [str(vid) for vid, track in vis_tracks.items()
                                            if track.get("status") == "active"]
                            local_reid_manager.update_active_tracks(meta["feed_id"], observed_ids)
                            local_reid_manager.touch_identities(meta["feed_id"], observed_ids)
                            match_budget = int(vehicle_det_cfg.get("reid_match_budget_per_frame", 6))
                            matched_this_frame = 0
                            for vid, track in vis_tracks.items():
                                vehicle_map = core.vehicle_type_map
                                # global_vehicle_id persists in the tracker's
                                # vehicle_data across frames. Re-running
                                # match_or_register for an already-identified track
                                # every frame causes a Redis round-trip storm
                                # (hget/incr/set/rpush/publish per call) that pins
                                # the worker to ~1 fps/feed. Only match/register
                                # tracks that have not yet been assigned an id.
                                if track.get("status") != "active":
                                    continue
                                if track.get("global_vehicle_id"):
                                    if local_reid_manager.get_global_id(meta["feed_id"], str(vid)):
                                        continue
                                    # Gallery eviction must not leave a permanently stale binding.
                                    track.pop("global_vehicle_id", None)
                                emb = track.get("embedding")
                                if emb is not None:
                                    if matched_this_frame >= match_budget:
                                        # Budget exhausted: defer to next frame.
                                        # Tracks that already got ids this frame
                                        # will skip next frame, so the budget
                                        # keeps cycling through the backlog.
                                        continue
                                    matched_this_frame += 1
                                    global_id = local_reid_manager.match_or_register(
                                        feed_id=meta["feed_id"],
                                        local_id=str(vid),
                                        embedding=np.array(emb),
                                        metadata={
                                            "class_name": vehicle_map.get(
                                                track["class_id"], "unknown"
                                            )
                                        },
                                        confidence=track.get("confidence", 1.0),
                                    )
                                    track["global_vehicle_id"] = global_id
                                else:
                                    mapped_id = local_reid_manager.get_global_id(meta["feed_id"], str(vid))
                                    if mapped_id:
                                        track["global_vehicle_id"] = mapped_id

                        # Persist vehicle rows AFTER global ReID assignment so each
                        # DB write carries the freshly-matched global_vehicle_id
                        # alongside complete kinematics. (Previously done inside
                        # CoreModule.detect_and_track, which runs before this
                        # block -- new tracks were written with global_vehicle_id="".)
                        core._save_vehicle_data(vis_tracks or {})

                        monitor.update_vehicles(vis_tracks)

                        # VRU analysis (#7): per-frame counts + near-miss pairs
                        # between VRU detections and tracked vehicles. Emitted
                        # as a vru_near_miss anomaly at most once per feed per
                        # cooldown window so the incident path cannot storm.
                        vru_frame = None
                        tg_frame = None
                        be_frame = None
                        col_frame = None
                        hw_frame = None
                        if vru_enabled and meta["should_detect"] and not batch_inference_failed:
                            _vru_dets = batch_vru_map.get(i, [])
                            if _vru_dets:
                                vru_frame = vru_frame_stats(
                                    _vru_dets, vis_tracks,
                                    ttc_thresh=float(vru_cfg.get("near_miss_ttc_threshold_sec", 2.0)),
                                    dist_thresh_px=float(vru_cfg.get("near_miss_dist_threshold_px", 60.0)),
                                )
                                _fkey = meta["feed_id"]
                                if vru_frame["near_miss"]:
                                    _VRU_NM_TOTAL_BY_FEED[_fkey] = _VRU_NM_TOTAL_BY_FEED.get(_fkey, 0) + vru_frame["near_miss"]
                                    _now = time.time()
                                    if _now - _VRU_NM_LAST_FIRE_BY_FEED.get(_fkey, 0.0) >= float(vru_cfg.get("feed_cooldown_seconds", 30.0)):
                                        _VRU_NM_LAST_FIRE_BY_FEED[_fkey] = _now
                                        _ev0 = vru_frame["events"][0] if vru_frame["events"] else {}
                                        monitor.anomalies.append({
                                            "type": "vru_near_miss",
                                            "vehicle_id": _ev0.get("vehicle_id"),
                                            "timestamp": _now,
                                            "severity": "Warning",
                                            "details": (
                                                f"Near-miss: {_ev0.get('vru_class', 'vru')} vs vehicle "
                                                f"{_ev0.get('vehicle_id')} ttc={_ev0.get('ttc_sec')}s "
                                                f"dist={_ev0.get('min_dist_px')}px"
                                            ),
                                            "location": None,
                                            # Carries this frame's near-miss pairs
                                            # (capped at vru max_events) so the
                                            # analytics consumer can persist each
                                            # pair to the raw safety_events stream
                                            # (per-pair cooldown) -- the incident
                                            # path stays feed-rate-limited, but
                                            # the conflict-rate record is complete.
                                            "events": vru_frame["events"],
                                        })

                        # Tailgating: same-lane follower closing on a leader with
                        # TTC below threshold. Emitted as a "tailgating" anomaly
                        # at most once per feed per cooldown window (same storm
                        # guard as VRU). analytics_service maps it to a
                        # TAILGATING incident.
                        if tg_enabled and meta["should_detect"] and not batch_inference_failed:
                            tg_frame = tg_frame_stats(
                                vis_tracks,
                                ttc_thresh=float(tg_cfg.get("ttc_threshold_sec", 1.5)),
                                min_closing_px_s=float(tg_cfg.get("min_closing_px_s", 0.5)),
                                max_events=int(tg_cfg.get("max_events", 5)),
                            )
                            _fkey = meta["feed_id"]
                            if tg_frame["tailgating"]:
                                _TG_TOTAL_BY_FEED[_fkey] = _TG_TOTAL_BY_FEED.get(_fkey, 0) + tg_frame["tailgating"]
                                _now = time.time()
                                if _now - _TG_LAST_FIRE_BY_FEED.get(_fkey, 0.0) >= float(tg_cfg.get("feed_cooldown_seconds", 30.0)):
                                    _TG_LAST_FIRE_BY_FEED[_fkey] = _now
                                    _ev0 = tg_frame["events"][0] if tg_frame["events"] else {}
                                    monitor.anomalies.append({
                                        "type": "tailgating",
                                        "vehicle_id": _ev0.get("follower_id"),
                                        "timestamp": _now,
                                        "severity": "Warning",
                                        "details": (
                                            f"Tailgating: follower {_ev0.get('follower_id')} on leader "
                                            f"{_ev0.get('leader_id')} lane {_ev0.get('lane')} "
                                            f"ttc={_ev0.get('ttc_sec')}s gap={_ev0.get('gap_px')}px"
                                        ),
                                        "location": None,
                                    })

                        # Headway: same-lane following distance (steady-state
                        # tailgating's TTC gate never sees). Metrics-only --
                        # no anomalies/incidents (the per-lane distribution
                        # lands in combined_metrics["headway"] and rides
                        # feed_metrics.extra via planning_metrics).
                        if hw_enabled and meta["should_detect"] and not batch_inference_failed:
                            hw_frame = hw_frame_stats(
                                vis_tracks,
                                gap_threshold_px=float(hw_cfg.get("gap_threshold_px", 40.0)),
                                min_speed_px_s=float(hw_cfg.get("min_speed_px_s", 5.0)),
                                max_events=int(hw_cfg.get("max_events", 5)),
                            )
                            _fkey = meta["feed_id"]
                            _HW_TOTAL_BY_FEED[_fkey] = _HW_TOTAL_BY_FEED.get(_fkey, 0) + hw_frame["violations_frame"]

                        # Behavior events: per-vehicle speeding vs speed_limit,
                        # illegal-parking candidates (stationary in a committed
                        # lane), lane-change counts. Speeding/parking emitted as
                        # anomalies at most once per feed per cooldown window
                        # (same storm guard as tailgating); lane changes are
                        # metrics-only. analytics_service maps the anomalies to
                        # SPEEDING / ILLEGAL_PARKING incidents.
                        if be_enabled and meta["should_detect"] and not batch_inference_failed:
                            _fkey = meta["feed_id"]
                            be_frame = be_frame_stats(
                                vis_tracks, meta.get("timestamp") or time.time(),
                                _BE_STATE_BY_FEED.setdefault(_fkey, {}),
                                limit_kmh=float(config.get("speed_limit", 60.0)),
                                margin_kmh=float(be_cfg.get("speeding_margin_kmh", 5.0)),
                                min_stationary_sec=float(be_cfg.get("parking_min_stationary_sec", 300.0)),
                                stopped_speed_kmh=float(config.get("behavior_analysis", {}).get("stopped_speed_threshold_kmh", config.get("stopped_speed_threshold_kmh", 5.0))),
                                lane_change_min_seen=int(be_cfg.get("lane_change_min_seen_frames", 10)),
                                max_events=int(be_cfg.get("max_events", 5)),
                            )
                            _tot = _BE_TOTAL_BY_FEED.setdefault(_fkey, {"speeding": 0, "parking": 0, "lane_changes": 0})
                            _last = _BE_LAST_BY_FEED.setdefault(_fkey, {})
                            _now = time.time()
                            if be_frame["n_speeding"]:
                                _tot["speeding"] += be_frame["n_speeding"]
                                if _now - _last.get("speeding", 0.0) >= float(be_cfg.get("speeding_cooldown_seconds", 60.0)):
                                    _last["speeding"] = _now
                                    _e = be_frame["speeding"][0]
                                    monitor.anomalies.append({
                                        "type": "speeding",
                                        "vehicle_id": _e.get("vehicle_id"),
                                        "timestamp": _now,
                                        "severity": "Warning",
                                        "details": (
                                            f"Speeding: vehicle {_e.get('vehicle_id')} at "
                                            f"{_e.get('speed_kmh')} km/h (limit {_e.get('limit_kmh')}) "
                                            f"lane {_e.get('lane')}"
                                        ),
                                        "location": None,
                                    })
                            if be_frame["n_parking"]:
                                _tot["parking"] += be_frame["n_parking"]
                                if _now - _last.get("parking", 0.0) >= float(be_cfg.get("parking_cooldown_seconds", 300.0)):
                                    _last["parking"] = _now
                                    _e = be_frame["parking"][0]
                                    monitor.anomalies.append({
                                        "type": "illegal_parking",
                                        "vehicle_id": _e.get("vehicle_id"),
                                        "timestamp": _now,
                                        "severity": "Warning",
                                        "details": (
                                            f"Illegal parking: vehicle {_e.get('vehicle_id')} stationary "
                                            f"{_e.get('parked_sec')}s in lane {_e.get('lane')}"
                                        ),
                                        "location": None,
                                    })
                            if be_frame["n_lane_changes"]:
                                _tot["lane_changes"] += be_frame["n_lane_changes"]

                        # Collision detection: overlapping vehicle tracks with a
                        # hard-brake or stopped signature. Emitted as a
                        # "collision" anomaly (severity Critical) at most once
                        # per feed per cooldown window; analytics_service maps
                        # it to an ACCIDENT incident.
                        if col_enabled and meta["should_detect"] and not batch_inference_failed:
                            col_frame = col_frame_stats(
                                vis_tracks,
                                iou_thresh=float(col_cfg.get("iou_threshold", 0.35)),
                                brake_accel_mps2=float(col_cfg.get("brake_accel_mps2", -2.0)),
                                stopped_speed_kmh=float(config.get("behavior_analysis", {}).get("stopped_speed_threshold_kmh", config.get("stopped_speed_threshold_kmh", 5.0))),
                                max_events=int(col_cfg.get("max_events", 3)),
                            )
                            _fkey = meta["feed_id"]
                            if col_frame["n"]:
                                _COL_TOTAL_BY_FEED[_fkey] = _COL_TOTAL_BY_FEED.get(_fkey, 0) + col_frame["n"]
                                _now = time.time()
                                if _now - _COL_LAST_FIRE_BY_FEED.get(_fkey, 0.0) >= float(col_cfg.get("feed_cooldown_seconds", 120.0)):
                                    _COL_LAST_FIRE_BY_FEED[_fkey] = _now
                                    _e = col_frame["collisions"][0]
                                    monitor.anomalies.append({
                                        "type": "collision",
                                        "vehicle_id": _e["vehicles"][0] if _e["vehicles"] else None,
                                        "timestamp": _now,
                                        "severity": "Critical",
                                        "details": (
                                            f"Collision: vehicles {_e['vehicles']} overlapping "
                                            f"iou={_e['iou']} lane {_e['lane']} ({_e['kind']})"
                                        ),
                                        "location": None,
                                    })

                        # Merge operational metrics with traffic analytics
                        _stage_totals["reid"] += time.perf_counter() - _t_reid
                        _t_fwd = time.perf_counter()
                        combined_metrics = metrics_obj.to_dict()
                        combined_metrics.update(monitor.get_metrics())
                        if vru_enabled:
                            _fkey = meta["feed_id"]
                            combined_metrics["vru"] = {
                                "counts": vru_frame["counts"] if vru_frame else {},
                                "near_miss_frame": vru_frame["near_miss"] if vru_frame else 0,
                                "near_miss_total": _VRU_NM_TOTAL_BY_FEED.get(_fkey, 0),
                            }
                        if tg_enabled:
                            _fkey = meta["feed_id"]
                            combined_metrics["tailgating"] = {
                                "pairs": tg_frame["pairs"] if tg_frame else 0,
                                "tailgating_frame": tg_frame["tailgating"] if tg_frame else 0,
                                "tailgating_total": _TG_TOTAL_BY_FEED.get(_fkey, 0),
                                "events": tg_frame["events"] if tg_frame else [],
                            }
                        if be_enabled:
                            _fkey = meta["feed_id"]
                            _tot = _BE_TOTAL_BY_FEED.get(_fkey, {})
                            combined_metrics["behavior_events"] = {
                                "speeding_frame": be_frame["n_speeding"] if be_frame else 0,
                                "speeding_total": _tot.get("speeding", 0),
                                "parked_now": be_frame["parked_now"] if be_frame else 0,
                                "parking_total": _tot.get("parking", 0),
                                "lane_changes_frame": be_frame["n_lane_changes"] if be_frame else 0,
                                "lane_changes_total": _tot.get("lane_changes", 0),
                                "lane_changes_by_lane": be_frame["lane_changes_by_lane"] if be_frame else {},
                                "events": {
                                    "speeding": be_frame["speeding"] if be_frame else [],
                                    "parking": be_frame["parking"] if be_frame else [],
                                    "lane_changes": be_frame["lane_changes"] if be_frame else [],
                                },
                            }
                        if col_enabled:
                            _fkey = meta["feed_id"]
                            combined_metrics["collision"] = {
                                "pairs": col_frame["pairs"] if col_frame else 0,
                                "overlaps": col_frame["overlaps"] if col_frame else 0,
                                "collisions_frame": col_frame["n"] if col_frame else 0,
                                "collisions_total": _COL_TOTAL_BY_FEED.get(_fkey, 0),
                                "events": col_frame["collisions"] if col_frame else [],
                            }
                        if hw_enabled:
                            _fkey = meta["feed_id"]
                            combined_metrics["headway"] = {
                                "following_pairs": hw_frame["following_pairs"] if hw_frame else 0,
                                "violations_frame": hw_frame["violations_frame"] if hw_frame else 0,
                                "violations_total": _HW_TOTAL_BY_FEED.get(_fkey, 0),
                                "mean_gap_px": hw_frame["mean_gap_px"] if hw_frame else None,
                                "lanes": hw_frame["lanes"] if hw_frame else {},
                                "events": hw_frame["events"] if hw_frame else [],
                            }
                        # Turning movements: per-feed aggregate owned by
                        # CoreModule (classification runs once per track at
                        # expiry). Empty dict when disabled/unavailable, so
                        # the merge is unconditional.
                        _mv_metrics = core.movement_metrics()
                        if _mv_metrics:
                            combined_metrics["movements"] = _mv_metrics

                        metrics_obj.mark_frame()  # increments frames_processed AND records rolling fps

                        # NORMALIZED wire contract: the frontend multiplies bbox
                        # values by canvas size, so ship 0..1 coords (audit
                        # 2026-08-24 — pixel-space boxes rendered off-canvas).
                        _fh, _fw = frame.shape[:2]
                        _FRAME_DIMS_BY_FEED[meta["feed_id"]] = (_fw, _fh)
                        serialized_v = serialize_tracked_vehicles(
                            vis_tracks, vehicle_type_map=core.vehicle_type_map,
                            norm_width=_fw, norm_height=_fh,
                        )

                        extra = {"ts": meta.get("timestamp")}
                        try:
                            # Lane geometry (normalized 0-1): forwarded so the
                            # frontend can render lane-flow overlays client-side
                            # instead of the dead toggle it used to be. Present
                            # only when lane detection produced lines; the
                            # result processor ships it as the "ln" payload key.
                            if lane_lines or lane_bounds:
                                h, w = frame.shape[:2]
                                extra["ln"] = {
                                    "lines": [
                                        [float(x1) / w, float(y1) / h, float(x2) / w, float(y2) / h]
                                        for (x1, y1, x2, y2) in (lane_lines or [])
                                    ],
                                    "bounds": [float(b) / w for b in (lane_bounds or [])],
                                }
                        except Exception:
                            # Lane metadata is best-effort; never fail the frame.
                            pass

                        try:
                            # RedisStreamQueue uses put(), not put_nowait()
                            # Option A (zero-SHM-race): forward the decoded frame
                            # bytes instead of the SHM segment ref. The frame data
                            # is copied out of shared memory here, so the segment
                            # is released immediately (see finally block) and the
                            # result processor never touches SHM. This eliminates
                            # the ~14% read-failure race where a segment could be
                            # recycled under the async result reader.
                            central_output_queue.put(
                                (meta["feed_id"], f_idx, meta["frame_bytes"], combined_metrics, serialized_v, extra),
                                timeout=0.05
                            )
                            logger.debug(
                                f"[Worker {worker_id}] Pushed result for {meta['feed_id']} "
                                f"frame {f_idx} to central_output"
                            )
                        except queue.Full:
                            metrics_obj.frames_dropped += 1
                            metrics_obj.drops_output_full += 1
                        finally:
                            _stage_totals["forward"] += time.perf_counter() - _t_fwd
                    except Exception as e:
                        # One frame's detection/tracking/ReID blew up. Record it
                        # and keep going so sibling feeds in this batch are not
                        # silently dropped. Still attempt to forward the raw
                        # bytes so the stream does not stall on a single bad
                        # frame.
                        logger.error(
                            f"[Worker {worker_id}] Frame {meta.get('frame_index')} for "
                            f"{meta.get('feed_id')} failed processing: {e}",
                            exc_info=True,
                        )
                        m_obj = meta.get("metrics")
                        if m_obj:
                            m_obj.errors += 1
                        try:
                            _forward_frame(
                                central_output_queue, meta, m_obj, worker_id
                            )
                        except Exception:
                            pass

                now = time.time()
                if now - last_metrics_log > 30.0:
                    for fid, m in metrics_map.items():
                        logger.info(f"[Worker {worker_id}][{fid}] METRICS: {json.dumps(m.to_dict())}")
                    # Stage-timing attribution: ms/frame per stage over the
                    # same 30s window. shm_read_decode+batch_infer+track_post
                    # +reid+forward ~= wall time per PROCESSED frame; the gap
                    # vs 1/fps is idle/queue-wait (expected under low load).
                    if _stage_frames > 0:
                        _per = {k: round(v / _stage_frames * 1000.0, 1) for k, v in _stage_totals.items()}
                        logger.info(
                            f"[Worker {worker_id}] STAGE-TIMINGS (ms/frame over window, "
                            f"frames={_stage_frames}): {_per}"
                        )
                        _stage_totals = {k: 0.0 for k in _stage_totals}
                        _stage_frames = 0
                    last_metrics_log = now

            except Exception as e:
                logger.error(f"[Worker {worker_id}] Error processing batch: {e}", exc_info=True)

            finally:
                # ACK all messages and release SHM segments.
                # Option A: the frame bytes were copied out and forwarded to
                # central_output, so every segment we touched is now safe to
                # release back to the pool here -- including forwarded refs.
                # The result processor consumes the copied bytes and never
                # reads SHM, so there is no longer any reason to hold a
                # forwarded segment in-flight (that hold was the source of the
                # ~14% read-failure race).
                for meta_item in batch_meta:
                    msg_id = meta_item.get("msg_id")
                    slot_q_ref = meta_item.get("slot_q")
                    if msg_id and slot_q_ref and hasattr(slot_q_ref, "ack") and msg_id not in acked_msgs:
                        try:
                            slot_q_ref.ack(msg_id)
                        except Exception:
                            pass

                    shm_ref = meta_item.get("shm_ref")
                    if shm_ref and frame_buffer:
                        try:
                            frame_buffer.release(shm_ref)
                        except Exception:
                            m_obj = meta_item.get("metrics")
                            if m_obj:
                                m_obj.shm_leaks += 1
                            pass

    except Exception as e:
        logger.error(f"[Worker {worker_id}] Fatal error: {e}", exc_info=True)

    finally:
        if local_reid_manager:
            logger.debug(f"[Worker {worker_id}] Shutting down local ReID manager...")
            try:
                local_reid_manager.shutdown()
            except Exception as e:
                logger.error(f"[Worker {worker_id}] Error shutting down ReID manager: {e}")

        for feed_id, cm in core_modules.items():
            try:
                cm.cleanup()
            except Exception as e:
                logger.error(f"[Worker {worker_id}] Error cleaning up CoreModule for {feed_id}: {e}")