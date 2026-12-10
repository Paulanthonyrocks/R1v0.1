"""Hard-negative mining (model improvement loop): sample the frames the
detector is UNSURE about.

The dets_raw / dets_after_roi / dets_postproc funnel (WorkerMetrics) proves
WHERE detections are lost but keeps no evidence; fine-tuning needs the
frames themselves. A hard negative is a frame carrying at least one
detection whose confidence sits in the UNCERTAIN BAND [band_low,
band_high) -- too high for the low-confidence recovery path, too low to
trust solo. Those frames are exactly what a labeling pass should look at.

Pure predicates + state machine only (stdlib): the worker owns capture
(image encode + db_queue manifest), this module owns the decision:

    band_detections(dets, low, high)   -> the uncertain detections
    next_sample_allowed(state, ...)    -> cooldown + hourly-cap decision
    sample_record(...)                 -> the db manifest row
    prune_state(state, ttl)            -> bounded memory

Never raises on malformed rows -- a bad detection list must not stall the
pipeline that is producing it.
"""
import math
from typing import Any, Dict, List, Optional, Tuple


def _conf(det: Any) -> Optional[float]:
    """Detection tuple (bbox, cls_id, conf[, ...]) -> confidence or None."""
    try:
        if det is None or len(det) < 3:
            return None
        c = float(det[2])
        return c if c == c and math.isfinite(c) else None  # NaN/inf guard
    except (TypeError, ValueError, IndexError):
        return None


def band_detections(dets: Optional[List[Any]],
                    low: float = 0.10,
                    high: float = 0.30) -> List[Any]:
    """Detections whose confidence is in [low, high). Empty band (low >=
    high) disables sampling without special-casing the caller."""
    try:
        lo, hi = float(low), float(high)
    except (TypeError, ValueError):
        return []
    out = []
    for d in dets or []:
        c = _conf(d)
        if c is None:
            continue
        if lo <= c < hi:
            out.append(d)
    return out


def next_sample_allowed(
    feed_id: str,
    now: float,
    state: Dict[str, Any],
    cooldown_seconds: float = 5.0,
    max_per_hour: int = 240,
) -> bool:
    """Decide whether `feed_id` may capture a sample at `now`.

    state (per-worker-keyed on feed_id) carries:
        {"last_sample": float, "hour_samples": [(ts), ...]}
    The per-feed cooldown bounds capture cadence; max_per_hour bounds
    disk growth (rolling 1h window). Mutates state in place so the same
    dict object persists across frames, like the other per-feed analyzers.
    """
    try:
        now = float(now)
        cd = float(cooldown_seconds)
        cap = int(max_per_hour)
    except (TypeError, ValueError):
        return False
    entry = state.setdefault(feed_id, {"last_sample": None, "hour_samples": []})
    if entry.get("last_sample") is not None and now - float(entry["last_sample"]) < cd:
        return False
    hour = [t for t in entry.get("hour_samples") or [] if now - t < 3600.0]
    if cap <= 0:
        # Zero/negative cap is an explicit disable, never "unlimited".
        entry["hour_samples"] = hour
        return False
    if len(hour) >= cap:
        # Wind the window; keep memory bounded without losing the cap.
        entry["hour_samples"] = hour
        return False
    entry["last_sample"] = now
    hour.append(now)
    entry["hour_samples"] = hour
    return True


def prune_state(state: Dict[str, Any], now: float,
                ttl_seconds: float = 3600.0) -> None:
    """Drop per-feed entries whose last capture is older than ttl (feed
    teardown / long idle), in place. Entries with no stamps at all are
    dropped as noise."""
    if not isinstance(state, dict):
        return
    try:
        cutoff = float(ttl_seconds)
        now = float(now)
    except (TypeError, ValueError):
        return
    for fid in list(state.keys()):
        entry = state.get(fid)
        if not isinstance(entry, dict):
            del state[fid]
            continue
        stamps = [t for t in (entry.get("hour_samples") or [])
                  if isinstance(t, (int, float)) and t == t]
        if isinstance(entry.get("last_sample"), (int, float)):
            stamps.append(float(entry["last_sample"]))
        if not stamps or (max(stamps) + cutoff) < now:
            del state[fid]


def sample_record(
    feed_id: str,
    frame_index: int,
    now: float,
    band: Optional[List[Any]],
    all_dets: Optional[List[Any]],
    image_relpath: Optional[str] = None,
) -> Dict[str, Any]:
    """One manifest row for a captured sample.

    band = uncertain detections, all_dets = everything the frame carried
    (context for the labeler). Confidence bounds are computed here so the
    DB row answers "how unsure was this frame" without parsing images.
    """
    band = list(band or [])
    all_dets = list(all_dets or [])
    confs = [c for c in (_conf(d) for d in band) if c is not None]
    return {
        "feed_id": str(feed_id),
        "frame_index": int(frame_index),
        "timestamp": float(now),
        "image_path": str(image_relpath) if image_relpath else None,
        "n_band_detections": len(band),
        "n_detections": len(all_dets),
        "band_conf_min": round(min(confs), 4) if confs else None,
        "band_conf_max": round(max(confs), 4) if confs else None,
        "band_classes": sorted({_cls_name(d) for d in band}),
        "meta": {
            "provenance": "inference_worker.negative_mining",
            "note": ("internal training corpus -- raw pixels, unprivacy-"
                     "masked by design; handle per the data-protection annex"),
        },
    }


def _cls_name(det: Any) -> str:
    try:
        if det is not None and len(det) >= 2 and int(det[1]) == det[1]:
            return str(int(det[1]))
    except (TypeError, ValueError, IndexError):
        pass
    return "unknown"