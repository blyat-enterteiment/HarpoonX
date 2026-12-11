"""Private PAPER read-only acceptance; no orders, no ledger mutation."""
import hashlib
import json
import os
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from urllib.error import HTTPError
from uuid import UUID
from alpaca_reader import PaperReader

D = Decimal
ASSETS = frozenset(('TMF','TMV','TQQQ','SPXL','HIBL','HCMT'))
START = '2026-12-07T00:00:00Z'
FIELDS = ('id','currency','status','cash','equity','portfolio_value',
          'account_blocked','trading_blocked','trade_suspended_by_user')

class Block(ValueError):
    pass

def require(condition, code):
    if not condition:
        raise Block(code)

def amount(value):
    require(isinstance(value,(str,int)) and not isinstance(value,bool),'invalid_amount')
    x = D(value)
    require(x.is_finite(),'nonfinite_amount')
    return x

def stamp(value):
    t = datetime.fromisoformat(value.replace('Z','+00:00'))
    require(t.tzinfo is not None,'naive_timestamp')
    return t

def digest(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def open_orders(reader):
    seen = set()
    params = {'status':'open','limit':500,'direction':'desc','nested':'false'}
    for _ in range(20):
        rows = reader._get('/v2/orders',params)
        require(isinstance(rows,list) and len(rows)<=500,'order_page')
        for row in rows:
            oid = str(UUID(row['id']))
            require(oid not in seen,'duplicate_order')
            seen.add(oid)
        if len(rows)<500:
            return sorted(seen)
        params['before_order_id'] = rows[-1]['id']
    raise Block('order_pagination_exhausted')

def validate_fills(rows, start, end):
    seen = set()
    last = stamp(start)
    totals: dict[str, tuple[str, str, Decimal]] = {}
    require(isinstance(rows,list),'fill_page')
    for row in rows:
        eid = row['id']; oid = str(UUID(row['order_id'])); t = stamp(row['transaction_time'])
        require(isinstance(eid,str) and bool(eid) and eid not in seen,'duplicate_fill')
        require(last<=t<=stamp(end),'fill_time')
        require(row['activity_type']=='FILL' and row['type'] in ('fill','partial_fill'),'fill_type')
        q,p,c,leaves = map(amount,(row['qty'],row['price'],row['cum_qty'],row['leaves_qty']))
        require(q>0 and p>0 and c>=q and leaves>=0,'fill_amounts')
        require(row['side'] in ('buy','sell'),'fill_side')
        require(row['type']!='fill' or leaves==0,'fill_leaves')
        prior = totals.get(oid)
        if prior:
            require(prior[0]==row['symbol'] and prior[1]==row['side'] and c==prior[2]+q,'fill_sequence')
        totals[oid]=(row['symbol'],row['side'],c)
        seen.add(eid); last=t
    return len(totals)

def inspect(reader, now):
    end = now.astimezone(timezone.utc).isoformat().replace('+00:00','Z')
    with localcontext() as ctx:
        ctx.prec=50
        a=reader._account(); positions=reader._get('/v2/positions'); orders=open_orders(reader)
        fills=reader.fills(START,end); fill_orders=validate_fills(fills,START,end)
        repeat_positions=reader._get('/v2/positions'); repeat_orders=open_orders(reader); b=reader._account()
        require(all(a[k]==b[k] for k in FIELDS),'unstable_account')
        require(isinstance(positions,list) and isinstance(repeat_positions,list),'positions_shape')
        def pos_view(rows):
            return sorted((r['symbol'],str(amount(r['qty'])),str(amount(r['market_value']))) for r in rows)
        view=pos_view(positions)
        require(view==pos_view(repeat_positions) and orders==repeat_orders,'unstable_inventory_or_orders')
        require(len({r[0] for r in view})==len(view),'duplicate_position')
        cash,equity,portfolio=map(amount,(b['cash'],b['equity'],b['portfolio_value']))
        values=[(s,amount(q),amount(v)) for s,q,v in view]
        gross=sum((abs(v) for _,_,v in values),D(0))
        checks={
            'account_bound':True,
            'stable_snapshot':True,
            'accounting_match':abs(cash+sum((v for _,_,v in values),D(0))-equity)<=D('.01') and abs(portfolio-equity)<=D('.01'),
            'active_unblocked':b['status']=='ACTIVE' and all(b[k] is False for k in FIELDS[-3:]),
            'cash_nonnegative':cash>=0 and equity>0,
            'inventory_eligible':all(s in ASSETS and q>0 and v>0 and (s!='HCMT' or q==q.to_integral_value()) for s,q,v in values),
            'exposure_cap':equity>0 and gross<=D('.90')*equity,
            'open_orders_clear':not orders,
            'fills_schema_and_pagination':True,
            'fills_eligible':all(r['symbol'] in ASSETS for r in fills),
        }
        return {'checks':checks,'all_read_checks_pass':all(checks.values()),'positions':len(view),'open_orders':len(orders),'fill_count':len(fills),'fill_order_count':fill_orders,'fill_window_start':START,'fill_window_end':end,'snapshot_sha256':digest([b['id'],str(cash),str(equity),view,orders]),'fills_sha256':digest(fills),'account_fingerprint':digest(['paper-account',b['id']]),'execution_reconciled':False,'ledger_reconciled':False,'fees_reconciled':False}

def run_receipt(env=None,emit=print):
    env=os.environ if env is None else env
    common={'mode':'read_only','submissions_enabled':False,'utc':datetime.now(timezone.utc).isoformat(),'commit':env.get('RENDER_GIT_COMMIT','local')}
    try:
        reader=PaperReader(env['APCA_API_KEY_ID'],env['APCA_API_SECRET_KEY'],env['KEY6030_PAPER_ACCOUNT_ID'])
        result=inspect(reader,datetime.now(timezone.utc))
        result['status']='read_checks_pass' if result['all_read_checks_pass'] else 'read_checks_blocked'
    except HTTPError as exc:
        result={'status':'http_error','http':exc.code}
    except Block as exc:
        result={'status':'blocked','reason':str(exc)}
    except Exception as exc:
        result={'status':'blocked','kind':type(exc).__name__}
    emit('KEY6030_OPS07 '+json.dumps({**common,**result},sort_keys=True))
    return result
