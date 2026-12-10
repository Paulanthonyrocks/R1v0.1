"""Turning-movement classification from tracked trajectories (capability
review item 6 / play 5.1): per-movement volumes (left / right / through /
u-turn) by class, derived at track expiry from the path the tracker already
observed -- new hardware not required, and no real lane model needed (the
position-derived lane bands provide approach/departure lane context).

The tracker keeps a persistent dict per track but no centroid history, so
this module adds a cheap per-frame sampler (distance-throttled, bounded
list) plus a pure classifier run once, when the track expires:

    sample_trajectory(track, now, ...)   # per active track, per frame
    classify_trajectory(path)            # once, at on_track_expired

Geometry is pixel-space until homography lands (same honesty contract as
tailgating / vru_service); the classify result carries the calibration
provenance implicitly -- turning counts are direction-only, unlike speeds,
so they are defensible even uncalibrated. Pure stdlib: no cv2/numpy/torch,
loads standalone in tests.

Image-coordinate convention: y grows DOWNWARD. A turn toward screen-down
when moving screen-right is a real-world LEFT; the signed angle
(cross > 0) maps exactly to that, so positive turn_deg = left.
"""
import math
from typing import Any, Dict, List, Optional, Tuple

# Move set, ordered worst-first for presentation.
MOVE_THROUGH = "through"
MOVE_LEFT = "left"
MOVE_RIGHT = "right"
MOVE_UTURN = "u_turn"
MOVEMENTS = (MOVE_UTURN, MOVE_LEFT, MOVE_THROUGH, MOVE_RIGHT)


def _center(bbox) -> Optional[Tuple[float, float]]:
    if bbox is None:
        return None
    try:
        if len(bbox) < 4:
            return None
        x1, y1, x2, y2 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    except (TypeError, ValueError, IndexError):
        return None
    if x2 < x1 or y2 < y1:
        return None
    return (x1 + x2) / 2.0, (y1 + y2) / 2.0


def sample_trajectory(
    track: Dict[str, Any],
    now: float,
    min_dist_px: float = 25.0,
    max_len: int = 160,
) -> int:
    """Append the track's centroid to track["mv_path"] when it has moved
    >= min_dist_px since the last sample. Returns the path length.

    Samples are (t, x, y, lane) tuples; the lane rides along so the
    classifier can report approach and departure bands. Bounded: the list
    is trimmed to max_len (a vehicle crossing a frame at 25px spacing
    needs ~30 samples at 800px width). Never raises on malformed bboxes.
    """
    try:
        c = _center(track.get("bbox"))
        if c is None:
            return len(track.get("mv_path") or ())
        path: List[Tuple[float, float, float, Any]] = track.setdefault("mv_path", [])
        if path:
            last = path[-1]
            dist = math.hypot(c[0] - last[1], c[1] - last[2])
            if dist < float(min_dist_px):
                return len(path)
        lane = track.get("lane", -1)
        path.append((float(now), c[0], c[1], lane))
        if len(path) > max_len:
            del path[: len(path) - max_len]
        return len(path)
    except Exception:
        return len(track.get("mv_path") or ())


def _heading(a: Tuple[float, float], b: Tuple[float, float]) -> Optional[Tuple[float, float]]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    mag = math.hypot(dx, dy)
    if mag <= 0:
        return None
    return dx / mag, dy / mag


def _signed_turn_deg(h0: Tuple[float, float], h1: Tuple[float, float]) -> float:
    """Signed angle (deg, -180..180] from heading h0 to h1. Positive in
    image coords (y down) = a real LEFT turn (see module docstring)."""
    dot = h0[0] * h1[0] + h0[1] * h1[1]
    cross = h0[0] * h1[1] - h0[1] * h1[0]
    return math.degrees(math.atan2(cross, dot))


def classify_trajectory(
    path: Optional[List[Tuple[float, float, float, Any]]],
    *,
    min_samples: int = 4,
    min_chord_px: float = 60.0,
    through_max_deg: float = 30.0,
    u_turn_min_deg: float = 120.0,
) -> Optional[Dict[str, Any]]:
    """Classify a completed path into one turning movement.

    path: [(t, x, y, lane), ...] oldest-first (the sampler's format).
    Returns None when the path is too short to judge (fewer than
    min_samples samples, total displacement under min_chord_px -- a
    vehicle that only crept, or one that appeared mid-frame and left).
    Otherwise:
        movement     through | left | right | u_turn
        turn_deg     signed angle between first and last heading
        from_lane    lane band at the first sample (None if unknown)
        to_lane      lane band at the last sample (None if unknown)
        chord_px     straight-line first->last displacement
        path_px      travelled polyline length (>= chord always)
        samples      number of samples used
        directness   chord / path (1.0 = straightest possible)
        duration_s   first->last sample span
    """
    if not path or len(path) < int(min_samples):
        return None
    pts = []
    for s in path:
        try:
            if len(s) < 3:
                continue
            pts.append((float(s[0]), float(s[1]), float(s[2]), s[3] if len(s) > 3 else None))
        except (TypeError, ValueError, IndexError):
            continue
    if len(pts) < int(min_samples):
        return None
    first, last = pts[0], pts[-1]
    chord = math.hypot(last[1] - first[1], last[2] - first[2])
    if chord < float(min_chord_px):
        return None
    # Path length over the polyline (bounded list, so a capped track is
    # still honest: it just reports lower directness).
    path_len = 0.0
    for a, b in zip(pts, pts[1:]):
        path_len += math.hypot(b[1] - a[1], b[2] - a[2])
    # Heading: from the first pair and the last pair of samples. Prefer
    # neighbours that are apart enough to carry a real direction; fall
    # back to the nearest pair when a vehicle sat at the start.
    h0 = None
    for a, b in zip(pts, pts[1:]):
        h0 = _heading((a[1], a[2]), (b[1], b[2]))
        if h0 is not None:
            break
    # Final heading: the last pair of samples, oldest->newest (the
    # reversed iteration must NOT flip the direction of the heading --
    # a flipped h1 reads every path as a 180-degree u-turn).
    h1 = None
    rev = list(reversed(pts))
    for a, b in zip(rev[1:], rev):
        h1 = _heading((a[1], a[2]), (b[1], b[2]))
        if h1 is not None:
            break
    if h0 is None or h1 is None:
        return None
    turn = _signed_turn_deg(h0, h1)
    mag = abs(turn)
    if mag >= float(u_turn_min_deg):
        movement = MOVE_UTURN
    elif mag <= float(through_max_deg):
        movement = MOVE_THROUGH
    else:
        movement = MOVE_LEFT if turn > 0 else MOVE_RIGHT
    directness = chord / path_len if path_len > 0 else 0.0
    directness = min(1.0, max(directness, 0.0))
    from_lane = first[3] if isinstance(first[3], int) and first[3] >= 0 else None
    to_lane = last[3] if isinstance(last[3], int) and last[3] >= 0 else None
    return {
        "movement": movement,
        "turn_deg": round(turn, 1),
        "from_lane": from_lane,
        "to_lane": to_lane,
        "chord_px": round(chord, 1),
        "path_px": round(path_len, 1),
        "samples": len(pts),
        "directness": round(directness, 3),
        "duration_s": round(last[0] - first[0], 3),
    }