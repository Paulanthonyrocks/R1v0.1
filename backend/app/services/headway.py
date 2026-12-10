"""Headway analysis: same-lane following distance between consecutive
vehicles (feature: gap/headway analytics from existing tracks).

Companion to tailgating.py -- NOT a duplicate. Tailgating fires only while
a follower is CLOSING on its leader with a TTC below a risk threshold; this
module also measures the STEADY-following case (gap held, closing ~= 0 --
the common congested state) and aggregates per-lane following distance so
the pipeline can answer "how tight is traffic in this lane right now"
without an incident being minted. No emissions, no cooldowns: pure
metrics, the caller decides what to persist.

Geometry stays in pixels until a homography lands (same honesty contract as
tailgating / vru_service): gaps are bumper-to-bumper projections on the
lane's flow axis, and headway time = gap / follower speed along that axis
(follower speed from vx/vy, which is px/s under any camera). NaN/None-safe:
a malformed track degrades to "no pair", never an exception.
"""
import math
from typing import Any, Dict, List, Optional, Tuple

from app.services.vru_service import vru_class_name, _box_center


def _vec(track: Dict[str, Any]) -> Tuple[float, float]:
    try:
        vx = track.get("vx")
        vy = track.get("vy")
        vx = 0.0 if vx is None else float(vx)
        vy = 0.0 if vy is None else float(vy)
    except (TypeError, ValueError):
        return 0.0, 0.0
    if vx != vx or vy != vy:  # NaN guard: NaN velocity = "no velocity"
        return 0.0, 0.0
    return vx, vy


def _is_vehicle(track: Dict[str, Any]) -> bool:
    # Same boundary guard as tailgating: a VRU class id on a track dict is
    # never judged as a vehicle.
    return vru_class_name(track.get("class_id", -1)) is None


def _projected_extent(bbox, ux: float, uy: float) -> Optional[Tuple[float, float]]:
    """Project the 4 bbox corners onto the unit axis (ux, uy); return the
    (lo, hi) span. None when the bbox is unusable."""
    if bbox is None:
        return None
    try:
        x1, y1, x2, y2 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    except (TypeError, ValueError, IndexError):
        return None
    if not (x2 >= x1 and y2 >= y1):
        return None
    lo = min(x1 * ux + y1 * uy, x2 * ux + y2 * uy)
    hi = max(x1 * ux + y1 * uy, x2 * ux + y2 * uy)
    return lo, hi


def _lane_axis(centers: List[Tuple[float, float]],
               velocities: List[Tuple[float, float]]) -> Tuple[float, float]:
    """Unit direction of travel for one lane's vehicles.

    Prefers the mean velocity (a moving flow states its own direction);
    when the lane is stopped (velocities ~0) falls back to the axis of
    greatest spatial spread of the centers (a queue or a dense jam still
    lines up along the road). Returns (1.0, 0.0) only as a last resort
    (fewer than two usable samples).
    """
    n = len(centers)
    if n < 2:
        return (1.0, 0.0)
    mvx = sum(v[0] for v in velocities) / len(velocities)
    mvy = sum(v[1] for v in velocities) / len(velocities)
    if math.hypot(mvx, mvy) > 1e-6:
        mag = math.hypot(mvx, mvy)
        return (mvx / mag, mvy / mag)
    # Spatial-spread axis: pick the axis with the larger center spread.
    xs = [c[0] for c in centers]
    ys = [c[1] for c in centers]
    spread_x = max(xs) - min(xs)
    spread_y = max(ys) - min(ys)
    if spread_x >= spread_y and spread_x > 0:
        return (1.0, 0.0)
    if spread_y > 0:
        return (0.0, 1.0)
    return (1.0, 0.0)


def _headway_pair(follower: Dict[str, Any], leader: Dict[str, Any],
                  axis: Tuple[float, float],
                  min_speed_px_s: float = 5.0) -> Optional[Dict[str, Any]]:
    """One ordered (follower, leader) pair along the lane axis.

    gap_px is the bumper-to-bumper distance between the follower's
    projected extent and the leader's (>= 0 when the leader is ahead;
    negative when the boxes overlap along the axis). headway_s is the
    time the follower needs to reach the leader at its current speed
    (None when it has no usable speed). closing_px_s is
    v_follower - v_leader along the axis (steady following ~ 0).
    """
    ux, uy = axis
    fe = _projected_extent(follower.get("bbox"), ux, uy)
    le = _projected_extent(leader.get("bbox"), ux, uy)
    if fe is None or le is None:
        return None
    gap = le[0] - fe[1]
    fvx, fvy = _vec(follower)
    lvx, lvy = _vec(leader)
    vf = fvx * ux + fvy * uy
    vl = lvx * ux + lvy * uy
    headway_s = (gap / vf) if (abs(vf) >= float(min_speed_px_s) and vf != 0.0) else None
    if headway_s is not None and headway_s != headway_s:  # NaN guard
        headway_s = None
    return {
        "follower_id": follower.get("id"),
        "leader_id": leader.get("id"),
        "lane": follower.get("lane"),
        "gap_px": round(gap, 1),
        "headway_s": round(headway_s, 2) if headway_s is not None else None,
        "follower_speed_px_s": round(vf, 1),
        "leader_speed_px_s": round(vl, 1),
        "closing_px_s": round(vf - vl, 1),
    }


def frame_stats(
    tracks: Optional[Dict[str, Dict[str, Any]]],
    gap_threshold_px: float = 40.0,
    min_speed_px_s: float = 5.0,
    max_events: int = 5,
) -> Dict[str, Any]:
    """Per-frame headway analysis over active vehicle tracks.

    tracks: {track_id: track dict} with bbox / vx / vy / lane / class_id.
    Returns per-lane aggregates (following pairs, mean/min gap, mean
    headway time, violations below gap_threshold_px) plus the worst-
    first capped event list. O(n^2) per lane on the capped track pool.
    Pure predicate path -- persistence/emission belong to the caller.
    """
    items = [(tid, tr) for tid, tr in (tracks or {}).items()
             if isinstance(tr, dict)
             and tr.get("status", "active") == "active"
             and _is_vehicle(tr)
             and tr.get("lane") is not None
             and tr.get("bbox") is not None]
    by_lane: Dict[Any, List[Tuple[str, Dict[str, Any]]]] = {}
    for tid, tr in items:
        tr = dict(tr)
        tr["id"] = tid
        by_lane.setdefault(tr.get("lane"), []).append((tid, tr))

    lanes: Dict[Any, Dict[str, Any]] = {}
    events: List[Dict[str, Any]] = []
    for lane, group in by_lane.items():
        centers = []
        velocities = []
        for _tid, tr in group:
            c = _box_center(tr.get("bbox"))
            if c is not None:
                centers.append(c)
                velocities.append(_vec(tr))
        axis = _lane_axis(centers, velocities)
        # Order vehicles along the flow axis by PROJECTED CENTER (not bbox
        # edge: two near-touching boxes interleave their edges, which would
        # put the physically-ahead vehicle behind), then measure the gap as
        # the leader's low extent minus the follower's high extent. For a
        # genuine queue (no overlap) center order and edge order agree; for
        # overlapping/near-touching boxes only center order is honest.
        # NOTE: within a two-way band the opposite-direction stream forms its
        # own pairs against this direction's traffic; headway reports that
        # geometry as-is (the two-way suppression belongs to SafetyMonitor).
        ux, uy = axis
        def _center_proj(key_tr):
            c = _box_center(key_tr[1].get("bbox"))
            if c is None:
                return 0.0
            return c[0] * ux + c[1] * uy
        ordered = sorted(group, key=_center_proj)
        lane_pairs = 0
        lane_viol = 0
        gaps: List[float] = []
        headways: List[float] = []
        for (fid, f), (lid, l) in zip(ordered, ordered[1:]):
            pair = _headway_pair(f, l, axis, min_speed_px_s)
            if pair is None:
                continue
            lane_pairs += 1
            gaps.append(pair["gap_px"])
            if pair["headway_s"] is not None:
                headways.append(pair["headway_s"])
            if pair["gap_px"] < float(gap_threshold_px):
                lane_viol += 1
                events.append(pair)
        lanes[lane] = {
            "following_pairs": lane_pairs,
            "mean_gap_px": round(sum(gaps) / len(gaps), 1) if gaps else None,
            "min_gap_px": round(min(gaps), 1) if gaps else None,
            "mean_headway_s": round(sum(headways) / len(headways), 2) if headways else None,
            "violations": lane_viol,
        }

    all_gaps = [p["gap_px"] for p in events]
    total_pairs = sum(v["following_pairs"] for v in lanes.values())
    violations = sum(v["violations"] for v in lanes.values())
    events.sort(key=lambda e: e["gap_px"])
    return {
        "lanes": lanes,
        "following_pairs": total_pairs,
        "violations_frame": violations,
        "mean_gap_px": round(sum(all_gaps) / len(all_gaps), 1) if all_gaps else None,
        "events": events[:max_events],
    }