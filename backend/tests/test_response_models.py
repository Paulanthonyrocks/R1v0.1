"""Response-contract regressions for the REST surface.

Two guards:
1. Source-level: every HTTP route decorator under app/routers/ must declare
   `response_model` explicitly (`None` is valid for streamed/file/CSV/204
   bodies). A route without it silently documents no schema.
2. Payload-level: each read-path response model must validate representative
   success AND degraded/error payloads without raising, and must not drop any
   key the service sent (extra="allow" aggregates).

Pure stdlib + pydantic: model imports do not touch the app service chain, so
this runs in the constrained local venv as well as on the host.
"""
import ast
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List

from pydantic import TypeAdapter

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.analysis import (  # noqa: E402
    CountMatrixResponse,
    EmissionsResponse,
    FeedHealthRow,
    HeatmapRoadPoint,
    IncidentLifecycleResponse,
    MovementSummaryResponse,
    NegativeSample,
    ODMatrixResponse,
    SafetyEventStatsResponse,
    TrackSummaryRow,
    VehicleJourney,
    VRUConflictSummaryResponse,
    VRUNetworkResponse,
    WeatherObservationRow,
)
from app.models.common import APIResponse  # noqa: E402
from app.models.incidents import (  # noqa: E402
    EvidenceExportResponse,
    EvidenceManifest,
    EvidenceVerifyReport,
    Incident,
    IncidentEscalationsResponse,
)
from app.models.pavement import PavementReportsResponse  # noqa: E402
from app.models.routing import (  # noqa: E402
    MessageResponse,
    RouteHistoryAnalyticsResponse,
    WorkZonesResponse,
)
from app.models.signals import SignalPhaseChangeResponse  # noqa: E402

ROUTER_METHODS = {"get", "post", "put", "patch", "delete"}


def _keys(d):
    out = set()
    if isinstance(d, dict):
        for k, v in d.items():
            out.add(k)
            out.update(_keys(v))
    elif isinstance(d, list):
        for i in d:
            out.update(_keys(i))
    return out


class TestEveryRouteDeclaresResponseModel(unittest.TestCase):
    def test_no_route_lacks_response_model(self):
        routers = ROOT / "app" / "routers"
        missing = []
        total = 0
        for path in sorted(routers.glob("*.py")):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for dec in node.decorator_list:
                    if not (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr in ROUTER_METHODS
                    ):
                        continue
                    total += 1
                    if "response_model" not in {kw.arg for kw in dec.keywords}:
                        route = dec.args[0].value if dec.args else "?"
                        missing.append(f"{path.name}:{node.lineno} {dec.func.attr.upper()} {route}")
        self.assertGreater(total, 100, "router scan found no routes — wrong path?")
        self.assertEqual(missing, [], f"routes missing response_model: {missing}")


class TestPayloadRoundTrip(unittest.TestCase):
    def _roundtrip(self, name, model, payload):
        ta = TypeAdapter(model)
        dumped = ta.dump_python(ta.validate_python(payload), mode="json")
        dropped = _keys(payload) - _keys(dumped)
        self.assertEqual(dropped, set(), f"{name}: dropped keys {dropped}")
        return dumped

    def test_escalations_bulk(self):
        self._roundtrip(
            "bulk escalations",
            IncidentEscalationsResponse,
            {
                "states": {
                    "i1": {"state": "OVERDUE", "level": "command"},
                    "i2": {"state": "ACKED", "level": None},
                },
                "missing": ["gone1"],
            },
        )

    def test_evidence_manifest_live_and_sealed(self):
        live = {
            "incident_id": "i1",
            "type": "ACCIDENT",
            "severity": "HIGH",
            "feed_id": "Feed_1",
            "timestamp": 1766000000.0,
            "snapshots": [],
            "clip": None,
            "clip_unavailable": True,
            "bundled_at": 1766000001.2,
        }
        self._roundtrip("manifest live", EvidenceManifest, live)
        sealed = dict(
            live,
            snapshots=["s1.jpg"],
            sealed=True,
            key_id="dev-local",
            integrity={"scheme": "hmac-sha256", "signature": "abc"},
            artefacts=[{"name": "s1.jpg", "sha256": "deadbeef"}],
        )
        self._roundtrip("manifest sealed", EvidenceManifest, sealed)

    def test_evidence_verify_reports(self):
        ok = {
            "valid": True,
            "reason": None,
            "signature_valid": True,
            "manifest_digest_valid": True,
            "artefacts_valid": True,
            "scheme": "hmac-sha256",
            "non_repudiation": False,
            "artefacts": [
                {
                    "name": "s1.jpg",
                    "ok": True,
                    "present": True,
                    "expected_sha256": "a",
                    "actual_sha256": "a",
                }
            ],
            "verified_at": 1766000009.0,
            "incident_id": "i1",
            "sealed": True,
            "key_id": "dev-local",
        }
        self._roundtrip("verify ok", EvidenceVerifyReport, ok)
        missing = {
            "valid": False,
            "sealed": False,
            "reason": "no bundle for incident i1",
            "incident_id": "i1",
            "artefacts": [],
        }
        self._roundtrip("verify missing", EvidenceVerifyReport, missing)
        release_missing = {
            "valid": False,
            "sealed": False,
            "reason": "no release produced for incident i1",
            "incident_id": "i1",
            "document": "masked_release",
            "artefacts": [],
        }
        self._roundtrip("release verify missing", EvidenceVerifyReport, release_missing)
        release_ok = dict(
            ok,
            document="masked_release",
            privacy={"masked": True},
            derived_from_bundle_digest="abc",
        )
        self._roundtrip("release verify ok", EvidenceVerifyReport, release_ok)

    def test_evidence_export(self):
        self._roundtrip(
            "evidence export",
            EvidenceExportResponse,
            {
                "incident_id": "i1",
                "release_dir": "/tmp/x",
                "privacy_enabled": True,
                "snapshots_total": 2,
                "snapshots_masked": 2,
                "fully_masked": True,
                "results": [{"name": "a.jpg", "masked": True, "reason": None}],
                "release_sealed": True,
                "release_integrity": {"scheme": "hmac-sha256"},
                "release_key_id": "dev-local",
                "derived_from_bundle_digest": "abc",
            },
        )

    def test_incident_search_rows(self):
        self._roundtrip(
            "incident search",
            List[Incident],
            [
                {
                    "id": "i1",
                    "feed_id": "Feed_1",
                    "type": "ACCIDENT",
                    "severity": "HIGH",
                    "description": "x",
                    "latitude": None,
                    "longitude": None,
                    "snapshot_path": None,
                    "status": "REPORTED",
                    "timestamp": 1766000000.0,
                    "created_at": "2026-12-21T18:00:00+00:00",
                    "updated_at": "2026-12-21T18:00:00+00:00",
                    "assigned_to": None,
                    "resolution_notes": None,
                }
            ],
        )

    def test_od_matrix_ok_and_error_paths(self):
        self._roundtrip(
            "od matrix ok",
            ODMatrixResponse,
            {"matrix": {"Feed_1": {"Feed_2": 3}}, "metadata": {"total_vehicles": 5}},
        )
        self._roundtrip("od matrix error", ODMatrixResponse, {"error": "boom"})

    def test_heatmap_road_points(self):
        self._roundtrip(
            "heatmap roads",
            List[HeatmapRoadPoint],
            [
                {
                    "feed_id": "Feed_1",
                    "latitude": 6.5,
                    "longitude": 3.4,
                    "road_id": "r1",
                    "road_name": "Main",
                    "chainage_m": 400.0,
                    "road_bearing_deg": 90.0,
                    "off_road_m": 5.0,
                }
            ],
        )

    def test_movement_summary_ok_and_error(self):
        self._roundtrip(
            "movements ok",
            MovementSummaryResponse,
            {
                "total": 10,
                "by_movement": {"left": 2, "through": 8},
                "by_lane_transition": {"1->2": 3},
                "by_class": {"car": 10},
                "first_seen": 1.0,
                "last_seen": 2.0,
                "hours": 24,
                "feed_id": None,
                "provenance": {"method": "trajectory_classification"},
            },
        )
        self._roundtrip(
            "movements error",
            MovementSummaryResponse,
            {
                "total": 0,
                "by_movement": {},
                "by_lane_transition": {},
                "by_class": {},
                "first_seen": None,
                "last_seen": None,
                "provenance": {"method": "unavailable"},
            },
        )

    def test_count_matrix(self):
        self._roundtrip(
            "count matrix",
            CountMatrixResponse,
            {
                "hours": 24,
                "bucket_minutes": 15,
                "feed_id": None,
                "buckets": [
                    {
                        "bucket_ts": 1,
                        "per_lane": {"1": 2},
                        "per_class": {"car": 3},
                        "movements": {"left": 1},
                    }
                ],
                "movement_totals": {"left": 1},
                "provenance": {"method": "metrics_rollups + feed_metrics merge"},
            },
        )

    def test_vru_summary_and_network(self):
        self._roundtrip(
            "vru summary",
            VRUConflictSummaryResponse,
            {
                "hours": 24,
                "feed_id": None,
                "total": 3,
                "by_feed": {"Feed_1": 3},
                "by_vru_class": {"pedestrian": 3},
                "by_severity": {"HIGH": 1},
                "top_conflicts": [{"vehicle_id": "v1", "conflicts": 2}],
                "mean_ttc_sec": 2.5,
                "conflict_rate": {"conflicts": 3, "exposure_mean_vru": 4.0},
                "provenance": {"method": "safety_events"},
            },
        )
        self._roundtrip(
            "vru network",
            VRUNetworkResponse,
            {
                "hours": 24,
                "bucket_m": 100.0,
                "corridors": {
                    "r1@0m": {
                        "conflicts": 2,
                        "feeds": ["Feed_1"],
                        "exposure_mean_vru": 4.0,
                        "conflicts_per_1000_exposure": 500.0,
                    }
                },
                "labels": {"r1@0m": {"road_id": "r1"}},
                "total_conflicts": 2,
                "provenance": {"method": "registry re-key"},
            },
        )
        self._roundtrip("vru network error", VRUNetworkResponse, {"error": "boom"})

    def test_negative_samples(self):
        self._roundtrip(
            "negative samples",
            List[NegativeSample],
            [
                {
                    "timestamp": 1766000000.0,
                    "feed_id": "Feed_1",
                    "frame_index": 10,
                    "image_path": "/x.jpg",
                    "n_band_detections": 1,
                    "n_detections": 5,
                    "band_conf_min": 0.2,
                    "band_conf_max": 0.4,
                    "meta": {"a": 1},
                }
            ],
        )

    def test_emissions_ok_and_degraded(self):
        self._roundtrip(
            "emissions ok",
            EmissionsResponse,
            {
                "hourly_co2_kg": 1.234,
                "active_vehicles": 5,
                "avg_speed_kmh": 30.0,
                "method": "backend_real_metrics_heuristic",
                "window_hours": 1,
            },
        )
        self._roundtrip(
            "emissions degraded",
            EmissionsResponse,
            {"hourly_co2_kg": 0.0, "method": "degraded", "error": "no metrics"},
        )

    def test_track_summaries_and_journeys(self):
        self._roundtrip(
            "track summaries",
            List[TrackSummaryRow],
            [
                {
                    "feed_id": "Feed_1",
                    "track_id": "Feed_1__abc",
                    "global_vehicle_id": "g1",
                    "class_id": 2,
                    "class_name": "car",
                    "hits": 10,
                    "duration_seconds": 2.5,
                    "last_seen": 1766000000.0,
                    "last_speed": 12.3,
                    "lane": 1,
                    "occluded": 0,
                    "license_plate": None,
                }
            ],
        )
        self._roundtrip(
            "journeys",
            List[VehicleJourney],
            [
                {
                    "global_vehicle_id": "g1",
                    "legs": [
                        {"feed_id": "Feed_1", "first_seen": 1.0, "last_seen": 2.0, "samples": 5},
                        {"feed_id": "Feed_2", "first_seen": 10.0, "last_seen": 12.0, "samples": 8},
                    ],
                }
            ],
        )

    def test_safety_stats_health_weather_lifecycle(self):
        self._roundtrip(
            "safety stats",
            SafetyEventStatsResponse,
            {
                "hours": 24,
                "by_feed": {
                    "Feed_1": {
                        "events": 2,
                        "subtypes": {"vru_near_miss": 2},
                        "events_per_1000_vehicles": 1.2,
                    }
                },
                "total_events": 2,
                "vehicles_observed": 100,
                "events_per_1000_vehicles": 20.0,
            },
        )
        self._roundtrip(
            "safety stats error",
            SafetyEventStatsResponse,
            {"hours": 24, "by_feed": {}, "total_events": 0, "error": "boom"},
        )
        self._roundtrip(
            "feed health",
            List[FeedHealthRow],
            [
                {
                    "timestamp": 1766000000.0,
                    "feed_id": "Feed_1",
                    "status": "ONLINE",
                    "fps": 5.0,
                    "error": None,
                    "slot": 1,
                }
            ],
        )
        self._roundtrip(
            "weather observations",
            List[WeatherObservationRow],
            [
                {
                    "timestamp": 1766000000.0,
                    "latitude": 6.5,
                    "longitude": 3.4,
                    "temperature_c": 29.5,
                    "conditions": "Clear",
                    "wind_speed_ms": 2.0,
                    "precip_probability": 0.1,
                    "provider": "open-meteo",
                }
            ],
        )
        self._roundtrip(
            "incident lifecycle ok",
            IncidentLifecycleResponse,
            {
                "hours": 24,
                "total": 5,
                "open": 2,
                "closed": 3,
                "by_severity": {"HIGH": 2},
                "mean_seconds_to_last_update": 12.0,
                "median_seconds_to_last_update": 10.0,
            },
        )
        self._roundtrip(
            "incident lifecycle error",
            IncidentLifecycleResponse,
            {"hours": 24, "total": 0, "open": 0, "closed": 0, "error": "boom"},
        )

    def test_action_responses(self):
        self._roundtrip("message", MessageResponse, {"message": "ok"})
        self._roundtrip("history analytics empty", RouteHistoryAnalyticsResponse, {"message": "No route history found."})
        self._roundtrip(
            "history analytics ok",
            RouteHistoryAnalyticsResponse,
            {
                "most_common_routes": [{"start": "a", "end": "b", "count": 2}],
                "time_of_day_histogram": {"morning": 2},
                "average_distance_km": 5.5,
                "average_duration_min": 12.0,
                "total_routes_analyzed": 3,
            },
        )
        self._roundtrip("work zones", WorkZonesResponse, {"work_zones": []})
        self._roundtrip(
            "signal phase change",
            SignalPhaseChangeResponse,
            {"message": "Signal phase change accepted.", "signal_id": "s1", "phase": "green"},
        )
        self._roundtrip(
            "pavement reports",
            PavementReportsResponse,
            {"reports": [{"name": "r.json", "size": 10, "modified": 1.0}], "report_dir": "/tmp/x"},
        )
        self._roundtrip(
            "api response dict",
            APIResponse[Dict[str, Any]],
            {"status": "success", "message": "ok", "data": {"feed_id": "Feed_1", "samples": []}},
        )


if __name__ == "__main__":
    unittest.main()
