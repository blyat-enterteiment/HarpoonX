"""GET-only PAPER adapter. No order submission."""
import json
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.parse import urlencode
from urllib.error import HTTPError
import re
from uuid import UUID
from funded_ledger import number

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None

class PaperReader:
    def __init__(self,key,secret,account,opener=None):
        if not key or not secret: raise ValueError('credentials required')
        self.account=str(UUID(account))
        self._headers={'APCA-API-KEY-ID':key,'APCA-API-SECRET-KEY':secret,'Accept':'application/json'}
        self._opener=opener or build_opener(NoRedirect())
    def _get(self,path,params=None):
        allowed = ('/v2/account','/v2/positions','/v2/account/activities/FILL','/v2/account/activities','/v2/orders','/v2/orders:by_client_order_id','/v2/clock')
        if path not in allowed:
            prefix = '/v2/orders/'
            if path in tuple('/v2/assets/'+s for s in ('TMF','TMV','TQQQ','SPXL','HIBL','HCMT')):
                pass
            elif not path.startswith(prefix) or str(UUID(path[len(prefix):])) != path[len(prefix):]:
                raise ValueError('unsupported path')
        req=Request('https://paper-api.alpaca.markets'+path+('?' + urlencode(params) if params else ''),headers=self._headers,method='GET')
        with self._opener.open(req,timeout=15) as response: return json.load(response)
    def _account(self):
        a=self._get('/v2/account')
        if str(UUID(a['id']))!=self.account or a['currency']!='USD': raise ValueError('account mismatch')
        return a
    def snapshot(self):
        a=self._account(); rows=self._get('/v2/positions'); b=self._account()
        if any(a[k]!=b[k] for k in ('cash','equity','portfolio_value')): raise ValueError('unstable snapshot')
        positions={r['symbol']:number(r['qty']) for r in rows}
        if len(positions)!=len(rows): raise ValueError('duplicate position')
        cash=number(b['cash']); equity=number(b['equity'])
        if abs(cash+sum(number(r['market_value']) for r in rows)-equity)>number('0.01'): raise ValueError('accounting mismatch')
        return {'cash':cash,'equity':equity,'positions':positions}
    def order(self, oid: str) -> dict:
        oid = str(UUID(oid))
        self._account()
        row = self._get('/v2/orders/'+oid)
        if not isinstance(row,dict) or row.get('id') != oid: raise ValueError('order identity mismatch')
        self._account()
        return row
    def order_by_client_id(self, cid: str) -> dict | None:
        if not re.fullmatch(r'hx-[a-f0-9]{40}',cid):
            raise ValueError('unsupported client order identity')
        self._account()
        try:
            row=self._get('/v2/orders:by_client_order_id',{'client_order_id':cid})
        except HTTPError as exc:
            if exc.code!=404:
                raise
            self._account()
            return None
        if not isinstance(row,dict) or row.get('client_order_id')!=cid:
            raise ValueError('client order identity mismatch')
        UUID(row['id'])
        self._account()
        return row
    def fills(self,after,until):
        return self._activities(after,until,True)
    def activities(self, after: str, until: str) -> list[dict]:
        return self._activities(after,until,False)
    def _activities(self,after,until,fills_only):
        if not after or not until or after>=until: raise ValueError('bounded interval required')
        self._account(); params={'after':after,'until':until,'direction':'asc','page_size':100}; seen=set(); out=[]
        for _ in range(100):
            rows=self._get('/v2/account/activities/FILL' if fills_only else '/v2/account/activities',params)
            if not isinstance(rows,list) or len(rows)>100: raise ValueError('invalid page')
            for r in rows:
                if not isinstance(r.get('id'),str) or not r['id'] or r['id'] in seen or (fills_only and r['activity_type']!='FILL'): raise ValueError('invalid activity')
                seen.add(r['id']); out.append(r)
            if len(rows)<100:
                self._account(); return out
            params['page_token']=rows[-1]['id']
        raise ValueError('pagination exhausted')
