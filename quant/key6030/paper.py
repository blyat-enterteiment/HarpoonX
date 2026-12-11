"""Frozen KEY signal and planner; legacy broker submission explicitly disabled."""
import argparse
import fcntl
import json
import os
import sqlite3
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

import pandas as pd
from urllib import error, parse, request


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

from .engine import BASKET, START, schedule

PAPER = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"
ASSETS = ("TMF", "TMV", *BASKET)
D = Decimal


def api(path, params=None, order=None, missing=False, data=False):
    # Preserve the read-only signal API; the old order argument is never sent.
    if order is not None:
        raise RuntimeError("Legacy submission disabled; funded gateway required")
    allowed = ("/v2/stocks/TMF/bars", "/v2/stocks/quotes/latest") if data else (
        "/v2/clock", "/v2/calendar", "/v2/account", "/v2/positions", "/v2/orders",
        "/v2/orders:by_client_order_id", *(f"/v2/assets/{s}" for s in ASSETS),
    )
    if path not in allowed:
        raise ValueError("Unsupported legacy read path")
    host = DATA if data else PAPER
    headers = {key: os.environ[key.replace("-", "_")] for key in
               ("APCA-API-KEY-ID", "APCA-API-SECRET-KEY")}
    url = host + path + ("?" + parse.urlencode(params) if params else "")
    req = request.Request(url, headers={**headers,"Content-Type":"application/json"}, method="GET")
    try:
        with request.build_opener(NoRedirect()).open(req, timeout=15) as response:
            return json.load(response)
    except error.HTTPError as exc:
        if missing and exc.code == 404:
            return None
        raise RuntimeError(f"Alpaca {exc.code} {path}") from None


def today_signal(day):
    calendar = api("/v2/calendar", {"start": START, "end": str(day)})
    sessions = pd.DatetimeIndex([r["date"] for r in calendar])
    if sessions[-1].date()!=day:
        raise RuntimeError("Not a session")
    args = dict(start=START, end=sessions[-2].strftime("%Y-%m-%dT23:59:59Z"),
                timeframe="1Day", adjustment="split", feed="sip",limit=10000)
    bars=[]
    while True:
        page=api("/v2/stocks/TMF/bars",args,data=True)
        bars.extend(page["bars"])
        if not page.get("next_page_token"):
            break
        args["page_token"]=page["next_page_token"]
    close=pd.Series([b["c"] for b in bars],index=pd.DatetimeIndex([b["t"][:10] for b in bars]))
    return list(schedule(close,sessions))[-1], sessions[-2].date()


def make_plan(positions, capital, core, renew):
    held={s:D(positions.get(s,{}).get("market_value","0")) for s in ASSETS}
    weights={s:D(".075") if s in BASKET else D(".60") if s==core else D(0) for s in ASSETS}
    target={s:capital*weights[s] if renew else held[s] for s in ASSETS}
    # Keep a 40 bp execution allowance and trim any opening drift above the cap.
    gross=sum(target.values())
    if gross:
        for _ in range(8):
            reserve=D(".004")*sum(abs(target[s]-held[s]) for s in ASSETS)
            factor=min(D(1),D(".90")*(capital-reserve)/sum(target.values()))
            target={s:v*factor for s,v in target.items()}
    orders=[]
    for s in ASSETS:
        delta=target[s]-held[s]
        if delta<0 and held[s]>0:
            qty=(D(positions[s]["qty"])*(-delta)/held[s]).quantize(D(".000000001"),rounding=ROUND_DOWN)
            if qty and (target[s]==0 or -delta>=1):
                orders.append(dict(symbol=s,side="sell",qty=str(qty)))
        elif delta>=1:
            orders.append(dict(symbol=s,side="buy",notional=str(delta.quantize(D(".01"),rounding=ROUND_DOWN))))
    return sorted(orders,key=lambda o:o["side"]=="buy")


def cycle(db, submit):
    if submit:
        raise RuntimeError("Legacy submission disabled; funded gateway required")
    clock=api("/v2/clock")
    now=pd.Timestamp(clock["timestamp"]).tz_convert("America/New_York")
    if not clock["is_open"] or now.hour!=9 or not 30<=now.minute<35:
        return "outside opening window"
    day=now.date()
    (_,core,renew),previous=today_signal(day)
    acct=api("/v2/account")
    if acct["id"]!=os.environ["KEY6030_PAPER_ACCOUNT_ID"] or acct["trading_blocked"] or acct["account_blocked"]:
        raise RuntimeError("Dedicated account mismatch or blocked")
    positions={p["symbol"]:p for p in api("/v2/positions")}
    if set(positions)-set(ASSETS) or any(D(p['qty'])<0 for p in positions.values()):
        raise RuntimeError("Unexpected inventory")
    pending=api("/v2/orders",{"status":"open","limit":500})
    prefix=f"k6030-{day}-"
    if any(not o['client_order_id'].startswith(prefix) for o in pending):
        raise RuntimeError("Outstanding unrelated order")
    db.execute("create table if not exists state(k text primary key,v text not null)")
    state=dict(db.execute("select k,v from state"))
    if not state and (positions or pending or D(acct["cash"])<20000):
        raise RuntimeError("First run requires funded flat dedicated account")
    if state and state["account"]!=acct["id"]:
        raise RuntimeError("Journal account mismatch")
    offset=D(state.get("offset",str(D(acct["cash"])-20000)))
    capital=D(acct["equity"])-offset
    if capital<=0: raise RuntimeError("No strategy equity")
    key=str(day)
    plan=json.loads(state[key]) if key in state else make_plan(positions,capital,core,renew or state.get('completed')!=str(previous))
    return plan


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--submit-paper",action="store_true")
    parser.add_argument("--journal",type=Path,required=True)
    args=parser.parse_args()
    if args.submit_paper:
        parser.error("Legacy submission disabled; funded gateway required")
    with open(str(args.journal)+".lock","a") as lock, sqlite3.connect(args.journal) as conn:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        print(cycle(conn,False),flush=True)
