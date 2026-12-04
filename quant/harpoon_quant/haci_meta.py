"""Development-only HACI C31. The optimizer/trading policy never reads its weights."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import UTC
from pathlib import Path
import re

import numpy as np

from .core import digest, timestamp
from .recursive import Journal

D = 9
R = .0016
Q = .0004
P0 = .0016
MAX_LAG = 12
MAX_BATCH = 256
RESERVED = "2026-11-01"
SAFETY = {"execution_allowed": False, "trade_authorization": False}
PROTOCOL = digest({"version": 2, "D": D, "R": R, "Q": Q, "P0": P0,
                   "lag": MAX_LAG, "gate": "2 concordant distinct release steps; max gap 10",
                   "threshold": 3.84, "source": "pinned-event-manifest-v1"})
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_EVENT = re.compile(r"[A-Za-z0-9_.:-]{1,100}\Z")


def _utc(value):
    return timestamp(value).astimezone(UTC)


def validated_event(raw, now, observed=False):
    if not isinstance(raw, dict):
        raise ValueError("HACI_EVENT_SCHEMA")
    origin = _utc(raw["signal_at"])
    end = _utc(raw.get("outcome_end_at", raw["mature_at"]))
    available = _utc(raw["mature_at"])
    if not origin < end <= available <= _utc(now):
        raise ValueError("HACI_CAUSALITY")
    if available.date().isoformat() >= RESERVED or origin.date().isoformat() >= RESERVED:
        raise ValueError("HACI_HOLDOUT_SEALED")
    if observed and not {"campaign_id", "signal_step", "release_step", "outcome_end_at",
                         "source_row_hash"} <= raw.keys():
        raise ValueError("HACI_OBSERVED_RECEIPT_REQUIRED")
    signal = raw.get("signal_step", origin.date().toordinal())
    release = raw.get("release_step", available.date().toordinal())
    if (type(signal) is not int or type(release) is not int or signal < 0
            or not 1 <= release - signal <= MAX_LAG):
        raise ValueError("HACI_LABEL_LAG")
    x = np.asarray(raw["features"], dtype=float)
    y = float(raw["return"])
    if (x.shape != (D - 1,) or not np.isfinite(x).all() or np.max(np.abs(x)) > 10
            or not np.isfinite(y) or not -1 < y <= 2):
        raise ValueError("HACI_INPUT_DOMAIN")
    content = digest(raw)
    ident = raw.get("campaign_id", "synthetic:" + content)
    if not isinstance(ident, str) or not _EVENT.fullmatch(ident):
        raise ValueError("HACI_CAMPAIGN_ID")
    if observed and not _HEX.fullmatch(str(raw.get("source_row_hash", ""))):
        raise ValueError("HACI_SOURCE_ROW_HASH")
    return dict(id=ident, h=content, signal=signal, release=release,
                available=available.isoformat(), x=x.tolist(), y=y, origin=origin.isoformat())


def read_manifest(panel, config):
    expected = config.get("manifestSha256")
    if not isinstance(expected, str) or not _HEX.fullmatch(expected):
        raise ValueError("HACI_PINNED_MANIFEST_REQUIRED")
    p = Path(config["manifestPath"])
    with p.open("rb") as fp:
        payload = fp.read(2 * 1024 * 1024 + 1)
    if (len(payload) > 2 * 1024 * 1024 or hashlib.sha256(payload).hexdigest() != expected
            or panel.get("manifest_sha256") != expected):
        raise ValueError("HACI_MANIFEST_BYTES")
    obj = json.loads(payload)
    if not isinstance(obj, dict) or obj.get("protocol") != "HACI_SIP_C26_V1":
        raise ValueError("HACI_MANIFEST_SCHEMA")
    rows = obj.get("events")
    sources = obj.get("sources")
    calendar = obj.get("calendar")
    if (not isinstance(rows, dict) or not isinstance(sources, dict)
            or not all(_HEX.fullmatch(str(sources.get(k, "")))
                       for k in ("bars_sip.csv", "calendar.json", "corporate_actions.json"))
            or not isinstance(calendar, dict)):
        raise ValueError("HACI_MANIFEST_SCHEMA")
    prior = np.asarray(obj.get("initial_beta"), dtype=float)
    if prior.shape != (D,) or not np.isfinite(prior).all():
        raise ValueError("HACI_MANIFEST_PRIOR")
    fit_at = _utc(obj["prior_ready_at"])
    for value in calendar.values():
        _utc(value)
    return rows, calendar, obj.get("bundle_sha256"), prior, fit_at


def initial(beta=None):
    b = np.zeros(D) if beta is None else np.asarray(beta, dtype=float)
    return dict(first=None, step=None, mu=[], cov=[], beta=b.tolist(), prior=b.tolist(),
                mode="STABLE", streak=0, direction=0, last_signal=None, n=0)


def apply_group(state, events, variant="selective"):
    """Label at origin; assimilate only upon release, into bounded causal lag state.

    Within one close use a joint Gaussian measurement; R is diagonal by protocol.
    The historical producer avoids overlapping holding intervals for training.
    """
    if not events or variant not in ("selective", "stable", "continuous"):
        raise ValueError("HACI_GROUP_DOMAIN")
    events = sorted(events, key=lambda x: x["id"])
    step = events[0]["release"]
    if any(e["release"] != step or e["available"] != events[0]["available"] for e in events):
        raise ValueError("HACI_GROUP_CLOCK")
    if len(events) > MAX_BATCH:
        raise ValueError("HACI_BATCH_BOUND")
    active = variant == "continuous" or (variant == "selective" and state["mode"] == "ADAPT")
    q = Q if active else 0.
    if state["step"] is None:
        first = min(e["signal"] for e in events)
        prev = first
        mu = np.asarray(state["prior"])
        cov = np.eye(D) * P0
    else:
        prev = state["step"]
        if step <= prev:
            raise ValueError("HACI_STEP_SEQUENCE")
        first = state["first"]
        mu = np.asarray(state["mu"])
        cov = np.asarray(state["cov"])
        # Skip empty older steps analytically after the lag window expires.
        if step - prev > MAX_LAG:
            jump = step - MAX_LAG - prev
            mu = mu[-D:].copy()
            cov = cov[-D:, -D:] + np.eye(D) * q * jump
            prev += jump
            first = prev
    for _ in range(prev, step):
        c = cov[:, -D:]
        cov = np.block([[cov, c], [c.T, c[-D:] + np.eye(D) * q]])
        mu = np.r_[mu, mu[-D:]]
    cut = max(0, step - MAX_LAG - first)
    mu, cov, first = mu[cut * D:], cov[cut * D:, cut * D:], first + cut
    H = np.zeros((len(events), len(mu)))
    y = np.empty(len(events))
    for i, e in enumerate(events):
        b = (e["signal"] - first) * D
        if b < 0 or b + D > len(mu):
            raise ValueError("HACI_ORIGIN_STATE_NOT_AVAILABLE")
        H[i, b:b+D] = [1., *e["x"]]
        y[i] = e["y"]
    cross = cov @ H.T
    innovations = y - H @ mu
    var = H @ cross + np.eye(len(y)) * R
    # The update is one joint step, invariant to within-clock event order.
    gain = np.linalg.solve(var, cross.T).T
    posterior = mu + gain @ innovations
    # Symmetric covariance downdate; do not claim exact PSD from symmetry alone.
    cov -= gain @ cross.T
    cov = (cov + cov.T) / 2
    if (not np.isfinite(posterior).all() or not np.isfinite(cov).all()
            or np.linalg.eigvalsh(cov[-D:, -D:]).min() < -1e-10):
        raise ValueError("HACI_NUMERICAL_INTEGRITY")
    notes = innovations / np.sqrt(np.diag(var))
    flags = np.sign(notes[notes**2 > 3.84])
    direction = int(flags[0]) if len(flags) and np.all(flags == flags[0]) else 0
    close = state["last_signal"]
    agree = direction and direction == state["direction"] and close is not None and step - close <= 10
    streak = int(state["streak"] + 1 if agree else 1 if direction else 0)
    mode = "CONTINUOUS" if variant == "continuous" else "STABLE"
    if variant == "selective":
        mode = "ADAPT" if streak >= 2 else "WATCH" if streak == 1 else "STABLE"
    published = (posterior[-D:].tolist() if mode in ("CONTINUOUS", "ADAPT") else state["beta"])
    return dict(first=first, step=step, mu=posterior.tolist(), cov=cov.tolist(),
                beta=published, prior=state["prior"], mode=mode, streak=streak, direction=direction,
                last_signal=step if direction else None, n=state["n"] + len(events),
                nis=(notes**2).tolist())


def verified_bundle(path, expected):
    if not isinstance(expected, str) or not _HEX.fullmatch(expected):
        raise ValueError("HACI_BUNDLE_PIN_REQUIRED")
    with Path(path).open("rb") as fp:
        body = fp.read(4 * 1024 * 1024 + 1)
    if len(body) > 4 * 1024 * 1024 or hashlib.sha256(body).hexdigest() != expected:
        raise ValueError("HACI_BUNDLE_BYTES")
    events = [json.loads(row) for row in body.splitlines()]
    if len(events) > 4096 or not all(isinstance(e, dict) for e in events):
        raise ValueError("HACI_BUNDLE_BOUND")
    return events


def mature_batch(bundle, cursor, now):
    groups = defaultdict(list)
    for raw in bundle:
        step = raw["release_step"]
        if (cursor is None or step > cursor) and _utc(raw["mature_at"]) <= _utc(now):
            groups[step].append(raw)
    result = []
    for step in sorted(groups):
        group = groups[step]
        if len(group) > MAX_BATCH:
            raise ValueError("HACI_GROUP_BOUND")
        if len(result) + len(group) > MAX_BATCH:
            break  # Never split the release group across automatic reads.
        result.extend(group)
    return result


def tick(panel, config, binding, now):
    if not config.get("enabled", False):
        return {**SAFETY, "status": "DISABLED"}
    bundle_path = config.get("feedBundle")
    if bundle_path and panel is not None:
        raise ValueError("HACI_MULTIPLE_PRODUCERS")
    if bundle_path and _utc(now).date().isoformat() >= RESERVED:
        raise ValueError("HACI_HOLDOUT_SEALED")
    if bundle_path:
        panel = {"origin": "OBSERVED", "partition": "DEVELOPMENT", "binding": binding,
                 "manifest_sha256": config.get("manifestSha256"), "events": []}
    if not panel:
        return {**SAFETY, "status": "WAIT_DATA"}
    origin = panel.get("origin")
    if origin not in ("OBSERVED", "SYNTHETIC_ENGINEERING_ONLY") or panel.get("binding") != binding:
        raise ValueError("HACI_BINDING")
    if panel.get("partition") != "DEVELOPMENT":
        raise ValueError("HACI_DEVELOPMENT_ONLY")
    observed = origin == "OBSERVED"
    manifest, calendar, bundle_hash, prior, fit_at = read_manifest(panel, config) if observed else (None, None, None, None, None)
    if observed and _utc(now) < fit_at:
        raise ValueError("HACI_PRIOR_NOT_AVAILABLE")
    bundle = verified_bundle(bundle_path, bundle_hash) if bundle_path else None
    key = "haci:c31:v2:" + digest({"binding": binding, "origin": origin})
    source = config["manifestSha256"] if observed else None
    journal = Journal(config["statePath"])
    try:
        with journal.transaction():
            record = journal.get(key) or dict(protocol=PROTOCOL, source=source, before=initial(prior),
                                              current=initial(prior), open_group=[])
            if record["protocol"] != PROTOCOL or record["source"] != source:
                raise ValueError("HACI_PROTOCOL_MUTATED")
            if record["open_group"] and _utc(record["open_group"][0]["available"]) > _utc(now):
                raise ValueError("HACI_ASOF_REWIND")
            raw = mature_batch(bundle, record["current"]["step"], now) if bundle is not None else panel["events"]
            if not isinstance(raw, list) or len(raw) > MAX_BATCH:
                raise ValueError("HACI_BATCH_BOUND")
            events = [validated_event(e, now, observed) for e in raw]
            if observed:
                for e in events:
                    if (manifest.get(e["id"]) != e["h"] or calendar.get(str(e["signal"])) != e["origin"]
                            or calendar.get(str(e["release"])) != e["available"] or _utc(e["origin"]) < fit_at):
                        raise ValueError("HACI_EVENT_PROVENANCE")
            by_step = defaultdict(dict)
            local = {}
            for event in events:
                ident = event["id"]
                receipt_key = key + ":event:" + digest(ident)
                known = local.get(ident) or journal.get(receipt_key)
                if known is not None:
                    if known["h"] != event["h"]:
                        raise ValueError("HACI_CAMPAIGN_CONFLICT")
                    continue
                local[ident] = {"h": event["h"], "release": event["release"]}
                by_step[event["release"]][ident] = event
            for step, group in sorted(by_step.items()):
                curr = record["current"]["step"]
                if curr is not None and step < curr:
                    raise ValueError("HACI_NEW_LATE_EVENT")
                if curr == step:
                    joined = record["open_group"] + list(group.values())
                    prior = record["before"]
                else:
                    joined = list(group.values())
                    prior = record["current"]
                    old = record["open_group"]
                    if old and min(x["available"] for x in joined) <= old[0]["available"]:
                        raise ValueError("HACI_CLOCK_ORDER")
                record.update(before=prior, current=apply_group(prior, joined), open_group=joined)
            if local:
                for ident, receipt in local.items():
                    journal.put(key + ":event:" + digest(ident), receipt, now)
                journal.put(key, record, now)
            v = record["current"]
            state = {k: v[k] for k in ("beta", "n", "mode", "step", "streak")}
            if v["cov"]:
                state["P"] = np.asarray(v["cov"])[-D:, -D:].tolist()
            state["protocol"] = PROTOCOL
            return {**SAFETY, "status": "SHADOW", "applied": len(local), "state": state}
    finally:
        journal.close()
