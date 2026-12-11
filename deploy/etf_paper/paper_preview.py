"""Bounded KEY basket preview and durable audit, deliberately without a trading path."""
import hashlib,json,os,sqlite3
from contextlib import closing as closing
from datetime import date,datetime,timezone
from decimal import Decimal as D,ROUND_DOWN
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo
from account_bootstrap import inspect_account,paper_reader

CAP=D('.90')
FEE=D('.004')
MARK_BUFFER=D('.005')
CAPITAL=D(20000)
ROOT=Path('/var/data')
MARKET=ZoneInfo('America/New_York')

class Block(ValueError): pass

class StageFailure(RuntimeError):
    def __init__(self, stage, cause):
        self.stage = stage
        self.kind = type(cause).__name__
        import re
        match = re.fullmatch(r'Alpaca (\d{3}) /[^\s?]+', str(cause))
        self.http_status = int(match.group(1)) if match else None
        super().__init__(stage)

def checked(stage, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Block:
        raise
    except Exception as exc:
        raise StageFailure(stage, exc) from None


def payload(x): return json.dumps(x,sort_keys=True,separators=(',',':'))
def digest(s): return hashlib.sha256(s.encode()).hexdigest()

def decimal(value):
    try: x=D(str(value))
    except Exception: raise Block('invalid_number') from None
    if not x.is_finite(): raise Block('invalid_number')
    return x

def window(clock):
    stamp=datetime.fromisoformat(clock['timestamp'])
    if stamp.tzinfo is None:
        raise Block('naive_clock')
    t=stamp.astimezone(MARKET)
    if clock['is_open'] is not True or t.hour!=9 or not 30<=t.minute<35:
        raise Block('outside_regular_opening')
    return t

BASIC_START = date(2026,12,10)
BASIC_END = date(2026,12,31)
BASIC_MAX_SPREAD = D('.01')

def quote_feed(day):
    # Explicit calendar policy; never auto-fallback or purchase a subscription.
    return 'iex' if BASIC_START <= day <= BASIC_END else 'sip'

def validate_basic_quotes(quotes):
    for q in quotes.values():
        bid,ask,bs,asize=map(decimal,(q['bp'],q['ap'],q['bs'],q['as']))
        if not 0<bid<ask or bs<=0 or asize<=0 or bs!=bs.to_integral_value() or asize!=asize.to_integral_value():
            raise Block('basic_quote_not_bilateral')
        if (ask-bid)>BASIC_MAX_SPREAD*(ask+bid)/2:
            raise Block('basic_spread_exceeds_1pct')

def plan(dollars,quotes,capabilities,now):
    if len(dollars)!=5 or set(dollars)!=set(quotes) or set(dollars)!=set(capabilities) or 'HCMT' not in dollars:
        raise Block('incomplete_basket')
    live=[]
    for symbol,notional in dollars.items():
        q,a=quotes[symbol],capabilities[symbol]
        if a.get('symbol') != symbol or a.get('status')!='active' or a.get('tradable') is not True:
            raise Block('unsupported_asset')
        fractionable=a.get('fractionable')
        if type(fractionable) is not bool or (symbol=='HCMT' and fractionable):
            raise Block('unexpected_capability')
        stamp=datetime.fromisoformat(q['t'])
        if stamp.tzinfo is None:
            raise Block('naive_quote')
        ts=stamp.astimezone(MARKET)
        age=D(str((now-ts).total_seconds()))
        ask,bid,shown=map(decimal,(q['ap'],q['bp'],q['as']))
        if ts.date()!=now.date() or (ts.hour,ts.minute)<(9,30) or age<0 or age>D(2) or not 0<bid<ask or shown<=0 or q['c'] not in (['R'],['R','R']):
            raise Block('stale_or_ineligible_quote')
        # Broker price increment from the observed ask; if ambiguous, decline rather than round up.
        tick=D('.01') if ask>=1 else D('.0001')
        if ask!=ask.quantize(tick): raise Block('unrepresentable_price_tick')
        live.append((symbol,decimal(notional),ask,shown,q['t'],age,D('.000000001') if fractionable else D(1)))

    def build(scale):
        return [(s,(scale*b/ask).quantize(step,rounding=ROUND_DOWN),ask,shown,t,age)
                for s,b,ask,shown,t,age,step in live]
    def bounds(rows):
        spend=sum((qty*ask for _,qty,ask,*_ in rows),D(0))
        cash=CAPITAL-spend*(1+FEE)
        asset=spend*(1+MARK_BUFFER)
        return (asset/(asset+cash) if cash>0 else D(1)),cash
    rows=build(D(1))
    if bounds(rows)[0]>CAP:
        lo,hi=D(0),D(1)
        for _ in range(55):
            m=(lo+hi)/2
            if bounds(build(m))[0]<=CAP: lo=m
            else: hi=m
        rows=build(lo)
    exposure,cash=bounds(rows)
    if exposure>CAP or any(qty<=0 for _,qty,*_ in rows): raise Block('cap_or_zero_leg')
    limited=[s for s,qty,ask,shown,*_ in rows if qty>shown]
    return {'legs':[{'symbol':s,'qty':str(qty),'limit':str(ask),'displayed':str(shown),'displayed_units':'shares','display_shortfall_shares':str(max(D(0),qty-shown)),'quote_utc':t,'age_s':str(age)}
                    for s,qty,ask,shown,t,age in rows],
            'capacity_shortfalls':limited,'exposure_bound':str(exposure),'cash_floor':str(cash),
            'capital':str(CAPITAL),'fee':str(FEE),'mark_buffer':str(MARK_BUFFER),
            'observed_fills':False,'submissions_enabled':False}

def open_journal(root=ROOT, mounted=os.path.ismount):
    if not root.is_dir() or root.resolve()!=root or not mounted(root): raise Block('mount_unavailable')
    f=root/'key6030-preview.sqlite'
    if f.is_symlink(): raise Block('unsafe_journal_link')
    expected=os.getenv('KEY6030_PREVIEW_ANCHOR')
    if expected and not f.is_file(): raise Block('anchored_journal_missing')
    db=sqlite3.connect(f,timeout=5)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=FULL')
    if db.execute('PRAGMA quick_check').fetchone()!=('ok',): db.close(); raise Block('journal_integrity')
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, val TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS opening (day TEXT PRIMARY KEY,val TEXT NOT NULL,sha TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS opening_attempts (day TEXT NOT NULL,sha TEXT NOT NULL,val TEXT NOT NULL,accepted INTEGER NOT NULL CHECK(accepted IN (0,1)),PRIMARY KEY(day,sha))')
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS opening_one_accepted ON opening_attempts(day) WHERE accepted=1')
    return db

def anchor(db, account):
    with db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute("SELECT val FROM meta WHERE k='anchor'").fetchone()
        expected=os.getenv('KEY6030_PREVIEW_ANCHOR')
        new=row is None
        if new:
            if expected or db.execute('SELECT COUNT(*) FROM opening').fetchone()[0] or db.execute('SELECT COUNT(*) FROM opening_attempts').fetchone()[0]: raise Block('anchor_missing')
            raw=payload({'account':account,'epoch':uuid4().hex,'role':'preview_only'})
            db.execute("INSERT INTO meta VALUES('anchor',?)",(raw,))
        else: raw=row[0]
        row=json.loads(raw)
        if row.get('account')!=account or row.get('role')!='preview_only' or (expected and expected!=digest(raw)):
            raise Block('anchor_mismatch')
    return digest(raw),new

def save(db,day,preview):
    raw=payload(preview); sha=digest(raw)
    with db:
        db.execute('BEGIN IMMEDIATE')
        prior=db.execute('SELECT val,sha FROM opening WHERE day=?',(day,)).fetchone()
        if prior:
            if digest(prior[0])!=prior[1]: raise Block('opening_record_changed')
            return prior[1],False
        db.execute('INSERT INTO opening VALUES(?,?,?)',(day,raw,sha))
    if db.execute('SELECT sha FROM opening WHERE day=?',(day,)).fetchone()!=(sha,):
        raise Block('opening_readback_failed')
    return sha,True

def accepted_attempt(db,day):
    """Validate every same-day record; never turn a capacity shortfall into readiness."""
    accepted=False
    old=db.execute('SELECT val,sha FROM opening WHERE day=?',(day,)).fetchone()
    if old and digest(old[0])!=old[1]:
        raise Block('opening_record_changed')
    # Legacy records remain immutable and are not promoted to new-policy acceptance.
    for raw,sha,flag in db.execute('SELECT val,sha,accepted FROM opening_attempts WHERE day=?',(day,)):
        if digest(raw)!=sha:
            raise Block('opening_attempt_changed')
        obj=json.loads(raw)
        eligible=(obj.get('day')==day and obj.get('quotes_validated') is True
                  and obj.get('display_capacity_pass') is True
                  and obj.get('capacity_shortfalls')==[]
                  and obj.get('execution_authorized') is False
                  and obj.get('submissions_enabled') is False)
        if bool(flag)!=eligible:
            raise Block('opening_attempt_flag_mismatch')
        accepted=accepted or eligible
    return accepted

def save_attempt(db,day,obj):
    raw=payload(obj)
    sha=digest(raw)
    accepted=int(obj['display_capacity_pass'])
    with db:
        db.execute('BEGIN IMMEDIATE')
        if accepted_attempt(db,day):
            return sha,False,True
        old=db.execute('SELECT val,accepted FROM opening_attempts WHERE day=? AND sha=?',(day,sha)).fetchone()
        if old:
            if old!=(raw,accepted):
                raise Block('opening_attempt_changed')
            return sha,False,bool(accepted)
        db.execute('INSERT INTO opening_attempts VALUES(?,?,?,?)',(day,sha,raw,accepted))
    if db.execute('SELECT val,accepted FROM opening_attempts WHERE day=? AND sha=?',(day,sha)).fetchone()!=(raw,accepted):
        raise Block('opening_attempt_readback_failed')
    return sha,True,bool(accepted)

def cycle(quant, db, env=os.environ, emit=print, funded_gate=None):
    # Quant signal uses its existing GET-only data functions; the old order loop is never invoked.
    clock=checked('CLOCK',quant.api,'/v2/clock')
    now=window(clock); day=str(now.date())
    if accepted_attempt(db,day):
        return 'preview_already_recorded'
    if funded_gate is not None:
        checked('FUNDED',funded_gate,env['KEY6030_PAPER_ACCOUNT_ID'])
    reader=paper_reader(env['APCA_API_KEY_ID'],env['APCA_API_SECRET_KEY'])
    r=checked('ACCOUNT',inspect_account,reader,env.get('KEY6030_PAPER_ACCOUNT_ID'))
    if r['binding']!='match' or r['status']!='reconciled': raise Block('account_not_flat_bound_active')
    anchor(db,r['account_fingerprint'])
    (_,core,_),prev=checked('SIGNAL',quant.today_signal,now.date())
    if prev>=now.date(): raise Block('signal_not_prior')
    if core not in ('TMF','TMV'):
        raise Block('invalid_core')
    orders=quant.make_plan({},CAPITAL,core,True)
    dollars={x['symbol']:x['notional'] for x in orders}
    if len(orders)!=5 or set(dollars)!={core,'TQQQ','SPXL','HIBL','HCMT'}:
        raise Block('unexpected_key_basket')
    assets={s:checked('ASSETS',quant.api,'/v2/assets/'+s) for s in dollars}
    feed=quote_feed(now.date())
    quotes=checked('QUOTES',quant.api,'/v2/stocks/quotes/latest',dict(symbols=','.join(dollars),feed=feed),data=True)['quotes']
    if feed=='iex':
        checked('BASIC_QUOTES',validate_basic_quotes,quotes)
    latest=window(checked('CLOCK',quant.api,'/v2/clock'))
    if latest.date()!=now.date(): raise Block('different_session')
    obj=checked('EXPOSURE',plan,dollars,quotes,assets,latest)
    proof=checked('FUNDED',funded_gate,env['KEY6030_PAPER_ACCOUNT_ID']) if funded_gate is not None else None
    obj.update(day=day,signal_day=str(prev),core=core,utc=latest.astimezone(timezone.utc).isoformat(),
               quote_feed=feed, quote_scope='IEX_only_not_NBBO' if feed=='iex' else 'SIP',
               signal_feed='sip', basic_expires=str(BASIC_END), execution_authorized=False,
               quotes_validated=True, display_capacity_pass=not obj['capacity_shortfalls'],
               funded_sync=proof, operational_opening_pass=bool(proof and not obj['capacity_shortfalls']),
               quote_snapshot={symbol:{k:q[k] for k in ('t','bp','ap','as','c')}
                               | ({'bs':q['bs']} if 'bs' in q else {}) for symbol,q in quotes.items()})
    sha,fresh,accepted=checked('JOURNAL',save_attempt,db,day,obj)
    if fresh:
        emit('KEY6030_OPENING_PREVIEW '+payload({**obj,'sha':sha}))
        if proof is not None and obj['operational_opening_pass']:
            emit('KEY6030_OPS16_OPENING '+payload({'day':day,'sha':sha,'funded_sync_sha256':proof['sha256'],
                 'quote_feed':feed,'legs':len(obj['legs']),'exposure_bound':obj['exposure_bound'],
                 'status':'opening_preview_validated','execution_authorized':False,'submissions_enabled':False}))
    return 'preview_recorded' if accepted else 'preview_insufficient_display'


def data_preflight(quant, emit=print):
    """Read-only connectivity probe, not an opening plan or executable quote."""
    from datetime import timedelta
    results: dict[str, dict[str, object]] = {}
    def probe(name, fn):
        try:
            value = fn()
            results[name] = {"status": "ok"}
            return value
        except StageFailure as exc:
            results[name] = {"status": "failed", "http": exc.http_status,
                             "kind": exc.kind}
        except Exception as exc:
            results[name] = {"status": "failed", "kind": type(exc).__name__}
        return None
    def calendar_session():
        clock = quant.api('/v2/clock')
        day = datetime.fromisoformat(clock['timestamp']).astimezone(MARKET).date()
        rows = quant.api('/v2/calendar', {'start': str(day-timedelta(days=10)), 'end': str(day)})
        days = [datetime.fromisoformat(row['date']).date() for row in rows]
        return max(d for d in days if d <= day)
    day = probe('CALENDAR', lambda: checked('CALENDAR', calendar_session))
    if day is not None:
        probe('SIGNAL', lambda: checked('SIGNAL', quant.today_signal, day))
    else:
        results['SIGNAL'] = {"status": "skipped"}
    symbols = ('TMF', 'TMV', 'TQQQ', 'SPXL', 'HIBL', 'HCMT')
    for symbol in symbols:
        def asset(s=symbol):
            a = quant.api('/v2/assets/'+s)
            if a.get('symbol') != s or a.get('status') != 'active' or a.get('tradable') is not True:
                raise Block('unsupported_asset')
            if type(a.get('fractionable')) is not bool or (s == 'HCMT' and a['fractionable']):
                raise Block('unexpected_capability')
            return True
        probe('ASSET_'+symbol, lambda: checked('ASSETS', asset))
    feed=quote_feed(day) if day is not None else None
    def quote_coverage():
        q = quant.api('/v2/stocks/quotes/latest', {'symbols': ','.join(symbols), 'feed': feed}, data=True)['quotes']
        if not all(s in q and q[s].get('t') for s in symbols):
            raise Block('incomplete_quote_coverage')
        return True
    if feed:
        probe(feed.upper()+'_QUOTES', lambda: checked('QUOTES', quote_coverage))
    else:
        results['QUOTE_FEED']={'status':'skipped'}
    obj = {'session': str(day) if day else None, 'checks': results,
           'all_pass': all(v['status']=='ok' for v in results.values()),
           'quote_feed':feed, 'signal_feed':'sip', 'basic_expires':str(BASIC_END),
           'opening_validated': False, 'submissions_enabled': False}
    emit('KEY6030_DATA_PREFLIGHT '+payload(obj))
    return obj
