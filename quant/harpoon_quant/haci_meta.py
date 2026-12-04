"""HACI C31 shadow learner; no execution or policy promotion."""
from __future__ import annotations
import numpy as np
from .core import digest, timestamp
from .recursive import Journal

def tick(panel, config, binding, now):
    base = {"execution_allowed": False, "trade_authorization": False}
    if not config.get("enabled", False):
        return {**base, "status": "DISABLED"}
    if not panel:
        return {**base, "status": "WAIT_DATA"}
    if panel.get("origin") not in ("OBSERVED", "SYNTHETIC_ENGINEERING_ONLY") or panel.get("binding") != binding:
        raise ValueError("HACI_BINDING")
    if panel.get("partition") != "DEVELOPMENT":
        raise ValueError("HACI_DEVELOPMENT_ONLY")
    events = panel["events"]
    if not isinstance(events, list) or len(events) > 256:
        raise ValueError("HACI_BATCH_BOUND")
    key = "haci:c31:" + digest({"binding": binding, "origin": panel["origin"]})
    protocol = digest({"version": 1, "dimension": 9, "R": .0016, "threshold": 3.84, "q": .0004})
    j = Journal(config["statePath"])
    try:
        with j.transaction():
            s = j.get(key) or {"protocol": protocol, "beta": [0.] * 9,
                "P": (np.eye(9)*.0016).tolist(), "n": 0, "run": 0,
                "last": None, "last_hash": None, "mode": "STABLE"}
            if s["protocol"] != protocol:
                raise ValueError("HACI_PROTOCOL_MUTATED")
            applied = 0
            for event in events:
                at = timestamp(event["mature_at"])
                signal = timestamp(event["signal_at"])
                if not signal < at <= timestamp(now):
                    raise ValueError("HACI_CAUSALITY")
                # Reserved terminal window is excluded from research.
                if signal.date().isoformat() >= "2026-11-01" or at.date().isoformat() >= "2026-11-01":
                    raise ValueError("HACI_HOLDOUT_SEALED")
                h = digest(event)
                if s["last"] is not None and at <= timestamp(s["last"]):
                    if at == timestamp(s["last"]) and h == s["last_hash"]:
                        continue
                    raise ValueError("HACI_REPLAY_OR_ORDER")
                x = np.asarray(event["features"], dtype=float)
                y = float(event["return"])
                if x.shape != (8,) or not np.isfinite(x).all() or np.max(np.abs(x)) > 10 or not np.isfinite(y) or y <= -1 or y > 2:
                    raise ValueError("HACI_INPUT_DOMAIN")
                x = np.r_[1., x]
                beta, P = np.asarray(s["beta"]), np.asarray(s["P"])
                err = y - float(x @ beta)
                R = .0016
                nis = err**2 / (R + float(x @ P @ x))
                run = s["run"] + 1 if nis > 3.84 else 0
                mode = "ADAPT" if run >= 2 else "WATCH" if run else "STABLE"
                P = P + np.eye(9) * (.0004 if mode == "ADAPT" else 0.)
                K = P @ x / (R + float(x @ P @ x))
                beta = beta + K * err
                A = np.eye(9) - np.outer(K, x)
                P = A @ P @ A.T + R * np.outer(K, K)
                P = (P + P.T)/2
                if not np.isfinite(beta).all() or not np.isfinite(P).all() or np.linalg.eigvalsh(P).min() < -1e-12:
                    raise ValueError("HACI_NUMERICAL_INTEGRITY")
                s.update(beta=beta.tolist(), P=P.tolist(), n=s["n"]+1,
                         run=run, mode=mode, last=at.isoformat(), last_hash=h, nis=nis)
                j.put(key, s, now)
                applied += 1
            return {**base, "status": "SHADOW", "applied": applied, "state": s}
    finally:
        j.close()
