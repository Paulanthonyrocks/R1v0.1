"""Tests for ConnectionManager.update_client_latency RTT-transition logging.

Why: RTT used to reach the log only at reap time (the "no PONG within ...
rtt=" line) and at DEBUG per PONG. In the 2026-12-04 run a client was reaped
at rtt=17538ms -- the link had been degrading for minutes and the only prior
default-level evidence was a sender send-timeout line with no RTT on it. The
transition logging (degraded WARNING on entry, rate-limited repeat, INFO on
recovery) makes the degradation itself visible.

These tests extract the REAL method with ast (same load-by-path pattern as
the other light tests here) and drive it against a stub self with a
controllable clock, so no app import (fastapi/starlette) is needed. Written
as unittest.TestCase so BOTH `python -m unittest` and pytest collect them.
"""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "app" / "websocket" / "connection_manager.py"


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def advance(self, s):
        self.t += s


class _Logger:
    def __init__(self):
        self.lines = []

    def warning(self, msg):
        self.lines.append(("WARNING", msg))

    def info(self, msg):
        self.lines.append(("INFO", msg))

    def debug(self, msg):
        self.lines.append(("DEBUG", msg))


def _load_update_latency():
    src = _SRC.read_text()
    tree = ast.parse(src)
    cls = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "ConnectionManager"
    )
    fn = next(
        n for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "update_client_latency"
    )
    clock = _Clock()
    logger = _Logger()
    ns = {"time": clock, "logger": logger, "Dict": dict, "Optional": object}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<extracted>", "exec"), ns)
    return ns["update_client_latency"], clock, logger


class _Self:
    """Stub carrying only the attributes the method touches."""

    def __init__(self):
        self.active_connections = {"c1": object()}
        self.client_latencies = {}
        self._rtt_degraded = {}
        self._last_rtt_warn_ts = {}
        self._sampled_rtt_clients = set()
        self.RTT_DEGRADED_MS = 3000.0
        self.RTT_WARN_INTERVAL_S = 60.0
        self.resizes = 0

    def _maybe_resize_low_priority_queue(self, client_id):
        self.resizes += 1


class RttVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.update, self.clock, self.logger = _load_update_latency()
        self.me = _Self()

    def _samples(self, client_id, values, step_s=10.0):
        for v in values:
            self.update(self.me, client_id, v)
            self.clock.advance(step_s)

    def _loud(self):
        """WARNING/INFO lines only -- the method always ends with a DEBUG
        'Updated latency' line, which is not a visibility signal."""
        return [lvl for lvl, _ in self.logger.lines if lvl in ("WARNING", "INFO")]

    def test_degradation_logs_one_warning_with_rtt(self):
        self.update(self.me, "c1", 400.0)          # healthy: no WARNING/INFO
        self.assertEqual(self._loud(), [])
        self.update(self.me, "c1", 12000.0)        # crosses into degraded
        warnings = [m for lvl, m in self.logger.lines if lvl == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("rtt=12000ms", warnings[0])
        self.assertIn("[WS-RTT] c1 link degraded", warnings[0])
        self.assertTrue(self.me._rtt_degraded["c1"])

    def test_healthy_samples_never_warn(self):
        self._samples("c1", [50, 120, 900, 2500])
        self.assertEqual(self._loud(), [])

    def test_still_degraded_repeat_is_rate_limited(self):
        self.update(self.me, "c1", 12000.0)        # entry warning
        self.clock.advance(30.0)
        self.update(self.me, "c1", 11000.0)        # < 60s: no repeat
        self.assertEqual(sum(1 for lvl, _ in self.logger.lines if lvl == "WARNING"), 1)
        self.clock.advance(45.0)                   # total 75s since entry
        self.update(self.me, "c1", 10500.0)        # >= 60s: repeat
        repeats = [m for lvl, m in self.logger.lines if lvl == "WARNING"]
        self.assertEqual(len(repeats), 2)
        self.assertIn("still degraded", repeats[1])

    def test_recovery_logs_info_once_and_clears_flag(self):
        self.update(self.me, "c1", 12000.0)        # degraded
        self.clock.advance(120.0)
        self.update(self.me, "c1", 800.0)          # recovered
        infos = [m for lvl, m in self.logger.lines if lvl == "INFO"]
        self.assertEqual(len(infos), 1)
        self.assertIn("link recovered", infos[0])
        self.assertFalse(self.me._rtt_degraded["c1"])
        # A later healthy sample does not re-log recovery.
        self.clock.advance(10.0)
        self.update(self.me, "c1", 900.0)
        self.assertEqual(len([m for lvl, m in self.logger.lines if lvl == "INFO"]), 1)

    def test_re_degradation_after_recovery_warns_again(self):
        self.update(self.me, "c1", 9000.0)
        self.update(self.me, "c1", 500.0)          # recovered
        self.update(self.me, "c1", 9000.0)         # degraded again
        warnings = [m for lvl, m in self.logger.lines if lvl == "WARNING"]
        self.assertEqual(len(warnings), 2)
        self.assertTrue(self.me._rtt_degraded["c1"])

    def test_negative_control_threshold_check_can_fail(self):
        """Prove the assertions bite: flip the threshold comparison so a
        5000ms sample is treated as healthy and confirm no warning fires
        (the opposite of the real method's behavior)."""
        src = _SRC.read_text().replace(
            "degraded = rtt_ms >= self.RTT_DEGRADED_MS",
            "degraded = rtt_ms <= self.RTT_DEGRADED_MS",
        )
        self.assertNotEqual(src, _SRC.read_text(), "mutation did not apply")
        tree = ast.parse(src)
        cls = next(
            n for n in tree.body
            if isinstance(n, ast.ClassDef) and n.name == "ConnectionManager"
        )
        fn = next(
            n for n in cls.body
            if isinstance(n, ast.FunctionDef) and n.name == "update_client_latency"
        )
        clock = _Clock()
        logger = _Logger()
        ns = {"time": clock, "logger": logger}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "<extracted>", "exec"), ns)
        me = _Self()
        ns["update_client_latency"](me, "c1", 5000.0)   # >= 3000 in reality
        self.assertEqual([lvl for lvl, _ in logger.lines if lvl != "DEBUG"], [])


if __name__ == "__main__":
    unittest.main()