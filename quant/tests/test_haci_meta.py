import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from harpoon_quant.haci_meta import tick


NOW = "2025-01-10T00:00:00+00:00"
BINDING = {"account_id": "test"}


def panel(events):
    return {"origin": "SYNTHETIC_ENGINEERING_ONLY", "partition": "DEVELOPMENT",
            "binding": BINDING, "events": events}


def event():
    return {"signal_at": "2025-01-01T00:00:00+00:00",
            "mature_at": "2025-01-06T00:00:00+00:00",
            "features": [0.] * 8, "return": .02}


class TestHaciMeta(unittest.TestCase):
    def setUp(self):
        path = self.enterContext(TemporaryDirectory())
        self.cfg = {"enabled": True, "statePath": str(Path(path) / "meta.sqlite")}

    def test_disabled(self):
        self.assertEqual(tick(None, {}, {}, NOW)["status"], "DISABLED")

    def test_persistence_and_duplicate(self):
        first = tick(panel([event()]), self.cfg, BINDING, NOW)
        second = tick(panel([event()]), self.cfg, BINDING, NOW)
        self.assertEqual(first["applied"], 1)
        self.assertEqual(second["applied"], 0)
        self.assertEqual(first["state"], second["state"])
        self.assertFalse(first["execution_allowed"])
        self.assertFalse(first["trade_authorization"])

    def test_future_rejected(self):
        with self.assertRaisesRegex(ValueError, "HACI_CAUSALITY"):
            tick(panel([event()]), self.cfg, BINDING, "2025-01-02T00:00:00+00:00")

    def test_holdout_rejected(self):
        e = {**event(), "signal_at": "2026-11-01T00:00:00+00:00",
             "mature_at": "2026-11-06T00:00:00+00:00"}
        with self.assertRaisesRegex(ValueError, "HACI_HOLDOUT_SEALED"):
            tick(panel([e]), self.cfg, BINDING, "2026-12-01T00:00:00+00:00")

    def test_same_clock_valid_incremental_or_batch(self):
        a = {**event(), "campaign_id": "one"}
        b = {**event(), "campaign_id": "two", "return": -.03}
        t1 = tick(panel([a]), self.cfg, BINDING, NOW)
        self.assertEqual(t1["state"]["n"], 1)
        t2 = tick(panel([b]), self.cfg, BINDING, NOW)
        self.assertEqual(t2["state"]["n"], 2)
        other = {**self.cfg, "statePath": str(Path(self.cfg["statePath"]).with_name("other.sqlite"))}
        t3 = tick(panel([b, a]), other, BINDING, NOW)
        self.assertEqual(t2["state"], t3["state"])

    def test_full_retry_after_reopen_and_changed_payload(self):
        a = {**event(), "campaign_id": "one"}
        b = {**event(), "campaign_id": "two", "mature_at": "2025-01-07T00:00:00+00:00"}
        first = tick(panel([b, a]), self.cfg, BINDING, NOW)
        retry = tick(panel([a, b]), self.cfg, BINDING, NOW)
        self.assertEqual(retry["applied"], 0)
        self.assertEqual(first["state"], retry["state"])
        with self.assertRaisesRegex(ValueError, "HACI_CAMPAIGN_CONFLICT"):
            tick(panel([{**a, "return": .21}]), self.cfg, BINDING, NOW)
        self.assertEqual(tick(panel([a, b]), self.cfg, BINDING, NOW)["state"], retry["state"])

    def test_oscillation_does_not_publish_changes(self):
        a = {**event(), "campaign_id": "one", "return": .2}
        b = {**event(), "campaign_id": "two", "mature_at": "2025-01-07T00:00:00+00:00", "return": -.2}
        first = tick(panel([a]), self.cfg, BINDING, NOW)
        self.assertEqual(first["state"]["mode"], "WATCH")
        self.assertEqual(first["state"]["beta"], [0.] * 9)
        result = tick(panel([b]), self.cfg, BINDING, NOW)
        self.assertNotEqual(result["state"]["mode"], "ADAPT")
        self.assertEqual(result["state"]["beta"], [0.] * 9)

    def test_two_distinct_consistent_surprises_can_publish(self):
        a = {**event(), "campaign_id": "one", "return": .2}
        b = {**a, "campaign_id": "two", "mature_at": "2025-01-07T00:00:00+00:00"}
        result = tick(panel([a, b]), self.cfg, BINDING, NOW)
        self.assertEqual(result["state"]["mode"], "ADAPT")
        self.assertGreater(result["state"]["beta"][0], .05)

    def test_runtime_haci_failure_preserves_core_result(self):
        from unittest.mock import patch
        from harpoon_quant import recursive
        raw = {"config": {"quant": {"haciMeta": self.cfg}}, "optimizer_asof": NOW,
               "optimizer_binding": BINDING, "haci_development_panel": panel([{
                   **event(), "mature_at": "2025-01-11T00:00:00+00:00"}])}
        with patch.object(recursive, "tick", return_value={"status": "ORIGINAL", "selected": ["original"]}) as base:
            result = recursive.runtime_tick(raw)
        base.assert_called_once()
        self.assertEqual(result["selected"], ["original"])
        self.assertEqual(result["haci_meta"]["reason"], "HACI_CAUSALITY")
        self.assertFalse(result["haci_meta"]["execution_allowed"])

    def test_delayed_observation_updates_origin_covariance(self):
        from unittest.mock import patch
        import numpy as np
        from harpoon_quant import haci_meta as h
        obs = {"id": "orig", "signal": 0, "release": 5, "available": NOW,
               "x": [0.] * 8, "y": .20}
        with patch.multiple(h, P0=.04, Q=.01, R=.01):
            post = h.apply_group(h.initial(), [obs], "continuous")
        self.assertAlmostEqual(post["beta"][0], .16)
        self.assertAlmostEqual(np.asarray(post["cov"])[-9, -9], .058)

    def test_trusted_observed_bundle_works_and_tampering_is_blocked(self):
        import hashlib
        import json
        from harpoon_quant.core import digest
        a = {**event(), "campaign_id": "observed", "signal_step": 10,
             "release_step": 15, "outcome_end_at": "2025-01-06T00:00:00+00:00",
             "source_row_hash": "1"*64}
        b = json.dumps(a).encode() + b"\n"
        feed = Path(self.cfg["statePath"]).with_name("feed.jsonl")
        feed.write_bytes(b)
        m = {"protocol": "HACI_SIP_C26_V1", "events": {"observed": digest(a)},
             "calendar":{"10":a["signal_at"],"15":a["mature_at"]},
             "sources":dict.fromkeys(("bars_sip.csv","calendar.json","corporate_actions.json"),"2"*64),
             "initial_beta":[0.]*9,"prior_ready_at":a["signal_at"],
             "bundle_sha256":hashlib.sha256(b).hexdigest()}
        mp = feed.with_suffix(".json")
        mp.write_text(json.dumps(m))
        cfg = {**self.cfg,"feedBundle":str(feed),"manifestPath":str(mp),
               "manifestSha256":hashlib.sha256(mp.read_bytes()).hexdigest()}
        first = tick(None,cfg,BINDING,a["signal_at"])
        self.assertEqual(first["applied"],0)
        self.assertEqual(tick(None,cfg,BINDING,NOW)["applied"],1)
        self.assertEqual(tick(None,cfg,BINDING,NOW)["applied"],0)
        feed.write_bytes(b + b"\n")
        with self.assertRaisesRegex(ValueError,"HACI_BUNDLE_BYTES"):
            tick(None,cfg,BINDING,NOW)


def test_full_batch_replay_and_cohort(tmp_path):
    cfg = {"enabled": True, "statePath": str(tmp_path / "meta.sqlite")}
    a = {**event(), "instrument": "TMF"}
    b = {**event(), "instrument": "TMV"}
    first = tick(panel([a, b]), cfg, BINDING, NOW)
    second = tick(panel([b, a]), cfg, BINDING, NOW)
    assert first["applied"] == 2 and second["applied"] == 0
    assert first["state"] == second["state"]
    with pytest.raises(ValueError, match="HACI_LATE_COHORT"):
        tick(panel([{**event(), "instrument": "SPXS"}]), cfg, BINDING, NOW)

def test_observed_requires_verified_producer(tmp_path):
    cfg = {"enabled": True, "statePath": str(tmp_path / "meta.sqlite")}
    with pytest.raises(ValueError, match="HACI_OBSERVED_PRODUCER_UNVERIFIED"):
        tick({**panel([event()]), "origin": "OBSERVED"}, cfg, BINDING, NOW)
