"""Build a pinned HACI development feed from the private, archived C26 SIP data.

No credentials, network, trading API or live placement is used.
Run with PYTHONPATH=quant.
"""
from __future__ import annotations
import argparse
from collections import defaultdict, Counter
from datetime import datetime, UTC
import hashlib
import importlib.util
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from harpoon_quant import haci_meta as h
from harpoon_quant.core import digest
from harpoon_quant.recursive import runtime_tick

INPUTS = {"c26_adapter.py": "162ddb4b2dc587f2ff819482c4d8a37b3ef8a77b31375926b3550a80bf7a9817",
          "data/SHA256SUMS": "11a943f00e8c9ff38571cb53d849dda4c291ccc564728d9ecb9faf8a32d13a63"}
FAMILIES = ("QQQ", "SPY", "TLT")
NY = ZoneInfo("America/New_York")
BIND = {"account_id": "HACI_C31_SIP_DEVELOPMENT_REPLAY"}


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def load_c26(root):
    for filename, expected in INPUTS.items():
        if sha(root / filename) != expected:
            raise ValueError(f"C26_INPUT_HASH:{filename}")
    spec = importlib.util.spec_from_file_location("pinned_c26", root / "c26_adapter.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    v = mod.read(root / "data")
    if v[0][-1] != "2026-10-30" or v[1].shape != (1212, 9):
        raise ValueError("C26_DATA_SCOPE")
    return mod, v


def dt(s):
    return datetime.fromisoformat(s).replace(tzinfo=NY).astimezone(UTC).isoformat()


def build_features(data, e):
    dates, o, p, s, div, _ = data
    u = np.ones_like(p)
    u[1:] = np.cumprod((p[1:] + div[1:])*s[1:] / p[:-1], axis=0)
    u *= p[0]
    l = np.log(u)
    sig = pd.DataFrame(l).diff().rolling(20).std(ddof=0).clip(lower=.002).to_numpy()
    result = {}
    for t, rr in e.items():
        for a in rr:
            g = a["family"]
            idx = g*3
            z = 1 if a["direction"] == "bull" else -1
            ret5 = l[t,idx] - l[t-5,idx]
            x = [z, 100*a["h"]*z/u[t,idx], 300*a["v"]*z/u[t,idx],
                 100*sig[t,idx], z*ret5/(sig[t,idx]*np.sqrt(5.)),
                 a["strength"], float(g==1), float(g==2)]
            result[t,a["sym"]] = np.clip(x, -10, 10)
    return result


def receipts(dates, cal, e, features, r, data):
    """Use one fixed-priority campaign per nonoverlapping five-session window."""
    dates, o, p, s, div, _ = data
    next_free = 0
    for t, rr in sorted(e.items()):
        if t+1 < next_free:
            continue
        a = min(rr, key=lambda x: x["family"])
        j = a["sym"]
        t1,t2 = t+1,t+6
        sig, end, ready = dt(cal[t]["close"]), dt(cal[t2]["open"]), dt(cal[t2]["close"])
        assert sig < end < ready
        ce = {"symbol": r.TICK[j], "signal": dates[t], "entry": dates[t1], "exit": dates[t2],
              "entry_open": o[t1,j], "exit_open": o[t2,j], "split":s[t1+1:t2+1,j].tolist(),
              "cash_dividend":div[t1+1:t2+1,j].tolist()}
        x = features[t,j].tolist()
        yield a, {"campaign_id": f"C26:{dates[t]}:{r.TICK[j]}:5S", "signal_at": sig,
                  "outcome_end_at": end, "mature_at": ready, "signal_step": t,
                  "release_step": t2, "features": x, "source_row_hash": digest(ce)}
        next_free = t2


def fit_prior(x, y):
    a = np.array(x)
    pen = np.eye(a.shape[1]);pen[0,0] = 0
    return np.linalg.solve(a.T@a + pen, a.T@np.array(y))


def calculate(root, out):
    out.mkdir(parents=True, exist_ok=True)
    r, data = load_c26(root)
    dates, o, p, s, div, _ = data
    cal = json.loads((root/"data/calendar.json").read_text())
    cutoff = dates.index("2025-01-02")
    e = r.signal(dates,p,s,div,"total","slope")
    z = build_features(data,e)
    book = list(receipts(dates,cal,e,z,r,data))
    metrics, histories, decisions, journals = [], {}, [], []
    for c in (.002,.004):
        cost=int(round(2*c*10000))
        train_x, train_y = [], []
        feed = []
        for a, row in book:
            y = r.label(a,o,s,div,c)
            if row["release_step"] < cutoff:
                train_x.append([1.,*row["features"]]);train_y.append(y)
            elif row["signal_step"] >= cutoff:
                feed.append(dict(row,return_=y))
                feed[-1]["return"] = feed[-1].pop("return_")
        b = fit_prior(train_x,train_y)
        fpath = out/f"feed_{cost}.jsonl"
        fpath.write_text("".join(json.dumps(x,sort_keys=True)+"\n" for x in feed))
        mpath = out/f"manifest_{cost}.json"
        manifest=dict(protocol="HACI_SIP_C26_V1", full_cost_bp=cost,
                      sources={k:sha(root/"data"/k) for k in ("bars_sip.csv","calendar.json","corporate_actions.json")},
                      events={v["campaign_id"]:digest(v) for v in feed},
                      calendar={str(j):dt(a["close"]) for j,a in enumerate(cal)},
                      initial_beta=b.tolist(),prior_ready_at=dt(cal[cutoff]["open"]),
                      prior_training_labels=len(train_y),
                      bundle_sha256=sha(fpath), prices="observed SIP daily opens, modeled fills")
        mpath.write_text(json.dumps(manifest,sort_keys=True,indent=2)+"\n")
        releases=defaultdict(list)
        for raw in feed:
            label=h.validated_event(raw,raw["mature_at"],True);releases[label["release"]].append(label)
        for variant in ("stable","continuous","selective"):
            state=h.initial(b); forecasts={}; changes=0; groups=Counter(); last_beta=b.tolist()
            for t in range(cutoff,len(dates)):
                if t in releases:
                    state=h.apply_group(state,releases[t],variant)
                    groups[state["mode"]]+=1
                    changes+=int(last_beta!=state["beta"]);last_beta=state["beta"].copy()
                for a in e.get(t,[]):
                    k=(t,a["sym"])
                    forecasts[k]=(float(np.dot(state["beta"],[1.,*z[k]])),state["n"],variant)
            met,day,ls,scan=r.run(data,e,forecasts,"C26",c,start="2025-01-01")
            for d in scan:
                decisions.append(dict(cost=cost,policy=variant,**d))
            metrics.append(dict(cost=cost,policy=variant,training_labels=len(train_y),matured_labels=len(feed),
                                coefficient_publications=changes,modes=dict(groups),**met))
            histories[cost,variant]=(day,ls)
            if variant=="selective":
                # Run the real entry point, including original tick and automatic producer.
                # Use a fresh file each execution; published repository contains no SQLite or SIP tape.
                jp=out/f"journal_{cost}.sqlite"
                if jp.exists():
                    # No deletion of existing evidence. Replay in a fresh sibling directory.
                    raise FileExistsError(jp)
                cfg={"enabled":True,"feedBundle":str(fpath),"manifestPath":str(mpath),
                     "manifestSha256":sha(mpath),"statePath":str(jp)}
                def rt(now):
                    return runtime_tick({"config":{"quant":{"optimizer":{},"haciMeta":cfg}},
                                         "optimizer_binding":BIND,"optimizer_asof":now})
                early=rt(dt(cal[cutoff]["close"]))
                assert early["haci_meta"]["applied"]==0 and early["haci_meta"]["state"]["beta"]==b.tolist()
                split=rt(dt(cal[(cutoff+len(cal)-1)//2]["close"]))
                last=rt(dt(cal[-1]["close"]))
                retry=rt(dt(cal[-1]["close"]))
                assert last["haci_meta"]["state"]["n"]==len(feed)
                assert retry["haci_meta"]["applied"]==0 and retry["haci_meta"]["state"]==last["haci_meta"]["state"]
                assert np.allclose(last["haci_meta"]["state"]["beta"],state["beta"],rtol=0,atol=1e-14)
                assert all(not m["haci_meta"]["execution_allowed"] for m in (early,split,last,retry))
                journals.append(dict(cost=cost,manifest_sha256=sha(mpath),
                                     original_tick=last["status"],before_maturity=early["haci_meta"]["applied"],
                                     read1=split["haci_meta"]["applied"],read2=last["haci_meta"]["applied"],
                                     retry=retry["haci_meta"]["applied"],native_parity=True))
        cf=r.forecasts(e,o,s,div,c)
        for label,kind in (("priority","PRIORIDAD"),("rotating","ROTATIVA"),("C26","C26")):
            met,day,ls,sc=r.run(data,e,cf,kind,c,start="2025-01-01")
            histories[cost,label]=(day,ls)
            metrics.append(dict(cost=cost,policy=label,**met))
    delta=[]; equity=[]; campaigns=[]
    for (cost,kind),(vs,l) in histories.items():
        equity.extend(dict(cost=cost,policy=kind,**x) for x in vs)
        campaigns.extend(dict(cost=cost,policy=kind,**x) for x in l)
        if kind not in ("stable","continuous","C26","priority","rotating"):
            continue
        d0,l0=histories[cost,"selective"]
        assert [(x["entry"],x["exit"]) for x in l]==[(x["entry"],x["exit"]) for x in l0]
        v=np.array([a["logret"]-b["logret"] for a,b in zip(d0,vs)])
        delta.append(dict(cost=cost,control=kind,dollars=d0[-1]["equity"]-vs[-1]["equity"],
                          ci_bp_day=r.block(v),mean_bp_day=1e4*v.mean(),
                          differences=sum(a["sym"]!=b["sym"] for a,b in zip(l,l0))))
    result=dict(days=len(dates)-cutoff,metrics=metrics,comparisons=delta,runtime=journals)
    (out/"summary.json").write_text(json.dumps(result,indent=2))
    for name,rr in [("equity",equity),("decisions",decisions),("trades",campaigns)]:
        with (out/f"{name}.jsonl").open("w") as f:
            for x in rr:
                f.write(json.dumps(x,default=lambda v:v.item())+"\n")
    print(pd.DataFrame(metrics)[["cost","policy","ending","dd","campaigns","coefficient_publications"]].to_string(index=False))
    print(json.dumps(journals,indent=2))

if __name__=="__main__":
    a=argparse.ArgumentParser()
    a.add_argument("--c26",type=Path,required=True,help="Extracted private C26 Extension SIP 2025–26 package")
    a.add_argument("--out",type=Path,required=True,help="Fresh private directory for replay evidence")
    v=a.parse_args()
    calculate(v.c26.resolve(),v.out.resolve())
