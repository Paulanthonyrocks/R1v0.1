"""Corridor GeoJSON export (capability-review Tier 2, item 8).

Joins the planning count matrix (metrics_rollups + feed_metrics merge) and
optional VRU conflict counts onto the road registry, emitting an RFC 7946
GeoJSON FeatureCollection ready for GIS tools (QGIS, Kepler, Mapbox, PostGIS).

Pure stdlib so it loads standalone in tests without numpy/pandas/sqlalchemy.
Coordinates strictly follow RFC 7946 `[longitude, latitude]` order.
"""

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

EARTH_RADIUS_M = 6371008.8


def _is_finite_num(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == value
        and math.isfinite(float(value))
    )


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def _road_field(road: Any, name: str, default: Any = None) -> Any:
    if isinstance(road, dict):
        return road.get(name, default)
    return getattr(road, name, default)


def _extract_polyline_lnglat(road: Any) -> Tuple[List[List[float]], float]:
    """Return (RFC 7946 [[lng, lat], ...], length_m) for a Road model or dict."""
    pts = _road_field(road, "polyline") or []
    latlng: List[Tuple[float, float]] = []
    for p in pts:
        if isinstance(p, dict):
            lat, lng = p.get("lat"), p.get("lng")
        else:
            lat, lng = getattr(p, "lat", None), getattr(p, "lng", None)
        if not (_is_finite_num(lat) and _is_finite_num(lng)):
            continue
        latlng.append((float(lat), float(lng)))

    length_m = sum(
        _haversine_m(latlng[i][0], latlng[i][1], latlng[i + 1][0], latlng[i + 1][1])
        for i in range(len(latlng) - 1)
    )
    coords = [[lng, lat] for lat, lng in latlng]
    return coords, round(length_m, 1)


def _weighted_mean(pairs: Sequence[Tuple[float, float]]) -> Optional[float]:
    """Weighted mean of (value, weight) pairs; falls back to unweighted when
    total weight is zero."""
    if not pairs:
        return None
    total_w = sum(w for _, w in pairs if w > 0)
    if total_w > 0:
        return round(sum(v * w for v, w in pairs if w > 0) / total_w, 3)
    return round(sum(v for v, _ in pairs) / len(pairs), 3)


def _weighted_mean_of_dicts(
    entries: Sequence[Tuple[Dict[str, Any], float]]
) -> Dict[str, float]:
    """Per-key sample-weighted mean across (dict, weight) entries."""
    acc: Dict[str, List[Tuple[float, float]]] = {}
    for d, w in entries:
        if not isinstance(d, dict):
            continue
        for k, v in d.items():
            if _is_finite_num(v):
                acc.setdefault(str(k), []).append((float(v), w))
    out: Dict[str, float] = {}
    for k in sorted(acc):
        val = _weighted_mean(acc[k])
        if val is not None:
            out[k] = val
    return out


def _sum_dicts(dicts: Iterable[Any]) -> Dict[str, int]:
    """Sum integer counts per key across dicts (sorted output keys)."""
    acc: Dict[str, int] = {}
    for d in dicts:
        if not isinstance(d, dict):
            continue
        for k, v in d.items():
            if _is_finite_num(v):
                acc[str(k)] = acc.get(str(k), 0) + int(round(float(v)))
    return {k: acc[k] for k in sorted(acc)}


def _empty_accumulator() -> Dict[str, Any]:
    return {
        "feeds": set(),
        "samples": 0,
        "bucket_count": 0,
        "vehicles": [],
        "speeds": [],
        "congestions": [],
        "per_class": [],
        "per_lane": [],
        "vru": [],
        "movements": [],
        "vru_conflicts": 0,
    }


def _add_bucket(acc: Dict[str, Any], row: Dict[str, Any]) -> None:
    fid = row.get("feed_id")
    if fid is not None:
        acc["feeds"].add(str(fid))
    raw_samples = row.get("samples")
    samples = int(raw_samples) if _is_finite_num(raw_samples) and int(raw_samples) > 0 else 0
    weight = float(samples) if samples > 0 else 1.0
    acc["samples"] += samples
    acc["bucket_count"] += 1

    if _is_finite_num(row.get("vehicles_avg")):
        acc["vehicles"].append((float(row["vehicles_avg"]), weight))
    if _is_finite_num(row.get("speed_avg")):
        acc["speeds"].append((float(row["speed_avg"]), weight))
    if _is_finite_num(row.get("congestion_avg")):
        acc["congestions"].append((float(row["congestion_avg"]), weight))
    if isinstance(row.get("per_class"), dict) and row["per_class"]:
        acc["per_class"].append((row["per_class"], weight))
    if isinstance(row.get("per_lane"), dict) and row["per_lane"]:
        acc["per_lane"].append((row["per_lane"], weight))
    if isinstance(row.get("vru"), dict) and row["vru"]:
        acc["vru"].append((row["vru"], weight))
    if isinstance(row.get("movements"), dict) and row["movements"]:
        acc["movements"].append(row["movements"])


def _finalize_metrics(acc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "feeds": sorted(acc["feeds"]),
        "feed_count": len(acc["feeds"]),
        "samples": acc["samples"],
        "bucket_count": acc["bucket_count"],
        "vehicles_avg": _weighted_mean(acc["vehicles"]),
        "speed_avg": _weighted_mean(acc["speeds"]),
        "congestion_avg": _weighted_mean(acc["congestions"]),
        "per_class": _weighted_mean_of_dicts(acc["per_class"]),
        "per_lane": _weighted_mean_of_dicts(acc["per_lane"]),
        "vru": _weighted_mean_of_dicts(acc["vru"]),
        "movements": _sum_dicts(acc["movements"]),
        "vru_conflicts": int(acc["vru_conflicts"]),
    }


def _resolve_road_id(
    feed_id: str,
    feed_geo: Dict[str, Optional[Dict[str, Any]]],
    known_road_ids: set,
) -> Optional[str]:
    snap = feed_geo.get(feed_id)
    if not isinstance(snap, dict):
        return None
    if snap.get("found") and snap.get("road_id"):
        rid = str(snap["road_id"])
        if rid in known_road_ids:
            return rid
    return None


def build_corridor_geojson(
    roads: Sequence[Any],
    matrix_buckets: Sequence[Dict[str, Any]],
    feed_geo: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
    feed_coords: Optional[Dict[str, Tuple[float, float]]] = None,
    vru_by_feed: Optional[Dict[str, int]] = None,
    hours: int = 24,
    bucket_minutes: int = 15,
    include_unplaced_points: bool = True,
) -> Dict[str, Any]:
    """Build an RFC 7946 GeoJSON FeatureCollection joining planning metrics
    onto registered road corridors.

    Args:
        roads: Sequence of Road models or dicts (id, name, polyline, ...).
        matrix_buckets: `buckets` list from `DatabaseManager.get_count_matrix`.
        feed_geo: Optional `{feed_id: describe_snap(...) result}`.
        feed_coords: Optional `{feed_id: (lat, lng)}` for unplaced Point features.
        vru_by_feed: Optional `{feed_id: conflict_count}` from VRU summary.
        hours: Query window length in hours (metadata).
        bucket_minutes: Bucket size in minutes (metadata).
        include_unplaced_points: Emit Point features for unplaced feeds with
            valid (lat, lng) coordinates.
    """
    feed_geo = feed_geo or {}
    feed_coords = feed_coords or {}
    vru_by_feed = vru_by_feed or {}

    road_list = list(roads or [])
    known_road_ids = {
        str(_road_field(r, "id"))
        for r in road_list
        if _road_field(r, "id") is not None
    }

    road_acc: Dict[str, Dict[str, Any]] = {rid: _empty_accumulator() for rid in known_road_ids}
    unplaced_acc: Dict[str, Dict[str, Any]] = {}
    placed_feeds: set = set()
    all_movements: List[Dict[str, Any]] = []

    # Pre-register placed feeds even if they have no buckets yet in the window.
    for fid in sorted(feed_geo):
        rid = _resolve_road_id(fid, feed_geo, known_road_ids)
        if rid is not None:
            road_acc[rid]["feeds"].add(fid)
            placed_feeds.add(fid)

    # Fold count-matrix buckets onto their road corridor (or unplaced feed).
    for row in matrix_buckets or []:
        if not isinstance(row, dict):
            continue
        fid = str(row.get("feed_id", "unknown"))
        if isinstance(row.get("movements"), dict) and row["movements"]:
            all_movements.append(row["movements"])
        rid = _resolve_road_id(fid, feed_geo, known_road_ids)
        if rid is not None:
            _add_bucket(road_acc[rid], row)
            placed_feeds.add(fid)
        else:
            acc = unplaced_acc.setdefault(fid, _empty_accumulator())
            _add_bucket(acc, row)

    # Fold optional VRU near-miss conflict counts.
    for fid, count in vru_by_feed.items():
        if not _is_finite_num(count):
            continue
        n = int(round(float(count)))
        sfid = str(fid)
        rid = _resolve_road_id(sfid, feed_geo, known_road_ids)
        if rid is not None:
            road_acc[rid]["feeds"].add(sfid)
            road_acc[rid]["vru_conflicts"] += n
            placed_feeds.add(sfid)
        else:
            acc = unplaced_acc.setdefault(sfid, _empty_accumulator())
            acc["feeds"].add(sfid)
            acc["vru_conflicts"] += n

    features: List[Dict[str, Any]] = []
    for road in sorted(road_list, key=lambda r: str(_road_field(r, "name") or "").lower()):
        rid_raw = _road_field(road, "id")
        if rid_raw is None:
            continue
        rid = str(rid_raw)
        coords, length_m = _extract_polyline_lnglat(road)
        if len(coords) < 2:
            # Skip degenerate geometry that would violate RFC 7946 LineString (>=2 positions).
            continue
        metrics = _finalize_metrics(road_acc[rid])
        props: Dict[str, Any] = {
            "feature_kind": "corridor",
            "road_id": rid,
            "road_name": _road_field(road, "name"),
            "speed_limit_kmh": _road_field(road, "speed_limit_kmh"),
            "one_way_bearing_deg": _road_field(road, "one_way_bearing_deg"),
            "intersection_ids": list(_road_field(road, "intersection_ids") or []),
            "length_m": length_m,
            **metrics,
        }
        features.append({
            "type": "Feature",
            "id": rid,
            "geometry": {
                "type": "LineString",
                "coordinates": coords,
            },
            "properties": props,
        })

    unplaced_ids = sorted(unplaced_acc)
    if include_unplaced_points:
        for fid in unplaced_ids:
            coord = feed_coords.get(fid)
            if not (
                isinstance(coord, (tuple, list))
                and len(coord) == 2
                and _is_finite_num(coord[0])
                and _is_finite_num(coord[1])
            ):
                continue
            lat, lng = float(coord[0]), float(coord[1])
            metrics = _finalize_metrics(unplaced_acc[fid])
            features.append({
                "type": "Feature",
                "id": f"feed:{fid}",
                "geometry": {
                    "type": "Point",
                    "coordinates": [lng, lat],
                },
                "properties": {
                    "feature_kind": "unplaced_feed",
                    "feed_id": fid,
                    "road_id": None,
                    **metrics,
                },
            })

    return {
        "type": "FeatureCollection",
        "features": features,
        "metadata": {
            "hours": int(hours),
            "bucket_minutes": int(bucket_minutes),
            "road_count": len([f for f in features if f["properties"]["feature_kind"] == "corridor"]),
            "placed_feed_count": len(placed_feeds),
            "unplaced_feeds": unplaced_ids,
            "movement_totals": _sum_dicts(all_movements),
            "provenance": {
                "format": "RFC 7946 GeoJSON ([longitude, latitude])",
                "method": "road registry join onto metrics_rollups + feed_metrics merge",
                "aggregation": "sample-weighted means for rates/counts; summed totals for movements and VRU conflicts",
                "geometry": "pixel-space metrics; per-lane from positional bands; unplaced feeds kept visible",
                "confidence": "means over instantaneous per-frame metrics (not passage counts); movement counts are exact classified-track totals",
            },
        },
    }
