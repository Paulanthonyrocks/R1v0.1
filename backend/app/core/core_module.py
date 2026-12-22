import copy
import cv2
import logging
import time
import math
import numpy as np
import torch
import queue
import threading
from collections import deque
from typing import Dict, List, Tuple, Optional, Any, TypedDict
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor


# Modular components
from .detection import DetectionEngine
from .tracking import TrackingManager
from .transforms import CoordinateTransformer
from ..utils.polygons import pixel_polygon

# Perception-quality helpers (#6): temporal fusion, camera-motion compensation,
# multi-scale crops. Pure modules; guarded like the imports above.
try:
    from ..services.temporal_fusion import fuse_detections
    from ..services.motion_comp import GlobalMotionEstimator, adjust_velocity
    from ..services.multiscale import select_crop_regions, offset_box, merge_detections
except Exception:
    fuse_detections = None
    GlobalMotionEstimator = None
    adjust_velocity = None
    select_crop_regions = offset_box = merge_detections = None

# License-plate OCR helpers (pure stdlib): confidence-weighted multi-read
# aggregation + acceptance gating. Guarded like the blocks above.
try:
    from ..services.plate_ocr import (
        PlateTrackAggregator,
        compute_sharpness,
        should_accept_plate_read,
        upscale_plate_crop,
    )
except Exception:
    PlateTrackAggregator = None
    compute_sharpness = None
    should_accept_plate_read = None
    upscale_plate_crop = None

# Turning movements (pure stdlib, guarded like the perception-quality
# imports): the sampler rides the tracker's persistent track dict and
# classify_trajectory runs once per track at on_track_expired.
try:
    from ..services.movements import (
        sample_trajectory, classify_trajectory, MOVEMENTS,
    )
except Exception:  # pragma: no cover - standalone/test import context
    sample_trajectory = classify_trajectory = None
    MOVEMENTS = ()

# Utility imports
try:
    from ..utils.image_processing import LicensePlatePreprocessor
    from ..utils.lane_detection import process_frame_for_lanes, get_lane_boundaries_from_lines
    from ..utils.local_ocr import LocalOCR
    from ..ml.reid_model import ReIDEmbedder
except ImportError:
    logging.getLogger("app.ml").error(
        "Error importing utils for CoreModule. System functionality may be limited."
    )
    LicensePlatePreprocessor = None
    process_frame_for_lanes = None
    get_lane_boundaries_from_lines = None
    ReIDEmbedder = None

logger = logging.getLogger("app.ml")

# Sentinel for _roi_px cache misses (None is a valid cached value: no ROI).
_UNSET = object()


class OCRQueueFull(Exception):
    """Raised when the bounded OCR executor's pending queue is at capacity."""

class _BoundedThreadPoolExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor with a hard cap on the *pending* (queued, not yet
    running) task count.

    The stock executor has an unbounded work queue: under a burst of OCR
    submissions the queue grows without limit, the 2 worker threads can never
    keep up, and memory/latency climb until OCR is minutes behind (and the
    queued jobs hold references to frame buffers). Capping the pending queue
    turns overload into a clean drop: the caller's dedup logic re-submits the
    track on a later frame, so a skipped plate is simply re-attempted rather
    than stacked.
    """

    def __init__(self, max_workers: int = 2, max_queue: int = 64, **kwargs):
        super().__init__(max_workers=max_workers, **kwargs)
        self._max_queue = max(1, int(max_queue))

    def submit(self, fn, *args, **kwargs):
        # _work_queue is the base class's deque-backed queue.Queue; qsize() is
        # available on queue.Queue. We reject rather than block so the producer
        # (detect_and_track) keeps its real-time cadence.
        if self._work_queue.qsize() >= self._max_queue:
            raise OCRQueueFull("ocr pending queue at capacity")
        return super().submit(fn, *args, **kwargs)


class TrackData(TypedDict, total=False):
    """Type definition for vehicle track metadata."""
    bbox: List[float]
    centroid: List[float]
    status: str
    prev_status: str
    speed: float
    _raw_speed_kmh: Optional[float]
    last_reid_speed: float
    embedding: Optional[np.ndarray]
    last_reid_update: int
    last_reid_attempt: int
    ground_coordinates: Optional[Tuple[float, float]]
    prev_ground_pos: Optional[Tuple[float, float]]
    prev_t: float
    confidence: float
    class_id: int
    license_plate: str
    lane: int
    last_seen: float
    global_vehicle_id: str


class CoreModule:
    def __init__(
        self,
        feed_id: str,
        model_path: str,
        config: Dict,
        fps: int,
        db_queue: Any,
        gemini_api_key: Optional[str] = None,
        model_type: str = "yolo",
        preloaded_model: Optional[Any] = None,
        preloaded_reid: Optional[Any] = None,
        device: Optional[str] = None,
    ):
        """
        Core processing module for a single video feed.
        Handles detection, tracking, ReID, and metadata extraction.

        Args:
            feed_id: Unique identifier for the video stream.
            model_path: Path to the detection model weights.
            config: System configuration dictionary.
            fps: Frames per second of the input stream.
            db_queue: Queue for sending vehicle data to the database.
            gemini_api_key: API key for Gemini OCR (optional).
            model_type: Type of detection model (e.g., 'yolo').
            preloaded_model: Pre-loaded model instance to avoid reloading.
            preloaded_reid: Pre-loaded ReID model instance.
            device: Explicit device to use (e.g., 'cuda:0', 'cuda:1', 'cpu'). 
                    Required when preloaded_model is provided to ensure device alignment.
        """
        self.feed_id = feed_id
        self.config = copy.deepcopy(config)
        self.fps = fps
        # Measured detect rate (EWMA of 1/dt over processed frames). Config
        # fps is a target; under skip_frames / SHM shedding the real rate is
        # far lower, and px/frame motion must be scaled by the REAL rate.
        self._measured_fps = float(fps or 30.0)
        self._last_frame_time: Optional[float] = None
        self.db_queue = db_queue
        self.gemini_api_key = gemini_api_key
        self.model_type = model_type

        # 1. Configuration sections
        v_cfg = self.config.get("vehicle_detection", {})
        b_cfg = self.config.get("behavior_analysis", {})
        l_cfg = self.config.get("lane_detection", {})

        # Configurable vehicle type mapping
        self.vehicle_type_map = v_cfg.get("vehicle_type_map", {
            0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 5: "bus", 7: "truck",
        })

        self.project_root = Path(self.config.get("project_root_dir", ""))
        self.model_path = (
            Path(model_path)
            if Path(model_path).is_absolute()
            else self.project_root / model_path
        )

        # 2. Thresholds & Params
        self.confidence_threshold = v_cfg.get("confidence_threshold", 0.4)
        self.proximity_threshold = v_cfg.get("proximity_threshold", 60)
        self.predict_timeout = v_cfg.get("predict_timeout", 0.4)
        self.max_active_tracks = v_cfg.get("max_active_tracks", 50)

        # 3. Modular engines
        # If device is explicitly provided (e.g., by worker for multi-GPU alignment),
        # use it. Otherwise fall back to auto-detection.
        if device is not None:
            self.device = device
            logger.info(f"[{self.feed_id}] Using explicit device: {device}")
        else:
            self.device = self._check_gpu_availability()
        self.detector = DetectionEngine(
            str(self.model_path), self.config, self.device, preloaded_model=preloaded_model
        )
        self.detector.load_model()

        res = v_cfg.get("frame_resolution", [640, 480])
        self.roi_polygon_points = self.config.get("roi_processing", {}).get("polygon_points", None)
        # Memoized pixel polygon for per-frame / per-track hot paths
        # (_preprocess_frame, _assign_lane_band). Keyed on (w, h) so a
        # resolution change re-coerces; assigning roi_polygon_points
        # (init or update_config) resets the cache. Both hot paths run per
        # detect frame / per track, so skipping re-coercion of the same wire
        # polygon every call is a pure win (see ROI-load audit).
        self._roi_px_cache: Dict[Tuple[int, int], Optional[np.ndarray]] = {}
        self._roi_px(res[0], res[1])
        # Lane bands (position-derived lane ids). Nothing in the pipeline
        # assigns track["lane"] -- CV lane detection is disabled and its
        # boundaries are unconsumed -- so every vehicle rode lane=-1 and
        # per-lane analytics + wrong-way judging stayed dark. Splitting the
        # ROI x-range (or frame width when no ROI) into N vertical bands
        # gives stable, calibration-free lane ids 0..N-1 that LaneCalibrator
        # and SafetyMonitor consume unchanged. -1 still means unknown/off.
        _lb_cfg = self.config.get("lane_bands", {})
        self.lane_bands_enabled = _lb_cfg.get("enabled", True)
        self.lane_bands_n = max(1, int(_lb_cfg.get("num_bands", 3)))
        # Per-track lane hysteresis (Sep-09: the two-way verdict flapped
        # True<->False per band over minutes on perspective feeds -- bands
        # straddle real lanes, so a boundary-riding vehicle flickers bands
        # every frame and feeds noisy vectors to the calibrator). A lane
        # change only commits after this many CONSECUTIVE frames disagreeing;
        # single-frame flicker never reaches track["lane"]. Missing bbox
        # (occlusion) leaves the committed lane untouched by construction.
        self.lane_hysteresis_frames = max(1, int(_lb_cfg.get("hysteresis_frames", 3)))
        self._lane_votes: Dict[str, list] = {}
        # Pass exclusion zones through so DetectionEngine actually filters
        # them (audit finding #7) -- previously only the polygon reached the
        # detector and exclusion_zones were dead config.
        self.detector.initialize_roi(
            res,
            self.roi_polygon_points,
            self.config.get("roi_processing", {}).get("exclusion_zones", []),
        )
        self._initialize_roi_mask(res)

        self.tracker = TrackingManager(self.config, self.fps, feed_id=self.feed_id)
        # Track-close hook: enqueue a per-track lifecycle summary when a
        # track expires (timeout or cap cull). Feeds the track_summaries
        # table via the DB writer; behavioral analytics then read one row
        # per track instead of re-scanning per-frame vehicle_tracks rows.
        self.tracker.on_track_expired = self._on_track_expired

        calib_cfg = v_cfg.get("calibration", {})
        self.transformer = CoordinateTransformer(calib_cfg)
        # If the transformer has no usable homography, ground-plane speed is
        # impossible. Don't leave this silent -- the previous behavior reported
        # speed=0.0 for every vehicle, which pinned congestion ~75/100 and made
        # the KPI claim a gridlock that wasn't real. Surface it at startup.
        if not self.transformer.is_calibrated:
            logger.warning(
                f"[{self.feed_id}] Camera UNCALIBRATED: no perspective homography "
                f"available. Speed will be reported as UNCALIBRATED (null), not 0 "
                f"km/h. Provide calibration image_points/world_points or a valid "
                f"matrix_path in feed config to enable km/h speed."
            )

        # 4. State & Helpers
        self.reid_embedder = preloaded_reid or (
            ReIDEmbedder(self.config) if v_cfg.get("reid_enabled", True) else None
        )
        self.ocr_executor = None
        self.ocr_results_queue: queue.Queue = queue.Queue(maxsize=100)

        # Persistent state for tracking across frames
        self._first_detection_done = False
        self._last_db_save_times: Dict[str, float] = {}
        self._last_queue_warn_time = 0.0

        self.last_detected_lane_lines = None
        self.cached_lane_boundaries: list = []
        self.last_lane_detection_time = 0.0
        # `detection_interval_seconds` is the WALL-CLOCK throttle on the
        # expensive lane-CV recompute (real-time cadence). It is deliberately
        # NOT frame-counted -- that is inference_worker's `frame_interval`
        # (see inference_worker.py lane admission gate), which only forces a
        # decode so lane detection *can* run. Keep the two distinct (audit #6).
        # Old key `detection_interval` is read as a fallback for one release.
        _raw_interval = l_cfg.get("detection_interval_seconds", l_cfg.get("detection_interval", 1.0))
        self.lane_detection_interval = float(_raw_interval)
        if "detection_interval" in l_cfg:
            logger.warning(
                "lane_detection.detection_interval is deprecated; "
                "use lane_detection.detection_interval_seconds instead."
            )

        # 5. Behavior & Speed
        # NOTE: these keys live under `behavior_analysis:` in config.yaml.
        # A prior refactor read the WRONG key names (speed_limit_kmh /
        # acceleration_threshold_mps2 / speed_smoothing_factor), so every one
        # fell through to its default and silently ignored the operator-tuned
        # values. The only behavioural knobs read correctly are
        # stopped_speed_threshold_kmh (same name) and speed_limit (a
        # backwards-compatible alias the .get() accepts).
        # calibration_monitor.py has its OWN homography_matrix (local var) and
        # is unaffected by the key names here.
        self.pixels_per_meter = config.get("pixels_per_meter", 30)  # top-level key, default 30 (config.yaml)
        self.ewma_alpha = b_cfg.get("ewma_alpha", 0.3)              # was 'speed_smoothing_factor' (nonexistent)
        self.accel_threshold_mps2 = b_cfg.get("accel_threshold_mps2", 2.0)  # was 'acceleration_threshold_mps2'
        self.stopped_speed_threshold_kmh = b_cfg.get("stopped_speed_threshold_kmh", 5.0)
        # False-hard-braking guards (traffic_monitor consumes acceleration for the
        # "Sudden deceleration" anomaly). A raw per-frame speed delta flags a
        # "hard brake" from (a) slow-crawl decel, (b) frame-closeness noise, and
        # (c) track-churn spikes. These tune how far we trust that signal.
        self.min_speed_for_accel_kmh = float(b_cfg.get("min_speed_for_accel_kmh", 15.0))
        self.min_accel_dt_seconds = float(b_cfg.get("min_accel_dt_seconds", 0.15))
        self.min_physical_accel_mps2 = float(b_cfg.get("min_physical_accel_mps2", -15.0))

        # Perception-quality state (#6): temporal fusion history, multi-scale
        # gate, camera-motion estimator (lazy cv2; None when unavailable).
        self._tf_cfg = config.get("temporal_fusion", {}) or {}
        self._tf_history: List[list] = []
        self._ms_cfg = config.get("multi_scale", {}) or {}
        self._cm_cfg = config.get("camera_motion", {}) or {}
        self._motion_est = None

        # Turning movements: sampler knobs + per-feed aggregate state. The
        # aggregate lives here (one CoreModule per feed) and is read by
        # the inference worker's per-frame metrics merge. "mv_path" is
        # stripped from the track dict at expiry so a recycled id can't
        # inherit a path.
        self._mv_cfg = config.get("turning_movements", {}) or {}
        self._mv_enabled = bool(self._mv_cfg.get("enabled", True)) and sample_trajectory is not None
        self._mv_counts: Dict[str, int] = {m: 0 for m in MOVEMENTS}
        self._mv_lane_counts: Dict[str, int] = {}
        self._mv_total = 0
        self._mv_recent: List[Dict[str, Any]] = []
        if self._cm_cfg.get("compensation_enabled", True) and GlobalMotionEstimator is not None:
            try:
                self._motion_est = GlobalMotionEstimator(
                    max_points=int(self._cm_cfg.get("max_feature_points", 200)),
                    min_motion_px=float(self._cm_cfg.get("min_motion_px_per_frame", 0.5)),
                )
            except Exception:
                self._motion_est = None
        # Camera-motion cadence: run the sparse optical-flow estimate only
        # every Nth frame; on off-frames motion stays None and track
        # velocities are left untouched. Pole-shake feeds can burn ~10-15 ms
        # per frame on goodFeaturesToTrack + PyrLK even when the camera is
        # static, so a stride of 2-4 is the single biggest track_post win
        # after reid_assoc. Default 1 = every frame (no behaviour change).
        self._cm_stride = max(1, int(self._cm_cfg.get("compensation_frame_stride", 1) or 1))
        self._cm_frame_counter = 0

        # Session Metrics
        # 300 frames is NOT 5 minutes: the deque holds the most recent 300
        # *processed* frames. At a typical inference rate of 15+ FPS that is
        # ~20s of history; at 30 FPS it is ~10s. (Prior comment assumed 1 FPS.)
        self._homography_fallback_warned = False

        self.preprocessor = None
        self.local_ocr = None
        self.last_activity = 0.0
        self._reid_updates_this_frame = 0  # Per-frame budget control
        self._lock = threading.RLock()

        # OCR submission de-duplication. Without this, every active track with
        # confidence > 0.7 re-submits an OCR job on *every frame* (line ~682),
        # so N vehicles at F FPS produce up to N*F concurrent submissions for
        # the same plate. Combined with the previously-unbounded executor that
        # let the pending queue grow without limit. Tracking in-flight track
        # ids bounds work to at most one pending OCR per vehicle; a plate is
        # re-submitted only after the prior one finishes (so it still refreshes).
        self._ocr_in_flight: set = set()
        self._ocr_lock = threading.Lock()
        self._ocr_max_pending = self.config.get("ocr_engine", {}).get("max_pending_jobs", 64)
        # Per-track plate-read aggregation (confidence-weighted voting) so one
        # bad EasyOCR read can't overwrite a good plate. See app/services/plate_ocr.py.
        self._plate_aggregator = (
            PlateTrackAggregator(
                max_reads=int(self.config.get("ocr_engine", {}).get("plate_max_reads", 10))
            )
            if PlateTrackAggregator is not None
            else None
        )

        if self.config.get("ocr_engine", {}).get("enabled", False):
            self._init_ocr()

    def _check_gpu_availability(self) -> str:
        """
        Checks for GPU availability for YOLO and engines, respecting the config.

        Returns:
            A string representing the device to use ('cuda:0' or 'cpu').
        """
        use_gpu = self.config.get("performance", {}).get("gpu_acceleration", True)
        if use_gpu and torch.cuda.is_available():
            logger.info(f"[{self.feed_id}] GPU detected and enabled. Using CUDA.")
            return "cuda:0"
        
        if use_gpu:
            logger.info(f"[{self.feed_id}] GPU acceleration enabled but CUDA not available. Falling back to CPU.")
        else:
            logger.info(f"[{self.feed_id}] GPU acceleration disabled in config. Using CPU.")
            
        return "cpu"

    def _roi_px(self, w: int, h: int) -> Optional[np.ndarray]:
        """Memoized pixel_polygon() for hot paths.

        _preprocess_frame and _assign_lane_band both coerce the SAME wire
        polygon every frame (and the latter per track). normalize_polygon
        walks the point list in Python each call; this caches the int32
        result keyed on (w, h). Cache is dropped whenever the polygon or
        resolution changes (update_config resets it via _roi_px_cache.clear()).
        """
        key = (w, h)
        cached = self._roi_px_cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached
        result = pixel_polygon(self.roi_polygon_points, w, h)
        self._roi_px_cache[key] = result
        return result

    def _initialize_roi_mask(self, resolution: List[int]):
        """
        Initializes ROI and exclusion masks once per resolution change.

        Args:
            resolution: The frame resolution as [width, height].
        """
        w, h = resolution
        self.roi_mask = np.ones((h, w), dtype=np.uint8) * 255

        if self.roi_polygon_points:
            # Wire polygons arrive as [{x,y},...] (normalized) or [[x,y],...];
            # legacy configs may hold pixel pairs. pixel_polygon normalizes all
            # of them to pixel ints for cv2.fillPoly. Previously this cast the
            # dict array straight to int32 -> TypeError, killing the feed.
            pts = pixel_polygon(self.roi_polygon_points, w, h)
            if pts is not None:
                mask = np.zeros((h, w), dtype=np.uint8)
                cv2.fillPoly(mask, [pts], 255)
                self.roi_mask = cv2.bitwise_and(self.roi_mask, mask)

        exclusion = self.config.get("roi_processing", {}).get("exclusion_zones", [])
        for zone in exclusion:
            zone_np = pixel_polygon(zone, w, h)
            if zone_np is not None:
                cv2.fillPoly(self.roi_mask, [zone_np], 0)

    def _assign_lane_band(self, track: Dict, frame_width: int, frame_height: int,
                          tid: Optional[str] = None) -> None:
        """Set track["lane"] from lateral position within the ROI at the
        vehicle's own depth row.

        The old code split the ROI's GLOBAL x-extent into N vertical bands.
        On a perspective road that is wrong: real lanes converge with depth,
        so one vertical band covers different real lanes at the top vs the
        bottom of the frame, and a vehicle changes bands as it approaches
        (Sep-05: Feed_1 lane2 consensus [+0.95y] vs lane4 [-0.67y] -- the
        same carriageway binned into opposing bands, storming wrong-way).
        Instead, intersect the ROI polygon with the horizontal row at the
        bbox BOTTOM (the road contact point -- center-y floats with vehicle
        height) and split THAT row's x-extent. Bands then follow the road's
        perspective instead of cutting across it. Falls back to the global
        x-range when there is no ROI or the row misses the polygon.
        No-ops when disabled or when the bbox is missing/malformed
        (lane stays -1 = unknown).
        """
        if not self.lane_bands_enabled:
            return
        bbox = track.get("bbox")
        if not bbox or len(bbox) != 4:
            return
        try:
            x1, y1, x2, y2 = (float(v) for v in bbox)
        except (TypeError, ValueError):
            return
        cx = (x1 + x2) / 2.0
        row_y = min(max(y2, 0.0), float(frame_height))
        x_min, x_max = 0.0, float(frame_width)
        if self.roi_polygon_points:
            try:
                pts = self._roi_px(frame_width, frame_height)
                if pts is not None and len(pts) >= 3:
                    row_xs = []
                    n = len(pts)
                    for i in range(n):
                        ax, ay = float(pts[i][0]), float(pts[i][1])
                        bx, by = float(pts[(i + 1) % n][0]), float(pts[(i + 1) % n][1])
                        if (ay <= row_y < by) or (by <= row_y < ay):
                            t = (row_y - ay) / (by - ay)
                            row_xs.append(ax + t * (bx - ax))
                    if len(row_xs) >= 2:
                        x_min, x_max = min(row_xs), max(row_xs)
                    else:
                        x_min, x_max = float(pts[:, 0].min()), float(pts[:, 0].max())
                elif pts is not None and len(pts):
                    x_min, x_max = float(pts[:, 0].min()), float(pts[:, 0].max())
            except Exception:
                pass
        if x_max <= x_min:
            return
        frac = min(1.0, max(0.0, (cx - x_min) / (x_max - x_min)))
        raw = min(self.lane_bands_n - 1, int(frac * self.lane_bands_n))
        if tid is None:
            track["lane"] = raw
            return
        # Hysteresis vote: [committed, pending, pending_count]. Flicker that
        # doesn't sustain never reaches the committed lane the calibrator and
        # SafetyMonitor consume.
        st = self._lane_votes.get(tid)
        if st is None or st[0] == raw:
            self._lane_votes[tid] = [raw, raw, 0]
            track["lane"] = raw
            return
        if st[1] == raw:
            st[2] += 1
        else:
            st[1] = raw
            st[2] = 1
        if st[2] >= self.lane_hysteresis_frames:
            st[0] = raw
            st[1] = raw
            st[2] = 0
        track["lane"] = st[0]

    def _preprocess_frame(self, frame: np.ndarray) -> Tuple[np.ndarray, bool, int, int]:
        """
        Pre-processes the frame for inference. If an ROI is defined, it crops the frame 
        to the ROI's bounding box to reduce inference load.

        Returns:
            Tuple of (processed_frame, roi_enabled, x_offset, y_offset).
        """
        if self.roi_polygon_points:
            h, w = frame.shape[:2]
            pts = self._roi_px(w, h)
            if pts is not None:
                x_min = int(np.min(pts[:, 0]))
                y_min = int(np.min(pts[:, 1]))
                x_max = int(np.max(pts[:, 0]))
                y_max = int(np.max(pts[:, 1]))

                # Clamp to frame dimensions
                x_min, y_min = max(0, x_min), max(0, y_min)
                x_max, y_max = min(w, x_max), min(h, y_max)

                if x_max > x_min and y_max > y_min:
                    cropped_frame = frame[y_min:y_max, x_min:x_max]
                    return cropped_frame, True, x_min, y_min

        return frame, False, 0, 0

    def _init_ocr(self) -> bool:
        """
        Initializes OCR engines (Gemini and Local) based on the provided configuration.
        Sets up LicensePlatePreprocessor for Gemini and LocalOCR for local processing.
        Ensures any existing executor is shut down to prevent resource leaks.

        Returns:
            True if at least one OCR engine was initialized, False otherwise.
        """
        ocr_cfg = self.config.get("ocr_engine", {})
        initialized = False

        # Shut down existing executor to prevent resource leaks during re-init
        if self.ocr_executor is not None:
            self.ocr_executor.shutdown(wait=False)
            self.ocr_executor = None

        # FIX: pass the FULL config (not the raw key string) so the preprocessor
        # — which reads ocr_engine.* itself — gets a real dict. Passing the key
        # string here was the latent bug that surfaced the moment Gemini was
        # enabled. Config is the single source of truth for the API key.
        gemini_key = self.gemini_api_key or ocr_cfg.get("gemini_api_key")
        if ocr_cfg.get("use_gemini_ocr", False):
            if gemini_key:
                if LicensePlatePreprocessor is not None:
                    try:
                        self.preprocessor = LicensePlatePreprocessor(self.config)
                        initialized = True
                        logger.info(
                            f"[{self.feed_id}] OCR init: Gemini enabled "
                            f"(model={self.preprocessor.model_id})"
                        )
                    except Exception as e:
                        logger.error(f"Failed to initialize Gemini OCR: {e}")
                else:
                    logger.warning("LicensePlatePreprocessor unavailable (import failed at startup).")
            else:
                logger.warning(
                    f"[{self.feed_id}] Gemini OCR requested but no gemini_api_key "
                    f"(set ocr_engine.gemini_api_key). Skipping Gemini."
                )

        if ocr_cfg.get("use_local", True):
            if LocalOCR is not None:
                try:
                    self.local_ocr = LocalOCR(self.config)
                    initialized = True
                except Exception as e:
                    logger.error(f"Failed to initialize Local OCR: {e}")
            else:
                logger.warning("LocalOCR unavailable (import failed at startup).")

        # Create executor if any OCR engine is enabled
        if initialized:
            # Clear stale in-flight tracking: a re-init (e.g. via update_config)
            # swaps the executor, so track ids from the previous engine must not
            # block new submissions forever.
            with self._ocr_lock:
                self._ocr_in_flight.clear()
            # Bounded queue: see _BoundedThreadPoolExecutor. Default 64 pending
            # jobs is enough headroom for 20 vehicles @ 15 FPS with 2 workers
            # while preventing unbounded memory growth under sustained load.
            self._ocr_max_pending = self.config.get("ocr_engine", {}).get("max_pending_jobs", 64)
            self.ocr_executor = _BoundedThreadPoolExecutor(
                max_workers=2, max_queue=self._ocr_max_pending
            )
        
        return initialized

    def _pixel_based_speed(self, track: TrackData) -> Dict[str, Any]:
        """
        Calculates vehicle speed in km/h based on pixel-space velocity.
        Used as a fallback when ground-plane coordinates are unavailable.

        Args:
            track: The track data containing 'vx' and 'vy'.

        Returns:
            Dict with keys: 'speed_kmh' (float or None) and 'calibrated' (bool).
            'calibrated' is True only when homography is available. When False,
            'speed_kmh' is a pixel-space approximation using pixels_per_meter
            (not ground-truth km/h), or None if no pixel velocity available.
        """
        if self.transformer.is_calibrated:
            # Ground-plane speed: honest km/h from homography
            if "ground_coordinates" in track:
                curr_gx, curr_gy = track["ground_coordinates"]
                prev_ground_pos = track.get("prev_ground_pos")
                prev_t = track.get("prev_t")
                
                if prev_ground_pos and prev_t:
                    prev_gx, prev_gy = prev_ground_pos
                    dt = track.get("_current_time", 0.0) - prev_t
                    if dt > 0:
                        dist = math.sqrt((curr_gx - prev_gx) ** 2 + (curr_gy - prev_gy) ** 2)
                        raw_speed = (dist / dt) * 3.6
                        raw_speed = min(raw_speed, 180.0)
                        return {"speed_kmh": raw_speed, "calibrated": True}
            return {"speed_kmh": None, "calibrated": True}
        
        # Uncalibrated fallback: pixel-space approximation
        if "vx" not in track and "vy" not in track:
            return {"speed_kmh": None, "calibrated": False}
        vx = track.get("vx", 0.0)
        vy = track.get("vy", 0.0)
        pixel_speed = math.sqrt(vx ** 2 + vy ** 2)
        if self.pixels_per_meter > 0:
            speed_kmh = (pixel_speed / self.pixels_per_meter) * 3.6
        else:
            speed_kmh = None
        return {"speed_kmh": speed_kmh, "calibrated": False}

    def _should_update_reid(self, tid: str, track: TrackData, frame_index: int) -> bool:
        """
        Determines if a vehicle's ReID embedding should be updated for the current frame.
        Logic includes mandatory updates for new tracks, periodic fallbacks,
        occlusion recovery, and significant velocity changes.

        Args:
            tid: The track ID.
            track: The track data.
            frame_index: The current frame index.

        Returns:
            True if an embedding update is requested, False otherwise.
        """
        # 1. Mandatory update for new tracks
        if track.get("last_reid_update", -1) == -1:
            return True

        # Cooldown for failed attempts to avoid looping on embedding failure
        last_attempt = track.get("last_reid_attempt", -1)
        if last_attempt != -1 and (frame_index - last_attempt) < 30:
            return False

        # 2. Periodic safety fallback (every 60 frames)
        if (frame_index - track.get("last_reid_update", -1)) >= 60:
            return True

        # 3. Recovery from occlusion
        if track.get("status") == "active" and track.get("prev_status") == "predicting":
            return True

        # 4. Significant velocity change (> 15 km/h since last update)
        current_speed = track.get("speed", 0.0)
        last_speed = track.get("last_reid_speed", current_speed)
        # Unknown speed is not stationary; only compare measured values.
        if current_speed is not None and last_speed is not None and abs(current_speed - last_speed) > 15.0:
            return True

        return False

    def detect_and_track(
        self,
        frame: Optional[np.ndarray],
        frame_index: int,
        confidence_threshold: Optional[float] = None,
        proximity_threshold: Optional[int] = None,
        track_timeout: Optional[int] = None,
        external_detections: Optional[List[Tuple]] = None,
        timestamp: Optional[float] = None,
    ) -> Tuple[Dict[str, TrackData], List[int], Any]:
        """
        Orchestrates the full pipeline: lane detection, vehicle detection, tracking, 
        ReID embedding updates, and ground-plane metadata extraction.

        Args:
            frame: The input video frame.
            frame_index: Sequential index of the frame.
            confidence_threshold: Override for detection confidence.
            proximity_threshold: Override for track proximity.
            track_timeout: Override for track timeout.
            external_detections: Pre-computed detections to skip the detector.
            timestamp: Frame timestamp; defaults to wall clock if None.

        Returns:
            A tuple containing:
            - vis_tracks: A dictionary of tracks currently visible/predictable.
            - cached_lane_boundaries: Current detected lane boundaries.
            - last_detected_lane_lines: Raw lane lines from the last detection.
        """
        if frame is None or frame.size == 0:
            return {}, self.cached_lane_boundaries, self.last_detected_lane_lines

        current_time = timestamp if timestamp is not None else time.time()
        if self._last_frame_time is not None and current_time > self._last_frame_time:
            _inst_fps = 1.0 / (current_time - self._last_frame_time)
            self._measured_fps = 0.7 * self._measured_fps + 0.3 * _inst_fps
        self._last_frame_time = current_time
        # Sub-stage timing (Sep-10): STAGE-TIMINGS showed track_post at
        # ~200-290ms/frame while a cProfile sim of tracker.update alone ran
        # ~21ms at 72 tracks -- most of the cost lives in this function AFTER
        # the tracker call (per-track finalize, feed metrics, OCR drain, DB
        # write). Attribute it so the next run points at the real line.
        # Dec-22: worker-level track_post still exceeded the sum of these
        # sub-stages by ~15-19 ms/frame (Dec-21 run: W0 45-50 vs ~31 feed-avg,
        # W1 37 vs ~20). The unmeasured blocks -- temporal fusion, the
        # camera-motion optical-flow estimate, and the post-tracker gallery
        # refresh -- now carry their own keys so the next run closes the gap.
        # Walls are cheap (perf_counter) and only summed, never shipped.
        _t0 = time.perf_counter()
        _sub = getattr(self, "_detect_stage_totals", None)
        if _sub is None:
            _sub = {"tracker_update": 0.0, "finalize": 0.0, "metrics_ocr_db": 0.0,
                    "reid_assoc": 0.0, "reid_fusion": 0.0, "reid_embed": 0.0,
                    "motion_comp": 0.0, "reid_gallery": 0.0, "_frames": 0}
            self._detect_stage_totals = _sub
        _sub["_frames"] += 1
        _t_tracker = None

        # 1. Lane Detection (Periodic)
        # `enabled` is the canonical gate (audit #6). Old key
        # `dynamic_lane_detection_enabled` falls back for one release.
        _lane_cfg = self.config.get("lane_detection", {})
        _lane_enabled = _lane_cfg.get("enabled", _lane_cfg.get("dynamic_lane_detection_enabled", False))
        if (
            _lane_enabled
            and process_frame_for_lanes
            and (current_time - self.last_lane_detection_time) >= self.lane_detection_interval
        ):
            try:
                lines = process_frame_for_lanes(frame, self.config)
                self.last_detected_lane_lines = lines
                if lines and get_lane_boundaries_from_lines:
                    self.cached_lane_boundaries = get_lane_boundaries_from_lines(
                        frame.shape[1], lines, self.config
                    )
                    self.last_lane_detection_time = current_time
            except (cv2.error, RuntimeError) as e:
                logger.warning(f"Lane detection failed: {e}")

        # 2. Detection (skip if external detections provided)
        _t_reid_assoc = time.perf_counter()
        if external_detections is not None:
            detections = external_detections
        else:
            thresh = confidence_threshold if confidence_threshold is not None else self.confidence_threshold
            # The detector keeps low-confidence recovery candidates; the
            # tracker's two-stage association decides which become tracks.
            thresh = min(thresh, float(self.config.get("vehicle_detection", {})
                                       .get("low_confidence_threshold", thresh)))
            detections = self.detector.detect(frame, thresh)

        # Temporal fusion (#6a): vote/average overlapping detections across the
        # last window_frames before association; high-confidence detections
        # pass through untouched, unsupported low-confidence ones drop.
        if fuse_detections is not None and self._tf_cfg.get("enabled", True):
            _t_fusion = time.perf_counter()
            detections, self._tf_history, _tf_stats = fuse_detections(
                detections, self._tf_history,
                iou_thresh=float(self._tf_cfg.get("iou_threshold", 0.5)),
                window=int(self._tf_cfg.get("window_frames", 3)),
                min_support=int(self._tf_cfg.get("min_support", 2)),
                high_conf=float(self._tf_cfg.get("high_conf_pass_through", 0.6)),
            )
            _sub["reid_fusion"] += time.perf_counter() - _t_fusion
            if _tf_stats["dropped"]:
                logger.debug(f"[{self.feed_id}] temporal-fusion kept {_tf_stats['kept']}/{_tf_stats['in']} (dropped {_tf_stats['dropped']} unsupported)")

        # Multi-scale (#6c): re-scan expanded crops around small/uncertain
        # detections at native resolution, then NMS-merge. DEFAULT OFF — extra
        # detector passes cost throughput; enable per-feed after a live run.
        if (select_crop_regions is not None and offset_box is not None
                and merge_detections is not None
                and self._ms_cfg.get("enabled", False) and detections):
            # Bind to locals: pyright does not carry module-level None-narrowing
            # into the generator expression below.
            _sel, _off, _merge = select_crop_regions, offset_box, merge_detections
            _fh, _fw = frame.shape[:2]
            _crops = _sel(
                detections, _fw, _fh,
                max_crops=int(self._ms_cfg.get("max_crops_per_frame", 4)),
                min_conf=float(self._ms_cfg.get("min_conf", 0.3)),
                max_area_frac=float(self._ms_cfg.get("max_area_frac", 0.05)),
                expand_frac=float(self._ms_cfg.get("expand_frac", 0.25)),
                min_side_px=int(self._ms_cfg.get("min_side_px", 24)),
            )
            _extra = []
            for _crop in _crops:
                try:
                    _sub = self.detector.detect(frame[_crop[1]:_crop[3], _crop[0]:_crop[2]], self.confidence_threshold)
                    _extra.extend((_off(_d[0], _crop), _d[1], _d[2], None) for _d in _sub)
                except Exception as _e:
                    logger.warning(f"[{self.feed_id}] multi-scale crop {_crop} failed: {_e}")
            if _extra:
                detections = _merge(detections, _extra, iou_thresh=float(self._ms_cfg.get("merge_iou_threshold", 0.5)))

        # 3. Compute detection embeddings BEFORE association so the tracker's
        # appearance-weighted matching (ReID) actually contributes. Previously
        # embeddings were only computed after update(), leaving det embeddings
        # None and making the tracker's ReID branch dead code (audit T1). Gated
        # by config flag and a per-frame budget to bound GPU cost.
        _track_cfg = self.config.get("tracking", {})
        # Appearance-association cadence (Nov-24): embedding every detection
        # every frame made reid_assoc 25-54 ms of track_post's 67-92 ms on the
        # 2xT4 box. On stride-off frames dets reach the tracker with emb=None
        # and association falls back to motion (IoU/velocity gates) -- the
        # same path as use_appearance_in_tracking: false.
        _assoc_stride = int(_track_cfg.get("reid_assoc_frame_stride", 1) or 1)
        use_reid_assoc = (
            self.reid_embedder is not None
            and _track_cfg.get("use_appearance_in_tracking", True)
            and (_assoc_stride <= 1 or frame_index % _assoc_stride == 0)
        )
        dets_for_tracker = []
        if use_reid_assoc and detections:
            h, w = frame.shape[:2]
            assoc_budget = self.config.get("performance", {}).get("reid_assoc_budget_per_frame", 20)
            crops = []
            crop_det_idx = []
            for di, d in enumerate(detections):
                if len(crops) >= assoc_budget:
                    break
                # Only embed high-confidence detections (association-relevant)
                if d[2] < self.confidence_threshold:
                    continue
                x1, y1, x2, y2 = map(int, d[0])
                x1, y1 = max(0, x1), max(0, y1)
                x2, y2 = min(w, x2), min(h, y2)
                if x2 > x1 and y2 > y1:
                    crops.append(frame[y1:y2, x1:x2])
                    crop_det_idx.append(di)

            det_embs: Dict[int, Any] = {}
            if crops:
                _t_emb = time.perf_counter()
                try:
                    embs = self.reid_embedder.get_batch_embeddings(crops)
                    for di, emb in zip(crop_det_idx, embs):
                        if emb is not None:
                            det_embs[di] = emb
                except Exception as e:
                    logger.warning(f"[{self.feed_id}] Detection embedding failed: {e}")
                _sub["reid_embed"] += time.perf_counter() - _t_emb

            dets_for_tracker = [(d[0], d[1], d[2], det_embs.get(di)) for di, d in enumerate(detections)]
        else:
            # Pass detections without embeddings (motion-only association)
            dets_for_tracker = [(d[0], d[1], d[2], None) for d in detections]

        # Capture current statuses as 'previous' before updating the tracker
        # We use a copy of the tracker's data or our own persistent mapping
        current_statuses = {tid: track.get("status", "unknown") 
                           for tid, track in self.tracker.vehicle_data.items()} if hasattr(self.tracker, 'vehicle_data') else {}

        _t_tracker = time.perf_counter()
        _sub["reid_assoc"] += _t_tracker - _t_reid_assoc
        vehicle_data = self.tracker.update(dets_for_tracker, current_time, frame.shape).copy()
        _sub["tracker_update"] += time.perf_counter() - _t_tracker

        # Camera-motion compensation (#6b): subtract the estimated global
        # frame motion from every track's velocity (vehicle_data is a SHALLOW
        # copy — the track dicts are the tracker's own, so this persists).
        if self._motion_est is not None and adjust_velocity is not None:
            _t_motion = time.perf_counter()
            self._cm_frame_counter += 1
            if self._cm_stride <= 1 or self._cm_frame_counter % self._cm_stride == 0:
                _motion = self._motion_est.update(frame)
            else:
                _motion = None
            _sub["motion_comp"] += time.perf_counter() - _t_motion
            if _motion is not None:
                for _tr in vehicle_data.values():
                    if not isinstance(_tr, dict):
                        continue
                    _tr["vx"], _tr["vy"] = adjust_velocity(
                        float(_tr.get("vx") or 0.0), float(_tr.get("vy") or 0.0),
                        _motion, self._measured_fps,
                        min_motion_px=float(self._cm_cfg.get("min_motion_px_per_frame", 0.5)),
                    )
        _t_finalize = time.perf_counter()

        # Enforce the configured active-track cap (the key was read at init
        # but NEVER enforced -- dead). At low detection fps the frame-based
        # track timeout stretches in wall-clock (10 frames @ 0.6fps = ~17s),
        # so stale tracks accumulate far past max_active_tracks (observed
        # 178 live vehicles with the cap set to 100), bloating the wire
        # payload, ReID matching, and tracker cost. Cull the least-recently
        # seen tracks to honor the operator's declared cap.
        if len(vehicle_data) > self.max_active_tracks:
            by_seen = sorted(
                vehicle_data.items(),
                key=lambda kv: kv[1].get("last_seen", 0.0),
                reverse=True,
            )
            vehicle_data = dict(by_seen[: self.max_active_tracks])

        # 5. Metadata processing (vectorised centroid batch transform)
        vis_tracks: Dict[str, Dict] = {}
        if vehicle_data:
            valid_tids = []
            centroids_list = []
            for tid, track in vehicle_data.items():
                # Optimization: Only process transforms for active or predicting tracks
                if track.get("status") not in ("active", "predicting"):
                    continue
                bbox = track.get("bbox")
                if bbox and len(bbox) == 4:
                    valid_tids.append(tid)
                    centroids_list.append([(bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2])

            if not centroids_list:
                _sub["finalize"] += time.perf_counter() - _t_finalize
                return {}, self.cached_lane_boundaries, self.last_detected_lane_lines

            centroids = np.array(centroids_list, dtype=np.float32)
            ground_positions = self.transformer.pixel_to_ground(centroids)

            for idx, tid in enumerate(valid_tids):
                track = vehicle_data[tid]

                if ground_positions is not None and idx < len(ground_positions):
                    track["ground_coordinates"] = ground_positions[idx]
                    track["_current_time"] = current_time

                # --- Speed (km/h) ---
                if "ground_coordinates" in track:
                    curr_gx, curr_gy = track["ground_coordinates"]
                    prev_ground_pos = track.get("prev_ground_pos")
                    prev_t = track.get("prev_t")

                    if prev_ground_pos and prev_t:
                        prev_gx, prev_gy = prev_ground_pos
                        dt = current_time - prev_t
                        if dt > 0:
                            dist = math.sqrt((curr_gx - prev_gx) ** 2 + (curr_gy - prev_gy) ** 2)
                            raw_speed = (dist / dt) * 3.6
                            # Clamp raw_speed BEFORE it enters the EWMA (fix #6):
                            # a single bad sample (e.g. a jumpy track after a long
                            # occlusion gap) would otherwise seed the running average
                            # and corrupt every subsequent smoothed value. The 180
                            # km/h physical cap below is the final safety net.
                            raw_speed = min(raw_speed, 180.0)
                            # Keep the raw (pre-EWMA) sample: acceleration
                            # physics must differentiate real motion, not the
                            # smoothed display value.
                            track["_raw_speed_kmh"] = raw_speed
                            # Sanity cap: skip EWMA after long occlusion gaps
                            if dt > 2.0:
                                track["speed"] = raw_speed
                            else:
                                prev_speed = track.get("speed")
                                if prev_speed is None:
                                    prev_speed = raw_speed
                                track["speed"] = (
                                    self.ewma_alpha * raw_speed
                                    + (1 - self.ewma_alpha) * prev_speed
                                )
                        else:
                            track["speed"] = track.get("speed", 0.0)
                            track["_raw_speed_kmh"] = track.get("speed", 0.0)
                    else:
                        # First frame for this track — fall back to pixel velocity
                        speed_result = self._pixel_based_speed(track)
                        track["speed"] = speed_result["speed_kmh"]
                        track["speed_calibrated"] = speed_result["calibrated"]
                        track["_raw_speed_kmh"] = speed_result["speed_kmh"]

                    track["prev_ground_pos"] = (curr_gx, curr_gy)
                    track["prev_t"] = current_time
                else:
                    # Transformer/homography unavailable — fall back to pixel velocity.
                    # This is expected and correct for feeds without a calibration
                    # matrix (e.g. sample feeds, freshly added uncalibrated cameras).
                    # It is a one-time informational note, not an error condition, so
                    # downgrade from WARNING to INFO to avoid alarm in normal operation.
                    if not self._homography_fallback_warned:
                        logger.info(f"[{self.feed_id}] Homography unavailable, using pixel-based speed (calibration recommended)")
                        self._homography_fallback_warned = True
                    speed_result = self._pixel_based_speed(track)
                    track["speed"] = speed_result["speed_kmh"]
                    track["speed_calibrated"] = speed_result["calibrated"]
                    track["_raw_speed_kmh"] = speed_result["speed_kmh"]

                # Physical speed cap to prevent anomalies (e.g., 180 km/h).
                # Only clamp when we actually have a numeric speed; an
                # uncalibrated feed stores None (reported as UNCALIBRATED).
                if track["speed"] is not None:
                    track["speed"] = min(track["speed"], 180.0)

                # --- Acceleration (m/s^2) & direction ---
                # Consumed by TrafficMonitor._detect_anomalies (hard_braking /
                # wrong_way). Previously never computed, making those anomaly
                # branches permanent no-ops (audit C2).
                prev_speed_accel = track.get("prev_speed_for_accel")
                prev_speed_t = track.get("prev_speed_t")
                # Acceleration differentiates the RAW speed (pre-EWMA), so
                # ewma_alpha smoothing cannot attenuate real hard-brakes;
                # fall back to the smoothed value, and never crash on None
                # (uncalibrated feeds store speed=None by design).
                accel_src = track.get("_raw_speed_kmh")
                if accel_src is None:
                    accel_src = track.get("speed")
                if accel_src is None:
                    track["acceleration"] = 0.0
                elif prev_speed_accel is not None and prev_speed_t is not None:
                    a_dt = current_time - prev_speed_t
                    # Only trust acceleration when it reflects REAL motion: the
                    # prior speed had to be above a floor (a slow crawl easing off
                    # isn't "hard braking"), the time step is meaningful (frame-close
                    # noise), and the magnitude is physically plausible (anything
                    # more negative than ~-15 m/s^2 is a track-churn / bbox-jump
                    # artifact, not a car braking). This kills the false "Sudden
                    # deceleration" incident storm while preserving real hard-brakes.
                    raw_accel = 0.0
                    if (
                        a_dt > self.min_accel_dt_seconds
                        and prev_speed_accel >= self.min_speed_for_accel_kmh
                    ):
                        raw_accel = (accel_src - prev_speed_accel) / 3.6 / a_dt
                        if raw_accel < self.min_physical_accel_mps2:
                            raw_accel = 0.0  # physics-impossible spike = tracking noise
                    track["acceleration"] = raw_accel
                track["prev_speed_for_accel"] = accel_src
                track["prev_speed_t"] = current_time

                # Compass-style direction from Kalman velocity (image coords:
                # +y is down, so North = moving up = negative vy).
                vx = track.get("vx", 0.0)
                vy = track.get("vy", 0.0)
                if abs(vx) > 1e-3 or abs(vy) > 1e-3:
                    if abs(vy) >= abs(vx):
                        track["direction"] = "North" if vy < 0 else "South"
                    else:
                        track["direction"] = "East" if vx > 0 else "West"

                # Lane id from x-position bands (see __init__ note). Runs on
                # every finalize so ROI updates apply immediately. tid carries
                # the hysteresis vote; stale tids pruned below the loop.
                self._assign_lane_band(track, frame.shape[1], frame.shape[0], tid)

                # Turning movements: keep a distance-throttled centroid
                # trail on the tracker's persistent dict (bounded, cheap --
                # one distance check per active track). Classification runs
                # once at expiry in _on_track_expired.
                if self._mv_enabled and sample_trajectory is not None:
                    sample_trajectory(
                        track, current_time,
                        min_dist_px=float(self._mv_cfg.get("sample_min_dist_px", 25.0)),
                        max_len=int(self._mv_cfg.get("max_path_len", 160)),
                    )

                # Filtering for visualisation
                if track["status"] == "active":
                    vis_tracks[tid] = track
                    if (self.local_ocr or self.preprocessor) and track.get("confidence", 0) > 0.5:
                        self._maybe_submit_ocr(tid, frame, track.get("bbox"))
                elif track["status"] == "predicting":
                    if (current_time - track["last_seen"]) < self.predict_timeout:
                        vis_tracks[tid] = track

        # Drop hysteresis votes for dead tracks so a recycled tid starts clean.
        if self._lane_votes:
            self._lane_votes = {k: v for k, v in self._lane_votes.items() if k in vehicle_data}
        _sub["finalize"] += time.perf_counter() - _t_finalize

        # Post-tracker ReID gallery refresh. Runs AFTER step 5 (kinematics) so
        # _should_update_reid's velocity-change check compares THIS frame's
        # speed, not last frame's (sequence-inversion fix). Cadence uses its
        # own key, reid_gallery_frame_stride -- independent of
        # reid_assoc_frame_stride, which only gates the pre-tracker
        # association embeddings in step 3.
        _t_gallery = time.perf_counter()
        for tid, track in vehicle_data.items():
            track["prev_status"] = current_statuses.get(tid, "unknown")
        _gallery_stride = int(_track_cfg.get("reid_gallery_frame_stride", 1) or 1)
        if self.reid_embedder and (_gallery_stride <= 1 or frame_index % _gallery_stride == 0):
            needs_emb = []
            h, w = frame.shape[:2]
            self._reid_updates_this_frame = 0
            budget_cap = self.config.get("performance", {}).get("reid_budget_per_frame", 10)

            for tid, track in vehicle_data.items():
                if self._reid_updates_this_frame >= budget_cap:
                    break
                if self._should_update_reid(tid, track, frame_index):
                    bbox = track.get("bbox")
                    if bbox:
                        # Mark attempt immediately to prevent loops on failure
                        track["last_reid_attempt"] = frame_index
                        x1, y1, x2, y2 = map(int, bbox)
                        x1, y1 = max(0, x1), max(0, y1)
                        x2, y2 = min(w, x2), min(h, y2)
                        if x2 > x1 and y2 > y1:
                            needs_emb.append((tid, frame[y1:y2, x1:x2]))
                            self._reid_updates_this_frame += 1

            if needs_emb:
                tids, rois = zip(*needs_emb)
                embeddings = self.reid_embedder.get_batch_embeddings(list(rois))
                for tid, emb in zip(tids, embeddings):
                    if emb is not None:
                        vehicle_data[tid]["embedding"] = emb
                        vehicle_data[tid]["last_reid_update"] = frame_index
                        # Fresh speed now exists (step 5 ran): record it.
                        vehicle_data[tid]["last_reid_speed"] = vehicle_data[tid].get("speed", 0.0)
        _sub["reid_gallery"] += time.perf_counter() - _t_gallery

        # Drain OCR and persist individual vehicle observations
        _t_tail = time.perf_counter()

        # Drain OCR results so any plate recognised this frame is reflected in
        # vis_tracks (and in the DB write, which the inference worker now
        # performs AFTER global ReID -- _save_vehicle_data used to run here,
        # before match_or_register, so new tracks were persisted with an empty
        # global_vehicle_id).
        self._process_ocr_results(vehicle_data)

        _sub["metrics_ocr_db"] += time.perf_counter() - _t_tail

        # Reuse the STAGE-TIMINGS 30s cadence: log the sub-stage split here so
        # it lands in the same log stream (worker id is not available in
        # CoreModule; feed_id identifies the source well enough).
        if _sub["_frames"] >= 140:  # ~30s at ~4.5fps detect rate
            _n = _sub["_frames"]
            logger.info(
                f"[{self.feed_id}] TRACK-SUBSTAGES (ms/frame over window, frames={_n}): "
                + ", ".join(
                    f"{k}={v / _n * 1000.0:.1f}"
                    for k, v in _sub.items()
                    if k != "_frames"
                )
            )
            self._detect_stage_totals = {k: 0.0 for k in _sub}

        return vis_tracks, self.cached_lane_boundaries, self.last_detected_lane_lines

    def movement_metrics(self) -> Dict[str, Any]:
        """Per-feed turning-movement aggregate (read by the inference
        worker's per-frame metrics merge; rides feed_metrics.extra via
        planning_metrics). Empty-shape when disabled or nothing expired
        yet, so the consumer's dict merge is unconditional."""
        if not self._mv_enabled:
            return {}
        return {
            "total": self._mv_total,
            "by_movement": dict(self._mv_counts),
            "by_lane_transition": dict(self._mv_lane_counts),
            "recent": [dict(r) for r in self._mv_recent],
        }

    def _locate_plate_region(self, roi) -> Optional[tuple]:
        """Locate the license-plate sub-rectangle inside a vehicle crop.

        EasyOCR does NOT localize plates — it reads whatever crop it's handed, so
        feeding the whole vehicle made it read body decals/logos ("MITCHELLLINCC",
        "DEMARR") instead of the plate. Classical-CV heuristic: a plate is a
        high-contrast, roughly 1.4-6:1 rectangle in the LOWER-CENTER of the vehicle.
        Returns (x, y, w, h) in roi coords, or None if nothing plate-like is found
        (caller falls back to a bottom-center band). Never raises.
        """
        try:
            import cv2 as _cv
            gray = _cv.cvtColor(roi, _cv.COLOR_RGB2GRAY)
            rh, rw = gray.shape[:2]
            if rh < 24 or rw < 24:
                return None
            # Plates sit in the lower half of the vehicle body; skip the top half
            # (that's where windows/decals/logos live).
            y_start = int(rh * 0.5)
            region = gray[y_start:, :]
            rr_h, rr_w = region.shape[:2]
            best = None
            best_score = 0.0
            for inv in (False, True):  # dark-on-light AND light-on-dark plates
                th = _cv.threshold(region, 0, 255, _cv.THRESH_BINARY + _cv.THRESH_OTSU)[1]
                if inv:
                    th = _cv.bitwise_not(th)
                # close gaps between characters so the plate forms one blob
                k = _cv.getStructuringElement(_cv.MORPH_RECT, (max(3, int(rr_w * 0.04)), 3))
                th = _cv.morphologyEx(th, _cv.MORPH_CLOSE, k)
                cnts, _ = _cv.findContours(th, _cv.RETR_EXTERNAL, _cv.CHAIN_APPROX_SIMPLE)
                for c in cnts:
                    x, y, cw, ch = _cv.boundingRect(c)
                    if cw < rr_w * 0.22 or ch < 10:          # too small
                        continue
                    if cw > rr_w * 0.99 or ch > rr_h * 0.85:  # too big
                        continue
                    aspect = cw / max(1.0, ch)
                    if not (1.4 <= aspect <= 6.0):
                        continue
                    cx = (x + cw / 2.0) / rr_w
                    cy = (y + ch / 2.0) / rr_h
                    # reward a horizontally-centered, low candidate (a real plate)
                    center_bonus = (1.0 - abs(cx - 0.5)) * (0.6 + 0.4 * cy)
                    score = (cw * ch) * center_bonus
                    if score > best_score:
                        best_score = score
                        best = (x, y_start + y, cw, ch)
            if best is None:
                return None
            bx, by, bw2, bh2 = best
            pad_x = int(bw2 * 0.12)
            pad_y = int(bh2 * 0.18)
            bx = max(0, bx - pad_x)
            by = max(0, by - pad_y)
            bw2 = min(rw - bx, bw2 + 2 * pad_x)
            bh2 = min(rh - by, bh2 + 2 * pad_y)
            return (bx, by, bw2, bh2)
        except Exception:
            return None

    def _maybe_submit_ocr(self, tid: str, frame: np.ndarray, bbox):
        """Submit an OCR job for a track, de-duplicating in-flight requests.

        A track may only have ONE pending OCR job at a time. If an OCR is
        already pending for this track we skip; if the bounded executor's
        pending queue is saturated we drop (the track is re-attempted on a
        later frame). This bounds total OCR work to (active vehicles)
        concurrent jobs instead of (active vehicles * frames/sec), and keeps
        the executor's pending queue from growing without limit under burst
        load.
        """
        if self.ocr_executor is None or not bbox or len(bbox) < 4:
            return
        with self._ocr_lock:
            if tid in self._ocr_in_flight:
                return  # already a pending OCR for this vehicle
            self._ocr_in_flight.add(tid)
        x1, y1, x2, y2 = map(int, bbox)
        h, w = frame.shape[:2]
        roi = frame[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
        if roi.size == 0:
            with self._ocr_lock:
                self._ocr_in_flight.discard(tid)
            return

        # PLATE-CROP: EasyOCR (app.utils.local_ocr) does NOT localize plates — it
        # OCRs whatever crop it's handed. At 640x480 the plate is a ~20-60px sliver
        # inside the FULL car crop, which EasyOCR reads as bumper stickers/logos or
        # misses entirely. Crop the bottom-center band of the vehicle box (where a
        # plate sits) and upscale it so the OCR gets a plate-sized image. Pre-filter
        # by min width + aspect ratio to drop junk crops (road texture, tall band =
        # person, tiny speck) so we don't waste EasyOCR work.
        ocr_cfg = self.config.get("ocr_engine", {})
        plate = roi
        try:
            # 1) LOCALIZE the actual plate (a low-center, high-contrast rectangle)
            # instead of OCRing the whole vehicle -- EasyOCR can't localize, and
            # the whole-vehicle crop reads body decals/logos ("MITCHELLLINCC").
            plate_box = None
            if ocr_cfg.get("plate_localize", True):
                plate_box = self._locate_plate_region(roi)
            if plate_box:
                px, py, pw, ph = (int(v) for v in plate_box)
                pw = max(pw, 1)
                ph = max(ph, 1)
                sub = roi[py:py + ph, px:px + pw]
                if sub.size > 0:
                    sb_h, sb_w = sub.shape[:2]
                    upscale = float(ocr_cfg.get("plate_upscale", 3.0))
                    min_readable = float(ocr_cfg.get("plate_min_target_w", 160))
                    tgt_w = int(min(max(int(sb_w * upscale), min_readable), 480))
                    tgt_h = max(1, int(tgt_w * sb_h / max(1.0, sb_w)))
                    if upscale_plate_crop is not None:
                        plate, _method = upscale_plate_crop(sub, tgt_w, tgt_h, ocr_cfg)
                    else:
                        plate = cv2.resize(sub, (tgt_w, tgt_h), interpolation=cv2.INTER_CUBIC)
            else:
                # 2) Fallback: narrow bottom-center band (bumper region, NOT the
                # mid-body logo), upscaled to a readable width.
                rh, rw = roi.shape[:2]
                if rh > 8 and rw > 8:
                    bottom_frac = float(ocr_cfg.get("plate_crop_bottom_factor", 0.28))
                    width_frac = float(ocr_cfg.get("plate_crop_width_factor", 0.60))
                    upscale = float(ocr_cfg.get("plate_upscale", 3.0))
                    min_w = float(ocr_cfg.get("plate_min_width", 15))
                    min_aspect = float(ocr_cfg.get("plate_min_aspect", 0.6))
                    max_aspect = float(ocr_cfg.get("plate_max_aspect", 10.0))
                    band_h = max(1, int(rh * bottom_frac))
                    band_w = max(1, int(rw * width_frac))
                    y0 = rh - band_h
                    x0 = max(0, (rw - band_w) // 2)
                    band = roi[y0:rh, x0:x0 + band_w]
                    if band.size > 0:
                        bh, bw = band.shape[:2]
                        aspect = bw / max(1.0, bh)
                        if bw >= min_w and min_aspect <= aspect <= max_aspect:
                            min_readable = float(ocr_cfg.get("plate_min_target_w", 140))
                            tgt_w = int(min(max(int(bw * upscale), min_readable), 480))
                            tgt_h = max(1, int(tgt_w * bh / max(1.0, bw)))
                            if upscale_plate_crop is not None:
                                plate, _method = upscale_plate_crop(band, tgt_w, tgt_h, ocr_cfg)
                            else:
                                plate = cv2.resize(band, (tgt_w, tgt_h), interpolation=cv2.INTER_CUBIC)
                        else:
                            # junk crop -> skip OCR entirely (no executor waste)
                            with self._ocr_lock:
                                self._ocr_in_flight.discard(tid)
                            return
        except Exception as e:
            logger.debug(f"plate-crop failed [{self.feed_id}] {tid}: {e}; using full-vehicle crop")

        try:
            self.ocr_executor.submit(self._run_ocr, tid, plate)
        except OCRQueueFull:
            # Executor saturated: drop this submission, keep the track out of
            # the in-flight set so it can be retried next frame.
            with self._ocr_lock:
                self._ocr_in_flight.discard(tid)

    def _run_ocr(self, tid: str, roi: np.ndarray):
        """Worker function for OCR executor."""
        try:
            text = None
            conf = 0.0
            ocr_cfg = self.config.get("ocr_engine", {}) or {}
            # 1. Try Gemini OCR via preprocessor if available
            if self.preprocessor:
                text = self.preprocessor.preprocess_and_ocr(roi)
                if text:
                    # Gemini returns no calibrated confidence; honor the
                    # configured nominal (documented as assumed, not measured).
                    conf = float(ocr_cfg.get("gemini_plate_confidence", 0.9))

            # 2. Fallback to local OCR if Gemini failed or is disabled
            if not text and self.local_ocr:
                text, conf = self.local_ocr.read_plate_with_confidence(roi)

            sharp = compute_sharpness(roi) if compute_sharpness is not None else 0.0

            # OCR diagnostic: log crop size + result so we can see WHY nothing is
            # read (tiny/blurred band → empty, vs a real read). Reads always log;
            # empties are throttled to avoid a flood across 25 vehicles/frame.
            try:
                rh, rw = roi.shape[:2]
            except Exception:
                rh = rw = -1
            if text:
                logger.info(f"[{self.feed_id}] OCR {tid}: {rw}x{rh} -> '{text}'")
            else:
                self._ocr_empty_log = getattr(self, "_ocr_empty_log", 0) + 1
                if self._ocr_empty_log <= 15 or self._ocr_empty_log % 100 == 0:
                    logger.info(
                        f"[{self.feed_id}] OCR {tid}: {rw}x{rh} -> <empty> "
                        f"(empty_count={self._ocr_empty_log})"
                    )

            if text:
                try:
                    self.ocr_results_queue.put_nowait({
                        "track_id": tid,
                        "plate_text": text,
                        "confidence": float(conf),
                        "sharpness": float(sharp),
                    })
                except queue.Full:
                    logger.warning(f"[{self.feed_id}] OCR results queue full. Dropping result for {tid}.")
        except Exception as e:
            logger.error(f"OCR processing failed for {tid}: {e}")
        finally:
            # Always release the in-flight slot so the track can be OCR'd again.
            with self._ocr_lock:
                self._ocr_in_flight.discard(tid)

    def _on_track_expired(self, track: Dict[str, Any]) -> None:
        """Tracker callback: a track just expired (timeout or cap cull).

        Enqueues a compact lifecycle summary ({"type": "track_summary"}).
        MUST never raise: the timeout path in TrackingManager.update calls
        this outside its try/except, so an exception here would break
        tracking for the feed. Queue.Full / any other failure is swallowed.
        """
        try:
            if not self.db_queue:
                return
            # Cap-culled tentatives carry no meaningful lifecycle; skip.
            if track.get("status") == "tentative":
                return
            hits = int(track.get("hits", 0) or 0)
            age = int(track.get("age", hits) or hits)
            try:
                fps = float(self.fps) or 30.0
            except (TypeError, ValueError):
                fps = 30.0
            summary = {
                "feed_id": self.feed_id,
                "track_id": str(track.get("vehicle_id", "")),
                "global_vehicle_id": str(track.get("global_vehicle_id") or "") or None,
                "class_id": int(track.get("class_id", -1)),
                "class_name": str(
                    self.vehicle_type_map.get(track.get("class_id", -1), "unknown")
                ),
                "hits": hits,
                # age counts update frames; at the measured feed fps that is
                # an ESTIMATE of wall-clock duration (no per-track first_seen
                # is retained by the tracker).
                "duration_seconds": age / fps,
                "last_seen": float(track.get("last_seen", time.time())),
                "last_speed": track.get("speed"),
                "lane": int(track.get("lane", -1)),
                "occluded": 1 if track.get("occluded") else 0,
                "license_plate": str(track.get("license_plate") or "") or None,
            }
            if not summary["track_id"]:
                return
            self.db_queue.put_nowait({"type": "track_summary", "data": summary})

            # Turning movements: classify the completed path ONCE per
            # expired track (pure predicates; never raises). Feeds the
            # movements table + the per-feed aggregate the worker merges
            # into feed_metrics.
            if self._mv_enabled and self.db_queue and classify_trajectory is not None:
                try:
                    mv = classify_trajectory(
                        track.get("mv_path"),
                        min_samples=int(self._mv_cfg.get("min_samples", 4)),
                        min_chord_px=float(self._mv_cfg.get("min_chord_px", 25.0)),
                        through_max_deg=float(self._mv_cfg.get("through_max_deg", 30.0)),
                        u_turn_min_deg=float(self._mv_cfg.get("u_turn_min_deg", 120.0)),
                    )
                    if mv is not None:
                        self._mv_total += 1
                        self._mv_counts[mv["movement"]] = self._mv_counts.get(mv["movement"], 0) + 1
                        lane_key = "{}->{}".format(
                            mv.get("from_lane") if mv.get("from_lane") is not None else "?",
                            mv.get("to_lane") if mv.get("to_lane") is not None else "?",
                        )
                        self._mv_lane_counts[lane_key] = self._mv_lane_counts.get(lane_key, 0) + 1
                        rec = {
                            "feed_id": self.feed_id,
                            "track_id": summary["track_id"],
                            "global_vehicle_id": summary["global_vehicle_id"],
                            "class_id": summary["class_id"],
                            "class_name": summary["class_name"],
                            "last_seen": summary["last_seen"],
                            "movement": mv["movement"],
                            "turn_deg": mv["turn_deg"],
                            "from_lane": mv["from_lane"],
                            "to_lane": mv["to_lane"],
                            "chord_px": mv["chord_px"],
                            "path_px": mv["path_px"],
                            "samples": mv["samples"],
                        }
                        self._mv_recent.append(rec)
                        if len(self._mv_recent) > 20:
                            del self._mv_recent[:-20]
                        self.db_queue.put_nowait({"type": "movement", "data": rec})
                except Exception as e:
                    logger.debug(f"[{self.feed_id}] movement classify failed: {e}")
            track.pop("mv_path", None)
        except queue.Full:
            # Derived data; never stall the tracker on a full DB queue.
            pass
        except Exception as e:
            logger.debug(f"[{self.feed_id}] track summary enqueue failed: {e}")

    def _save_vehicle_data(self, tracked_vehicles: Dict[str, TrackData]):
        """
        Throttled write of vehicle state to the DB queue (max 1 Hz per vehicle).
        Filters for valid bbox and centroid before sending.

        Args:
            tracked_vehicles: Dictionary of currently tracked vehicles and their metadata.
        """
        if not self.db_queue:
            return

        now = time.time()
        
        # Feed aggregates travel through TrafficMonitor -> AnalyticsService;
        # the database writer queue accepts individual vehicle records only.
        for vehicle_id, data in tracked_vehicles.items():
            # Use persistent storage for last save time to ensure throttling works across frames
            if now - self._last_db_save_times.get(vehicle_id, 0) < 1.0:
                continue

            # Fix: Check for existence of bbox and centroid to avoid KeyError
            bbox = data.get("bbox")
            centroid = data.get("centroid")
            # Hardened guards (audit 3.2): skip malformed bbox/centroid rather
            # than letting the list-comprehension below crash or write bad rows.
            if (
                not bbox
                or len(bbox) < 4
                or not centroid
                or len(centroid) < 2
            ):
                continue

            try:
                self.db_queue.put_nowait({
                    "type": "vehicle_data",
                    "feed_id": self.feed_id,
                    "vehicle_id": str(vehicle_id),
                    "global_vehicle_id": str(data.get("global_vehicle_id") or ""),
                    "timestamp": float(now),
                    "bbox": [float(x) for x in bbox],
                    "centroid": [float(x) for x in centroid],
                    "speed": data.get("speed"),
                    # No float() coercion: uncalibrated feeds store speed=None
                    # by design, and float(None) would raise TypeError (this
                    # try only catches queue.Full, so the exception escapes
                    # into the detect loop). Pass NULL through to both the
                    # SQLite and Timescale writers -- both bind None directly.
                    "license_plate": str(data.get("license_plate", "Unknown")),
                    # DB column is ocr_confidence (vehicle_tracks); the in-memory
                    # track key is license_plate_conf (set by _process_ocr_results
                    # from the plate aggregator). Map it here or the column stays
                    # NULL forever -- this item dict is the exact row payload.
                    "ocr_confidence": float(data.get("license_plate_conf", 0.0) or 0.0),
                    "class_id": int(data.get("class_id", -1)),
                    "class_name": str(self.vehicle_type_map.get(data.get("class_id", -1), "unknown")),
                    "confidence": float(data.get("confidence", 0.0)),
                    "status": str(data.get("status", "unknown")),
                    "lane": int(data.get("lane", -1)),
                })
                self._last_db_save_times[vehicle_id] = now
            except queue.Full:
                if now - self._last_queue_warn_time > 1.0:
                    logger.warning(f"[{self.feed_id}] DB queue full. Dropping vehicle data update.")
                    self._last_queue_warn_time = now

        # Prune stale save times for vehicles no longer tracked
        active_ids = set(tracked_vehicles.keys())
        stale_keys = [vid for vid in self._last_db_save_times if vid not in active_ids]
        for vid in stale_keys:
            del self._last_db_save_times[vid]

    def _process_ocr_results(self, vehicle_data: Dict[str, TrackData]):
        """
        Drains the OCR results queue and updates the vehicle track data with
        detected license plates. Reads go through the per-track aggregator
        (confidence-weighted voting) so one noisy read can't overwrite a good
        plate; a read is only written through when it clears should_accept_plate_read
        against the track's current plate.

        Args:
            vehicle_data: Dictionary of current vehicle tracks to update.
        """
        ocr_cfg = self.config.get("ocr_engine", {}) or {}
        min_conf = float(ocr_cfg.get("plate_min_confidence", 0.5))
        min_votes = int(ocr_cfg.get("plate_min_votes", 1))
        try:
            while True:
                result = self.ocr_results_queue.get_nowait()
                tid = result.get("track_id")
                if not tid:
                    continue
                text = str(result.get("plate_text") or "").strip().upper()
                conf = float(result.get("confidence", 0.0) or 0.0)
                sharp = float(result.get("sharpness", 0.0) or 0.0)
                if self._plate_aggregator is not None:
                    self._plate_aggregator.record_read(tid, text, conf, sharp)
                    plate, pconf, votes = self._plate_aggregator.aggregate(tid)
                else:
                    plate, pconf, votes = (text or None), conf, 1
                track = vehicle_data.get(tid)
                if track is None or not plate:
                    continue
                if should_accept_plate_read is not None:
                    ok = should_accept_plate_read(
                        plate, pconf, votes,
                        track.get("license_plate"),
                        float(track.get("license_plate_conf", 0.0) or 0.0),
                        min_confidence=min_conf,
                        min_votes=min_votes,
                    )
                else:  # plate_ocr unavailable: legacy accept-any behavior
                    ok = True
                if not ok:
                    continue
                prev = str(track.get("license_plate") or "").strip()
                if prev and prev != plate and prev.lower() != "unknown":
                    logger.info(
                        f"[{self.feed_id}] OCR plate update for {tid}: "
                        f"'{prev}' -> '{plate}' (conf={pconf:.2f}, votes={votes})"
                    )
                track["license_plate"] = plate
                track["license_plate_conf"] = pconf
        except queue.Empty:
            pass
        finally:
            if self._plate_aggregator is not None:
                self._plate_aggregator.prune(vehicle_data.keys())

    def cleanup(self):
        """
        Gracefully shuts down thread pools and releases resources used by the module.
        """
        if self.ocr_executor:
            self.ocr_executor.shutdown(wait=True)
        self.reid_embedder = None
        self.preprocessor = None
        self.local_ocr = None
        # Release cached lane-detection state (audit 5.4).
        self.last_detected_lane_lines = None
        self.cached_lane_boundaries = []
        logger.info(f"[{self.feed_id}] CoreModule resources cleaned up.")

    def update_config(self, updates: Dict[str, Any]):
        """
        Dynamically updates configuration and triggers necessary recalculations 
        (e.g., ROI masks, homography matrices).

        Args:
            updates: Dictionary containing the configuration keys to update.
        """
        with self._lock:
            # 1. Update config and extract resolution
            res_changed = False
            if "vehicle_detection" in updates:
                v_cfg_update = updates["vehicle_detection"]
                current_v_cfg = self.config.get("vehicle_detection", {})
                
                if "frame_resolution" in v_cfg_update:
                    res_changed = True
                
                self.config["vehicle_detection"] = {**current_v_cfg, **v_cfg_update}

            v_cfg = self.config.get("vehicle_detection", {})
            res = v_cfg.get("frame_resolution", [640, 480])

            # 2. Apply updates to internal state
            if "vehicle_detection" in updates:
                v_cfg_update = updates["vehicle_detection"]
                self.confidence_threshold = v_cfg_update.get("confidence_threshold", self.confidence_threshold)
                
                # Recompute homography if resolution changed or calibration updated.
                # The live calibration now lives only in self.transformer; the
                # old self.homography_matrix mirror was dead (never read for
                # speed). Drop the dead mirror call and keep the canonical one.
                if "calibration" in v_cfg_update or res_changed:
                    calib_cfg = v_cfg_update.get("calibration", v_cfg.get("calibration", {}))
                    self.transformer.update_calibration(calib_cfg)

            if "ocr_engine" in updates:
                # Merge OCR engine settings into config, THEN re-initialize OCR
                # engines. Previously the merge was skipped, so _init_ocr() read
                # stale settings (audit 1.1).
                ocr_cfg = self.config.get("ocr_engine", {})
                self.config["ocr_engine"] = {**ocr_cfg, **updates["ocr_engine"]}
                self._init_ocr()

            if "roi" in updates:
                roi_points = updates["roi"]
                if isinstance(roi_points, list):
                    self.roi_polygon_points = roi_points
                    self._roi_px_cache.clear()  # hot-path memo is stale
                    # Hysteresis votes were cast under the old geometry.
                    self._lane_votes.clear()
                    # Keep config in sync so other modules reading the dict see the
                    # new polygon (audit 1.2). Previously only internal state changed.
                    roi_cfg = self.config.get("roi_processing", {})
                    roi_cfg["polygon_points"] = roi_points
                    self.config["roi_processing"] = roi_cfg
                    self._initialize_roi_mask(res)
                    if self.detector:
                        self.detector.initialize_roi(
                            res,
                            self.roi_polygon_points,
                            self.config.get("roi_processing", {}).get("exclusion_zones", []),
                        )

            if "lane_detection" in updates:
                # Previously there was NO handler for lane_detection updates, so
                # interval/enabled changes were silently ignored (audit 1.2).
                l_cfg_update = updates["lane_detection"]
                current_l_cfg = self.config.get("lane_detection", {})
                self.config["lane_detection"] = {**current_l_cfg, **l_cfg_update}
                # Audit #6: accept both the new key `detection_interval_seconds`
                # and the deprecated `detection_interval`.
                if "detection_interval_seconds" in l_cfg_update:
                    self.lane_detection_interval = float(l_cfg_update["detection_interval_seconds"])
                elif "detection_interval" in l_cfg_update:
                    self.lane_detection_interval = float(l_cfg_update["detection_interval"])
                    logger.warning(
                        "lane_detection.detection_interval is deprecated; "
                        "use lane_detection.detection_interval_seconds instead."
                    )