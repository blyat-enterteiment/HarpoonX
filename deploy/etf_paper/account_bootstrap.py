"""Startup proof for the existing Alpaca PAPER runtime; never sends orders."""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

PAPER = "https://paper-api.alpaca.markets"
PATHS = frozenset(("/v2/account", "/v2/positions", "/v2/orders"))
FIELDS = ("id","currency","status","cash","equity","portfolio_value","buying_power",
          "long_market_value","short_market_value","account_blocked","trading_blocked",
          "trade_suspended_by_user")

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def paper_reader(key, secret):
    opener = build_opener(NoRedirect())
    def get(path, params=None):
        if path not in PATHS:
            raise ValueError("Unsupported bootstrap path")
        suffix = "?" + urlencode(params) if params else ""
        req = Request(PAPER + path + suffix, method="GET", headers={
            "Accept":"application/json", "APCA-API-KEY-ID":key, "APCA-API-SECRET-KEY":secret})
        with opener.open(req, timeout=12) as res:
            return json.load(res)
    return get

def amount(x):
    result = Decimal(x)
    if not result.is_finite():
        raise ValueError("Non-finite amount")
    return result

def normalized(x):
    return format(x.normalize() if x else Decimal(0), "f")

def digest(domain, fields):
    payload = json.dumps([domain, *fields], separators=(",",":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()

def orders_count(get):
    args = {"status":"open","limit":500,"direction":"desc","nested":"false"}
    seen = set()
    for _ in range(20):
        page = get("/v2/orders", args)
        if not isinstance(page, list) or len(page)>500:
            raise ValueError("Malformed orders page")
        for row in page:
            oid = UUID(row["id"])
            if oid in seen:
                raise ValueError("Repeated order cursor")
            seen.add(oid)
        if len(page)<500:
            return len(seen)
        args["before_order_id"] = page[-1]["id"]
    raise ValueError("Open-order pagination exhausted")

def inspect_account(get, expected=None):
    a = get("/v2/account")
    p = get("/v2/positions")
    if not isinstance(p, list) or len({x["symbol"] for x in p}) != len(p):
        raise ValueError("Malformed positions")
    n = orders_count(get)
    b = get("/v2/account")
    if any(a[k] != b[k] for k in FIELDS):
        raise ValueError("Unstable account snapshot")
    uid = str(UUID(b["id"]))
    cash, equity, portfolio, buying_power = (amount(b[k]) for k in
        ("cash","equity","portfolio_value","buying_power"))
    inventory = sum((amount(x["market_value"]) for x in p), Decimal(0))
    mismatch = equity-cash-inventory
    accounting = abs(mismatch)<=Decimal("0.01") and abs(portfolio-equity)<=Decimal("0.01")
    active = b["status"]=="ACTIVE" and all(b[k] is False for k in
              ("account_blocked","trading_blocked","trade_suspended_by_user"))
    usd = b["currency"]=="USD"
    flat_funded = usd and not p and not n and cash>=20000
    return {
        "status":"reconciled" if accounting and flat_funded and active else "checks_not_clear",
        "account_fingerprint":digest("harpoonx-paper-id-v1",[uid]),
        "snapshot_fingerprint":digest("harpoonx-paper-snapshot-v1",
            [uid,*(normalized(x) for x in (cash,equity,buying_power,inventory)),len(p),n]),
        "binding": "not_configured" if not expected else (
            "match" if str(UUID(expected))==uid else "mismatch"),
        "positions":len(p), "open_orders":n, "accounting_match":accounting,
        "flat_funded":flat_funded, "active_unblocked":active,
    }

def startup_receipt(env=None, emit=print):
    env = os.environ if env is None else env
    reference = env.get("RENDER_GIT_COMMIT","")
    common = {"utc":datetime.now(timezone.utc).isoformat(),
              "commit":reference if re.fullmatch(r"[a-f0-9]{40}",reference) else None,
              "mode":"read_only","submissions_enabled":False}
    try:
        key, secret = env.get("APCA_API_KEY_ID"), env.get("APCA_API_SECRET_KEY")
        result = inspect_account(paper_reader(key,secret),env.get("KEY6030_PAPER_ACCOUNT_ID")) if (
            key and secret) else {"status":"credentials_missing"}
    except HTTPError as exc:
        result = {"status":"http_error","http":exc.code}
    except Exception:
        # Untrusted response bodies, connection errors, account data and UUIDs are never logged.
        result = {"status":"preflight_failed"}
    emit("KEY6030_ACCOUNT_BOOTSTRAP "+json.dumps({**common, **result},sort_keys=True))
    return result["status"]
