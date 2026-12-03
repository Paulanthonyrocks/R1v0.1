"""Tests for ResultProcessor._backfill_geo_coords (geo backfill ordering fix,
2026-12-03 audit).

The backfill used to live ONLY in _process_frame_data -- the DISPLAY dedup
path -- while the analytics hook fires per frame from
_route_safety_and_analytics on the safety queue. Every NON-deduped frame in
a burst therefore reached AnalyticsService.process_feed_metrics with no
latitude/longitude and was rejected wholesale ("Cannot add to
TrafficDataCache"): 2,708 rejections in the Dec-3 run, 91% of them on the
burstiest feed (Feed_2), leaving TrafficDataCache near-empty and 29 signal
adjustments unsuggested.

These tests extract the method from the REAL source with `ast` (same
load-by-path pattern as the other light tests here) so result_processor.py
-- which imports msgpack and the whole app chain -- never needs importing.
Written as unittest.TestCase so BOTH `python -m unittest` and pytest collect
them (bare def test_* functions are invisible to unittest and report a
false "Ran 0 tests" green).

A negative control proves the key assertions can actually fail: the
never-overwrite check is re-run against a deliberately broken copy of the
function with its None-guards removed.
"""

import ast
import unittest
from pathlib import Path
from typing import Optional

_SRC = Path(__file__).resolve().parents[1] / "app" / "services" / "result_processor.py"


def _load_helper(source: Optional[str] = None):
    """Extract _backfill_geo_coords from the real (or mutated) source."""
    src = source if source is not None else _SRC.read_text()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "ResultProcessor"
    )
    fn = next(
        n for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_backfill_geo_coords"
    )
    ns = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<extracted>", "exec"), ns)
    return ns["_backfill_geo_coords"]


class _Cfg:
    def __init__(self, lat=None, lon=None):
        self.latitude = lat
        self.longitude = lon


class _Registry:
    def __init__(self, cfg):
        self._cfg = cfg

    def get_entry(self, feed_id):
        if self._cfg is None:
            return None
        return {"config_info": self._cfg}


class _Self:
    def __init__(self, cfg):
        self.registry = _Registry(cfg)


class _RegistryNoConfigInfo:
    def get_entry(self, feed_id):
        return {"status": "running"}  # entry exists, no config_info key


class _SelfNoConfigInfo:
    registry = _RegistryNoConfigInfo()


class GeoBackfillTests(unittest.TestCase):
    def setUp(self):
        self.backfill = _load_helper()

    def test_fills_missing_coords_from_registry(self):
        metrics = {"total_vehicles": 5}
        self.backfill(_Self(_Cfg(34.0522, -118.2437)), "Feed_1", metrics)
        self.assertEqual(metrics["latitude"], 34.0522)
        self.assertEqual(metrics["longitude"], -118.2437)

    def test_idempotent_on_shared_dict(self):
        """_route_safety_and_analytics runs first, then _process_frame_data
        sees the same dict on the display path: the second call must not
        change anything (nor raise)."""
        metrics = {}
        self.backfill(_Self(_Cfg(34.05, -118.24)), "Feed_1", metrics)
        snapshot = dict(metrics)
        self.backfill(_Self(_Cfg(34.05, -118.24)), "Feed_1", metrics)
        self.assertEqual(metrics, snapshot)

    def test_never_overwrites_feed_supplied_coords(self):
        metrics = {"latitude": 40.7128, "longitude": -74.0060}
        self.backfill(_Self(_Cfg(34.05, -118.24)), "Feed_1", metrics)
        self.assertEqual(metrics["latitude"], 40.7128)
        self.assertEqual(metrics["longitude"], -74.0060)

    def test_missing_registry_entry_is_silent_noop(self):
        metrics = {"total_vehicles": 1}
        self.backfill(_Self(None), "Feed_X", metrics)
        self.assertNotIn("latitude", metrics)

    def test_entry_without_config_info_is_silent_noop(self):
        metrics = {"total_vehicles": 1}
        self.backfill(_SelfNoConfigInfo(), "Feed_1", metrics)
        self.assertNotIn("latitude", metrics)

    def test_config_with_none_coords_is_silent_noop(self):
        metrics = {"total_vehicles": 1}
        self.backfill(_Self(_Cfg(None, None)), "Feed_1", metrics)
        self.assertNotIn("latitude", metrics)

    def test_none_metrics_is_noop(self):
        # must not raise -- the hook path passes whatever the worker sent
        self.backfill(_Self(_Cfg(1.0, 2.0)), "Feed_1", None)

    def test_negative_control_never_overwrite_check_can_fail(self):
        """Prove the assertion above bites: strip the None-guards from a copy
        of the helper and confirm feed-supplied coords get clobbered."""
        src = _SRC.read_text()
        broken_src = src.replace(
            'if metrics.get("latitude") is None:', "if True:"
        ).replace(
            'if metrics.get("longitude") is None:', "if True:"
        )
        self.assertNotEqual(broken_src, src, "mutation did not apply")
        broken = _load_helper(broken_src)
        metrics = {"latitude": 40.7128, "longitude": -74.0060}
        broken(_Self(_Cfg(34.05, -118.24)), "Feed_1", metrics)
        self.assertEqual(metrics["latitude"], 34.05)


if __name__ == "__main__":
    unittest.main()