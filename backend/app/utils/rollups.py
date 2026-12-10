"""Rollup + planning-series shaping (capability-review Tier 2, item 8).

The raw feed_metrics / movements / safety_events streams are pruned at 7
days (retention), so anything a planner needs beyond a week must be
aggregated BEFORE the delete. This module holds the pure shaping used by
the rollup writer (DatabaseManager.rollup_expired_metrics) and the read
path (get_count_matrix): bucket math, None-safe averages, the raw(<=cutoff)
+ rollup(>cutoff) merge with no double counting, and the TMAS-style matrix
shape. Pure stdlib so it loads standalone in tests (no yaml/sqlalchemy).
"""
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_BUCKET_SECONDS = 900  # 15 minutes (TMAS-style interval)


def bucket_start(ts: float, bucket_seconds: int = DEFAULT_BUCKET_SECONDS) -> int:
    """Floor a timestamp to its bucket boundary (epoch-int seconds)."""
    try:
        s = int(bucket_seconds)
    except (TypeError, ValueError):
        s = DEFAULT_BUCKET_SECONDS
    if s <= 0:
        s = DEFAULT_BUCKET_SECONDS
    t = int(math.floor(float(ts)))
    return t - (t % s)


def _mean(values: Iterable[Any]) -> Optional[float]:
    nums = [float(v) for v in values
            if isinstance(v, (int, float)) and not isinstance(v, bool)
            and v == v and math.isfinite(float(v))]
    if not nums:
        return None
    return round(sum(nums) / len(nums), 3)


def _mean_of_dicts(dicts: Iterable[Dict[str, Any]]) -> Dict[str, float]:
    """Per-key mean over a list of per-metric dicts (None values ignored)."""
    keys: Dict[str, List[float]] = {}
    for d in dicts:
        if not isinstance(d, dict):
            continue
        for k, v in d.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) \
                    and v == v and math.isfinite(float(v)):
                keys.setdefault(str(k), []).append(float(v))
    return {k: round(sum(vs) / len(vs), 3) for k, vs in keys.items() if vs}


def build_metrics_rollup_rows(
    rows: Iterable[Dict[str, Any]],
    bucket_seconds: int = DEFAULT_BUCKET_SECONDS,
) -> List[Dict[str, Any]]:
    """Aggregate feed_metrics rows into 15-min rollup records.

    Input rows carry the persisted metric names (timestamp, feed_id,
    vehicles_count / avg_speed / congestion_level, and the planning
    `extra` breakdowns). Output: one dict per (bucket, feed):
        bucket_ts, feed_id, samples, vehicles_avg, speed_avg,
        congestion_avg, per_lane (vehicles_per_lane means),
        per_class (vehicle_type_counts means), vru (VRU count means --
        the exposure denominator for conflict rates, so it must survive
        the raw window the same way movements counts do)
    Missing columns degrade to None averages, never KeyError.
    """
    buckets: Dict[Tuple[int, str], Dict[str, Any]] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        ts = r.get("timestamp")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            continue
        b = bucket_start(float(ts), bucket_seconds)
        feed = str(r.get("feed_id", "unknown"))
        acc = buckets.setdefault((b, feed), {
            "bucket_ts": b, "feed_id": feed, "samples": 0,
            "_v": [], "_s": [], "_c": [],
            "_lanes": [], "_classes": [], "_vru": [],
        })
        acc["samples"] += 1
        acc["_v"].append(r.get("vehicles_count"))
        acc["_s"].append(r.get("avg_speed"))
        acc["_c"].append(r.get("congestion_level"))
        extra = r.get("extra")
        if isinstance(extra, dict):
            per_lane = extra.get("vehicles_per_lane")
            if isinstance(per_lane, dict):
                acc["_lanes"].append(per_lane)
            per_class = extra.get("vehicle_type_counts")
            if isinstance(per_class, dict):
                acc["_classes"].append(per_class)
            vru = extra.get("vru")
            if isinstance(vru, dict) and isinstance(vru.get("counts"), dict):
                acc["_vru"].append({
                    str(k): float(v)
                    for k, v in vru["counts"].items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                    and v == v
                })
    out: List[Dict[str, Any]] = []
    for acc in buckets.values():
        out.append({
            "bucket_ts": acc["bucket_ts"],
            "feed_id": acc["feed_id"],
            "samples": acc["samples"],
            "vehicles_avg": _mean(acc["_v"]),
            "speed_avg": _mean(acc["_s"]),
            "congestion_avg": _mean(acc["_c"]),
            "per_lane": _mean_of_dicts(acc["_lanes"]),
            "per_class": _mean_of_dicts(acc["_classes"]),
            "vru": _mean_of_dicts(acc["_vru"]),
            "movements": {},
        })
    out.sort(key=lambda d: (d["bucket_ts"], d["feed_id"]))
    return out


def build_movement_rollup(
    rows: Iterable[Dict[str, Any]],
    bucket_seconds: int = DEFAULT_BUCKET_SECONDS,
) -> Dict[Tuple[int, str], Dict[str, int]]:
    """Aggregate movement rows into {(bucket, feed): {movement: n}}.

    Timestamp column is last_seen on the movements rows (the track's
    final sighting, matching its feed_metrics clock).
    """
    out: Dict[Tuple[int, str], Dict[str, int]] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        ts = r.get("timestamp", r.get("last_seen"))
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            continue
        mv = r.get("movement")
        if not mv:
            continue
        key = (bucket_start(float(ts), bucket_seconds),
               str(r.get("feed_id", "unknown")))
        out.setdefault(key, {})
        out[key][str(mv)] = out[key].get(str(mv), 0) + 1
    return out


def build_safety_rollup(
    rows: Iterable[Dict[str, Any]],
    bucket_seconds: int = DEFAULT_BUCKET_SECONDS,
) -> Dict[Tuple[int, str], Dict[str, int]]:
    """Aggregate safety_events rows into {(bucket, feed): {subtype: n}}."""
    out: Dict[Tuple[int, str], Dict[str, int]] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        ts = r.get("timestamp")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            continue
        st = r.get("subtype") or "unknown"
        key = (bucket_start(float(ts), bucket_seconds),
               str(r.get("feed_id", "unknown")))
        out.setdefault(key, {})
        out[key][str(st)] = out[key].get(str(st), 0) + 1
    return out


def exposure_from_series(series: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Mean VRU exposure over a merged planning series (the rollup-tier
    counterpart of safety_rates.exposure_from_metrics for raw rows).

    Rollup rows carry `vru` as per-class count means over the bucket;
    the exposure number is the mean TOTAL VRUs per bucket (mean of
    per-bucket totals). Returns the same shape conventions as
    safety_rates so callers can mix both sources.
    """
    totals: List[float] = []
    for row in series or []:
        if not isinstance(row, dict):
            continue
        vru = row.get("vru")
        if not isinstance(vru, dict) or not vru:
            continue
        total = 0.0
        for v in vru.values():
            if isinstance(v, (int, float)) and not isinstance(v, bool) \
                    and v == v and math.isfinite(float(v)):
                total += float(v)
        totals.append(total)
    return {"exposure_mean_vru": _mean(totals),
            "exposure_buckets": len(totals)}


def merge_planning_series(
    raw_rows: Sequence[Dict[str, Any]],
    rollup_rows: Sequence[Dict[str, Any]],
    bucket_seconds: int = DEFAULT_BUCKET_SECONDS,
) -> List[Dict[str, Any]]:
    """Merge the raw (pre-cutoff-window) rows and the persisted rollups
    into one per-(bucket, feed) series. The split is by construction
    non-overlapping -- rollups only cover rows OLDER than the raw
    retention, raw rows only the recent window -- but this still guards
    against a re-run writing a rollup for a bucket that also has raw
    rows: the rollup's samples are counted separately and the newer
    raw aggregation is never silently overwritten (rollup first, raw
    overlaid, samples summed only when both land in the same bucket).

    raw_rows: live feed_metrics dicts (timestamp/feed_id/metric names).
    rollup_rows: persisted rollup dicts (bucket_ts/feed_id/vehicles_avg/
        speed_avg/congestion_avg/samples/per_lane/per_class/movements).
    """
    merged: Dict[Tuple[int, str], Dict[str, Any]] = {}

    def _ensure(bucket: int, feed: str) -> Dict[str, Any]:
        return merged.setdefault((bucket, feed), {
            "bucket_ts": bucket, "feed_id": feed, "samples": 0,
            "vehicles_avg": None, "speed_avg": None,
            "congestion_avg": None, "per_lane": {}, "per_class": {},
            "vru": {}, "movements": {},
        })

    for r in rollup_rows or []:
        if not isinstance(r, dict):
            continue
        b = r.get("bucket_ts")
        if not isinstance(b, (int, float)) or isinstance(b, bool):
            continue
        entry = _ensure(int(b), str(r.get("feed_id", "unknown")))
        entry["samples"] += int(r.get("samples") or 0)
        for k, ek in (("vehicles_avg", "vehicles_avg"),
                      ("speed_avg", "speed_avg"),
                      ("congestion_avg", "congestion_avg")):
            if r.get(k) is not None:
                entry[ek] = r.get(k)
        if isinstance(r.get("per_lane"), dict):
            entry["per_lane"].update(r["per_lane"])
        if isinstance(r.get("per_class"), dict):
            entry["per_class"].update(r["per_class"])
        if isinstance(r.get("vru"), dict):
            # Rollup-tier exposure: per-class VRU count means for the bucket.
            entry["vru"].update(r["vru"])
        if isinstance(r.get("movements"), dict):
            for mv_k, mv_v in r["movements"].items():
                entry["movements"][mv_k] = entry["movements"].get(mv_k, 0) + int(mv_v or 0)

    # Raw rows: aggregate their bucket, then overlay (samples add; scalar
    # means take the raw value, which is the fresher side of any split).
    raw_buckets = build_metrics_rollup_rows(raw_rows or [], bucket_seconds)
    for rb in raw_buckets:
        entry = _ensure(rb["bucket_ts"], rb["feed_id"])
        entry["samples"] += rb["samples"]
        for k in ("vehicles_avg", "speed_avg", "congestion_avg"):
            if rb.get(k) is not None:
                entry[k] = rb[k]
        if rb.get("per_lane"):
            entry["per_lane"].update(rb["per_lane"])
        if rb.get("per_class"):
            entry["per_class"].update(rb["per_class"])
        if rb.get("vru"):
            entry["vru"].update(rb["vru"])

    series = sorted(merged.values(), key=lambda d: (d["bucket_ts"], d["feed_id"]))
    return series