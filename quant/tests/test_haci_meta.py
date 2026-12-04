import pytest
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

def test_disabled():
    assert tick(None, {}, {}, NOW)["status"] == "DISABLED"

def test_persistence_and_duplicate(tmp_path):
    cfg = {"enabled": True, "statePath": str(tmp_path / "meta.sqlite")}
    first = tick(panel([event()]), cfg, BINDING, NOW)
    second = tick(panel([event()]), cfg, BINDING, NOW)
    assert first["applied"] == 1 and second["applied"] == 0
    assert first["state"] == second["state"]
    assert not first["execution_allowed"] and not first["trade_authorization"]

def test_future_rejected(tmp_path):
    cfg = {"enabled": True, "statePath": str(tmp_path / "meta.sqlite")}
    with pytest.raises(ValueError, match="HACI_CAUSALITY"):
        tick(panel([event()]), cfg, BINDING, "2025-01-02T00:00:00+00:00")

def test_holdout_rejected(tmp_path):
    cfg = {"enabled": True, "statePath": str(tmp_path / "meta.sqlite")}
    e = {**event(), "signal_at": "2026-11-01T00:00:00+00:00",
         "mature_at": "2026-11-06T00:00:00+00:00"}
    with pytest.raises(ValueError, match="HACI_HOLDOUT_SEALED"):
        tick(panel([e]), cfg, BINDING, "2026-12-01T00:00:00+00:00")
