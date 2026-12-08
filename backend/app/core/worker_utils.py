"""
Shared utilities for video processing workers.

This module contains common classes and functions used by multiple worker processes
to ensure consistency and reduce code duplication.
"""

import time
import logging
import cv2
import numpy as np
from typing import Dict, List, Any, Optional

logger = logging.getLogger(__name__)

# Define as a constant Set for faster O(1) lookups
VALID_STATUSES = {"active", "predicting"}


from collections import deque

class WorkerMetrics:
    """Tracks performance metrics for worker processes."""
    
    def __init__(self, feed_id: str, window_size: float = 10.0):
        self.feed_id = feed_id
        self.frames_processed = 0
        self.frames_dropped = 0
        # Drop-cause breakdown (Sep-09: all three funnel into frames_dropped,
        # making worker-slow vs result-processor-slow indistinguishable in
        # METRICS lines). frames_dropped remains the total; these three must
        # sum to it (assert nowhere enforced; keep sites in sync):
        #   drops_shm_recycled - SHM segment recycled under us (worker slow)
        #   drops_output_full  - central output queue full (result processor slow)
        #   drops_other        - ingestion pressure/shedding (ingestion_worker)
        self.drops_shm_recycled = 0
        self.drops_output_full = 0
        self.drops_other = 0
        # frames_skipped counts frames forwarded as passthrough WITHOUT
        # inference by the scene-motion adaptive skip (inference.motion_skip)
        # or the cadence skip. It is NOT a drop: frames_dropped stays the
        # load-shedding counter, frames_skipped the deliberate-skip counter.
        self.frames_skipped = 0
        # reads_skipped counts LOOP ITERATIONS where ingestion deliberately
        # did NOT call reader.read() because the pipeline was under
        # backpressure (SHM free pool below the shed floor, or pipeline
        # pressure > 0.7). NO video frame was decoded on those iterations,
        # so charging them to frames_dropped/drops_other inflated the drop
        # counter with spin iterations (Dec-3 run: 183,144 "drops"/feed vs
        # ~1,850 shed log lines -- a ~100x overstatement that made the
        # Sep-09 drop-cause split meaningless exactly where the bulk of the
        # drops live). Backpressure shed volume is visible HERE instead.
        # Real dropped frames (read, then encode/acquire/queue failure)
        # still count in frames_dropped and continue to sum with the three
        # drops_* causes above.
        self.reads_skipped = 0
        self.errors = 0
        self.shm_leaks = 0
        # Detection-quality funnel counters (dec-2026): cumulative over the
        # worker's lifetime, no windowing (a windowed funnel would misreport
        # when detect frames are sparse). Tracked so the geometry filter /
        # split merge / per-frame cap stop being invisible in the DB: they
        # ride feed_metrics.extra via planning_metrics._PLANNING_EXTRA_KEYS.
        self.dets_raw = 0
        self.dets_after_roi = 0
        self.dets_postproc = 0
        self.start_time = time.monotonic()
        # Rolling window for current FPS
        self._frame_timestamps = deque()
        self._window_size = window_size
    
    def mark_frame(self):
        """Call this every time a frame is successfully processed."""
        now = time.monotonic()
        self.frames_processed += 1
        self._frame_timestamps.append(now)
        # Prune timestamps older than the window size
        while self._frame_timestamps and self._frame_timestamps[0] < now - self._window_size:
            self._frame_timestamps.popleft()

    def to_dict(self) -> Dict[str, Any]:
        now = time.monotonic()
        uptime = now - self.start_time
        # Prune again just in case it's called without a frame recently
        while self._frame_timestamps and self._frame_timestamps[0] < now - self._window_size:
            self._frame_timestamps.popleft()
        
        rolling_fps = len(self._frame_timestamps) / self._window_size if self._window_size > 0 else 0
        
        return {
            "feed_id": self.feed_id,
            "frames_processed": self.frames_processed,
            "frames_dropped": self.frames_dropped,
            "frames_skipped": self.frames_skipped,
            "drops_shm_recycled": self.drops_shm_recycled,
            "drops_output_full": self.drops_output_full,
            "drops_other": self.drops_other,
            "reads_skipped": self.reads_skipped,
            "shm_leaks": self.shm_leaks,
            "errors": self.errors,
            "dets_raw": self.dets_raw,
            "dets_after_roi": self.dets_after_roi,
            "dets_postproc": self.dets_postproc,
            "uptime_seconds": uptime,
            "fps": rolling_fps,
            "lifetime_fps": self.frames_processed / uptime if uptime > 0 else 0
        }


def make_serializable(obj: Any) -> Any:
    """
    Recursively convert numpy types and nested structures to Python builtin types for JSON serialization.
    """
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return [make_serializable(x) for x in obj.tolist()]
    if isinstance(obj, dict):
        return {k: make_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [make_serializable(x) for x in obj]
    return obj


def serialize_tracked_vehicles(
    tracked_vehicles: Dict[str, Dict[str, Any]], 
    scale_x: float = 1.0, 
    scale_y: float = 1.0,
    vehicle_type_map: Optional[Dict[int, str]] = None,
    norm_width: Optional[float] = None,
    norm_height: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Serialize tracked vehicle data for JSON transmission.
    
    Args:
        tracked_vehicles: Dictionary of vehicle_id -> vehicle data
        scale_x: X scaling factor for bbox coordinates
        scale_y: Y scaling factor for bbox coordinates
        vehicle_type_map: Optional mapping of class_id to class_name
        norm_width: When set, bboxes are divided by this width (NORMALIZED wire
            contract). The frontend draws boxes by multiplying bbox values by
            canvas size, i.e. it expects [x1,y1,x2,y2] in 0..1 — pixel-space
            coords made every box render far off-canvas (invisible overlays,
            audit 2026-08-24).
        norm_height: See norm_width.
        
    Returns:
        List of serialized vehicle dictionaries
    """
    serialized_list = []
    v_map = vehicle_type_map or {}
    
    for vehicle_id, data in tracked_vehicles.items():
        if data.get("status") not in VALID_STATUSES:
            continue

        try:
            c_id = data.get("class_id", -1)
            c_name = v_map.get(c_id, "unknown")

            bbox = data.get("bbox")
            scaled_bbox = []
            if bbox and len(bbox) == 4:
                scaled_bbox = [
                    bbox[0] * scale_x,
                    bbox[1] * scale_y,
                    bbox[2] * scale_x,
                    bbox[3] * scale_y
                ]
                if norm_width and norm_height:
                    scaled_bbox = [
                        scaled_bbox[0] / norm_width,
                        scaled_bbox[1] / norm_height,
                        scaled_bbox[2] / norm_width,
                        scaled_bbox[3] / norm_height,
                    ]
            elif bbox is not None:
                logger.warning(f"Malformed bbox for vehicle {vehicle_id}: {bbox}")

            serialized_list.append({
                "vehicle_id": str(vehicle_id),
                "global_vehicle_id": str(data.get("global_vehicle_id", "")),
                "bbox": [make_serializable(x) for x in scaled_bbox] if scaled_bbox else [],
                "speed": make_serializable(data.get("speed", 0.0)),
                "license_plate": str(data.get("license_plate", "Unknown")),
                "class_id": int(c_id),
                "class_name": c_name,
                "confidence": make_serializable(data.get("confidence", 0.0)),
                "is_wrong_way": bool(data.get("is_wrong_way", False)),
                "is_stopped": bool(data.get("is_stopped", False)),
                # Perception-quality batch: occlusion flag (frontend type
                # VehicleFrontendData already declares is_occluded) and the
                # 0..1 track quality score.
                "is_occluded": bool(data.get("occluded", False)),
                "quality": make_serializable(data.get("quality", 1.0)),
                "lane": int(data.get("lane", -1)),
                "status": str(data.get("status", "unknown")),
                "vx": make_serializable(data.get("vx", 0.0)),
                "vy": make_serializable(data.get("vy", 0.0)),
                "ground_coordinates": [make_serializable(x) for x in data.get("ground_coordinates")] if "ground_coordinates" in data else None,
                "embedding": make_serializable(data.get("embedding")),
            })
        except Exception as e:
            logger.warning(f"Failed to serialize vehicle {vehicle_id}: {e}", exc_info=True)
            serialized_list.append({"vehicle_id": str(vehicle_id), "serialization_error": True})
            continue
    
    # Remove duplicate/ghost boxes from the wire. A track that MISSES a frame
    # goes to status "predicting" and is drawn at its Kalman-predicted bbox. When
    # it is re-detected, the tracker may spawn a fresh "active" track alongside
    # the still-predicting one (association cost above the threshold) -> TWO
    # overlapping boxes on one car. Drop a predicting entry whose bbox overlaps an
    # active entry (IoU > 0.5) so exactly one box per car reaches the frontend.
    # Genuine holds (predicting with NO overlapping active) are kept so the box
    # stays on a momentarily-occluded car until track_timeout.
    if len(serialized_list) > 1:
        active_boxes = [
            d["bbox"]
            for d in serialized_list
            if d.get("status") == "active" and len(d.get("bbox") or []) == 4
        ]
        if active_boxes:
            def _iou_boxes(a, b):
                ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
                ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
                inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
                a_area = (a[2] - a[0]) * (a[3] - a[1])
                b_area = (b[2] - b[0]) * (b[3] - b[1])
                union = a_area + b_area - inter
                return inter / union if union > 1e-9 else 0.0
            serialized_list = [
                d for d in serialized_list
                if not (
                    d.get("status") == "predicting"
                    and len(d.get("bbox") or []) == 4
                    and any(_iou_boxes(d["bbox"], ab) > 0.5 for ab in active_boxes)
                )
            ]

    return serialized_list


def postprocess_detections(
    dets: List[tuple],
    max_aspect: float = 6.0,
    min_dim: float = 6.0,
    merge_iou: float = 0.50,
    merge_gap_px: float = 0.0,
    merge_gap_classes: Optional[set] = None,
) -> List[tuple]:
    """Post-NMS cleanup of vehicle detections (list of (bbox, cls, conf)).

    Two classes of bad detection this fixes, both config-independent defaults kept
    conservative:
    1. Implausible geometry — a WHITE LANE MARKING (or a pole / very thin object)
       that the model fires on every frame is a thin, elongated box. Real vehicles
       are rarely > ~6:1, so drop dets with aspect > max_aspect OR any side <
       min_dim (a speck). This removes the persistent "lane marking tracked as a
       vehicle" false positive at the source.
    2. SPLIT detection — a truck detected as TWO same-class boxes (the cab/hood
       and the box/trailer, with little overlap so NMS did not merge them) is
       counted as two vehicles. Union any same-class pair whose IoU >= merge_iou
       (genuinely overlapping) OR whose edges are within merge_gap_px on both axes
       (abutting split), keeping the higher confidence. Conservative thresholds so
       two DISTINCT cars in traffic (larger gap) are not over-merged.
    """
    if not dets:
        return dets

    # 1) geometry filter
    kept: List[tuple] = []
    for bbox, cls, conf in dets:
        x1, y1, x2, y2 = bbox
        w = x2 - x1
        h = y2 - y1
        if w < min_dim or h < min_dim:
            continue
        aspect = max(w, h) / max(1.0, min(w, h))
        if aspect > max_aspect:
            continue
        kept.append((bbox, cls, conf))

    if len(kept) <= 1:
        return kept

    # 2) same-class split merge (greedy, by confidence desc)
    kept.sort(key=lambda d: d[2], reverse=True)

    def _iou(a, b):
        ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
        ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
        return inter / u if u > 1e-9 else 0.0

    def _edge_gap(a, b):
        gx = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
        gy = max(0.0, max(a[1], b[1]) - min(a[3], b[3]))
        return gx, gy

    merged: List[tuple] = []
    used = [False] * len(kept)
    for i, (bbox, cls, conf) in enumerate(kept):
        if used[i]:
            continue
        used[i] = True
        bx1, by1, bx2, by2 = bbox
        best_conf = float(conf)
        for j in range(i + 1, len(kept)):
            if used[j]:
                continue
            b2, c2, c2conf = kept[j]
            if c2 != cls:
                continue
            io = _iou(bbox, b2)
            gx, gy = _edge_gap(bbox, b2)
            # Merge is CLASS-AWARE and restricted to big vehicles (bus/truck):
            # both the IoU overlap and the gap path only fire when BOTH boxes are
            # in merge_gap_classes. This is what stops distinct CARS (or small
            # vehicles with high visual overlap in a jam) from being grouped.
            same_big_class = bool(merge_gap_classes) and cls in merge_gap_classes and c2 in merge_gap_classes
            if same_big_class and (
                io >= merge_iou
                or (merge_gap_px > 0 and gx <= merge_gap_px and gy <= merge_gap_px)
            ):
                bx1 = min(bx1, b2[0])
                by1 = min(by1, b2[1])
                bx2 = max(bx2, b2[2])
                by2 = max(by2, b2[3])
                best_conf = max(best_conf, float(c2conf))
                used[j] = True
        merged.append(((bx1, by1, bx2, by2), cls, best_conf))

    return merged


def _extract_rois(frame: np.ndarray, serialized_vehicles: List[Dict], scale: float = 1.0) -> List[Dict[str, Any]]:
    """
    Extracts bounding box crops from the frame for adaptive streaming.
    Returns a list of dicts with bytes and scaled coordinates.
    """
    rois = []
    h, w = frame.shape[:2]
    for veh in serialized_vehicles:
        bbox = veh.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        
        x1, y1, x2, y2 = map(int, bbox)
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        
        if x2 <= x1 or y2 <= y1:
            continue
            
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0:
            continue
            
        # Encode as JPEG
        success, encoded_img = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if success:
            rois.append({
                "b": encoded_img.tobytes(),
                "x": x1 * scale,
                "y": y1 * scale,
                "w": (x2 - x1) * scale,
                "h": (y2 - y1) * scale
            })
            
    return rois
