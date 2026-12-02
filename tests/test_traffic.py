from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from spark.core import atomic_json
from spark.traffic import advance, collect, counter_key, ensure_counters, public_report
from tests.helpers import fixture


def ts(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()


class TrafficTests(unittest.TestCase):
    def setUp(self):
        self.m = fixture()
        self.k = counter_key(self.m["nodes"][0], "upload")
        self.t = ts("2026-01-31T23:59:50")

    def test_first_counter_then_increment(self):
        s = advance(None, self.m, {self.k: 100}, "boot-1", self.t)
        s = advance(s, self.m, {self.k: 160}, "boot-1", self.t + 5)
        self.assertEqual(public_report(s, self.m, self.t + 5)["total"], 160)

    def test_counter_reset_and_reboot(self):
        s = advance(None, self.m, {self.k: 100}, "boot-1", self.t)
        s = advance(s, self.m, {self.k: 5}, "boot-1", self.t + 1)
        s = advance(s, self.m, {self.k: 200}, "boot-2", self.t + 2)
        self.assertEqual(public_report(s, self.m, self.t + 2)["total"], 305)

    def test_month_boundary_and_conservation(self):
        s = advance(None, self.m, {self.k: 100}, "boot", self.t)
        s = advance(s, self.m, {self.k: 200}, "boot", self.t + 20)
        self.assertEqual(s["months"]["2026-01"]["counters"][self.k], 150)
        self.assertEqual(s["months"]["2026-02"]["counters"][self.k], 50)
        self.assertTrue(public_report(s, self.m, self.t + 20)["boundary_estimated"])

    def test_multimonth_gap_and_rounding_conserve_bytes(self):
        s = advance(None, self.m, {self.k: 1}, "boot", self.t)
        s = advance(s, self.m, {self.k: 102}, "boot", ts("2026-04-01T00:00:00"))
        self.assertEqual(sum(b["counters"].get(self.k, 0) for b in s["months"].values()), 102)

    def test_stale_no_secret_and_quota_no_enforcement(self):
        s = advance(None, self.m, {self.k: 201_000_000_000}, "boot", self.t)
        r = public_report(s, self.m, self.t + 200)
        self.assertTrue(r["stale"])
        r = public_report(s, self.m, self.t)
        self.assertTrue(r["over_reference"])
        self.assertEqual(r["quota_action"], "display-only")
        self.assertNotIn("TEST_ONLY", json.dumps(r))
        self.assertNotIn("192.0.2", json.dumps(r))

    def test_hidden_and_removed_nodes_remain_in_history(self):
        s = advance(None, self.m, {self.k: 100}, "boot", self.t)
        self.m["nodes"][0]["enabled"] = False
        s = advance(s, self.m, {self.k: 110}, "boot", self.t + 1)
        self.assertEqual(public_report(s, self.m, self.t + 1)["protocols"]["vless"]["upload"], 110)

    def test_backwards_clock_does_not_discard_history(self):
        s = advance(None, self.m, {self.k: 100}, "boot", self.t)
        with self.assertRaises(ValueError):
            advance(s, self.m, {self.k: 110}, "boot", self.t - 1)

    def test_same_time_idempotent(self):
        s = advance(None, self.m, {self.k: 100}, "boot", self.t)
        self.assertEqual(advance(s, self.m, {self.k: 100}, "boot", self.t), s)


class CutoffTests(unittest.TestCase):
    def setUp(self):
        self.m = fixture()
        self.m["cutoff_bytes"] = 198_000_000_000
        self.k = counter_key(self.m["nodes"][0], "upload")
        self.t = ts("2026-03-15T12:00:00")

    def test_exhausted_only_at_or_above_cutoff(self):
        s = advance(None, self.m, {self.k: 197_999_999_999}, "boot", self.t)
        r = public_report(s, self.m, self.t)
        self.assertFalse(r["exhausted"])
        self.assertEqual(r["quota_action"], "cutoff")
        s = advance(s, self.m, {self.k: 198_000_000_000}, "boot", self.t + 10)
        self.assertTrue(public_report(s, self.m, self.t + 10)["exhausted"])

    def test_cutoff_lifts_in_next_utc_month(self):
        s = advance(None, self.m, {self.k: 199_000_000_000}, "boot", self.t)
        self.assertTrue(public_report(s, self.m, self.t)["exhausted"])
        self.assertFalse(public_report(s, self.m, ts("2026-04-01T00:00:01"))["exhausted"])

    def test_without_cutoff_stays_display_only(self):
        del self.m["cutoff_bytes"]
        s = advance(None, self.m, {self.k: 250_000_000_000}, "boot", self.t)
        r = public_report(s, self.m, self.t)
        self.assertFalse(r["exhausted"])
        self.assertEqual(r["quota_action"], "display-only")

    def run_ensure(self, existing, cutoff):
        with mock.patch("spark.traffic.nft_json", return_value=existing), \
                mock.patch("spark.traffic.subprocess.run") as run:
            ensure_counters(self.m, cutoff)
        return run.call_args.kwargs["input"] if run.called else ""

    def test_drop_rules_only_when_cut_off(self):
        script = self.run_ensure(None, False)
        self.assertIn("chain inet proxy_spark cutoff_in", script)
        self.assertNotIn("drop", script)
        script = self.run_ensure(None, True)
        for n in self.m["nodes"]:
            if n["enabled"]:
                proto = "udp" if n["protocol"] in ("tuic", "hysteria2") else "tcp"
                self.assertIn(f'add rule inet proxy_spark cutoff_in {proto} dport {n["port"]} drop', script)
                self.assertIn(f'add rule inet proxy_spark cutoff_out {proto} sport {n["port"]} drop', script)

    def test_drop_rules_removed_when_cutoff_lifts(self):
        table = {"nftables": [{"table": {"name": "proxy_spark", "handle": 1, "comment": "gcp-proxy-spark-owned-v1"}},
                              {"chain": {"name": "cutoff_in"}}, {"chain": {"name": "cutoff_out"}},
                              {"rule": {"chain": "cutoff_in", "handle": 7, "comment": "x_0123456789abcdef_in"}}]}
        script = self.run_ensure(table, False)
        self.assertIn("delete rule inet proxy_spark cutoff_in handle 7", script)
        self.assertNotIn("add chain", script)

    def test_collector_enforces_cutoff_in_crossing_sample(self):
        previous = advance(None, self.m, {self.k: 197_999_999_999}, "boot", self.t)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "traffic.json"
            atomic_json(path, previous)
            with mock.patch("spark.traffic.load", return_value=self.m), \
                    mock.patch("spark.traffic.time.time", return_value=self.t + 10), \
                    mock.patch("spark.traffic.snapshot", return_value=({self.k: 198_000_000_000}, "boot")), \
                    mock.patch("spark.traffic.ensure_counters") as ensure, \
                    mock.patch("spark.traffic.subprocess.run", return_value=mock.Mock(returncode=0)):
                collect("unused-manifest", path, once=True)
            self.assertEqual([call.args[1] for call in ensure.call_args_list], [False, True])
            state = json.loads(path.read_text())
            self.assertTrue(public_report(state, self.m, self.t + 10)["exhausted"])
