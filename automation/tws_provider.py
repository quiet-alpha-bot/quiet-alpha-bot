"""Authenticated outbound TWS relay. No broker order routing."""
import asyncio
import hmac
import os
import secrets
import time
from datetime import datetime, timezone
from aiohttp import web
from .models import quote_from_uw_row, dec
from .uw_client import UWError, UWResponse

class TWSProvider:
    source = 'TWS'
    def __init__(self, settings, token=None):
        self._settings = settings
        self.token = token or os.environ.get('TWS_BRIDGE_TOKEN', '')
        if len(self.token) < 32:
            raise ValueError('TWS_BRIDGE_TOKEN must contain at least 32 characters')
        self.jobs = {}
        self.last_seen = 0
        self.last_rate = {}
        self.request_count = self.error_count = self.rate_limited_count = 0
        self.worker_ready = False

    async def start(self): pass
    async def close(self):
        for _, future, _ in list(self.jobs.values()):
            if not future.done(): future.set_exception(UWError('network', 'TWS bridge stopped'))
        self.jobs.clear()

    def health(self):
        return {'source': 'TWS', 'bridge_connected': time.monotonic()-self.last_seen < 10,
                'tws_connected': self.worker_ready and time.monotonic()-self.last_seen < 10}

    def routes(self, app):
        app.router.add_post('/bridge/tws/poll', self.poll)
        app.router.add_post('/bridge/tws/result', self.result)
        app.router.add_post('/bridge/tws/check', self.check)

    async def check(self, request):
        if not self.authorized(request): raise web.HTTPUnauthorized()
        from .occ import parse_occ
        body=await request.json()
        if body.get('radar') is True:
            from datetime import timedelta
            from .tws_radar import TWSActivity, activity_text
            now=datetime.now(timezone.utc)
            try:
                snapshot=await TWSActivity(self).radar_snapshot(now-timedelta(minutes=5),now)
            except UWError as exc:
                return web.json_response({'ok':False,'reason':exc.kind},status=503)
            return web.json_response({'ok':bool(snapshot.contracts),'source':'TWS',
                                      'contracts_with_activity':len(snapshot.contracts),
                                      'coverage':snapshot.coverage,'report':activity_text(snapshot,now)})
        symbols=body.get('symbols',[])
        if not isinstance(symbols,list) or not 1<=len(symbols)<=5 or any(not isinstance(s,str) or not parse_occ(s) for s in symbols):
            raise web.HTTPBadRequest()
        try:
            quotes,response=await self.quotes_for(symbols)
        except UWError as exc:
            return web.json_response({'ok':False,'reason':exc.kind},status=503)
        return web.json_response({'ok':bool(quotes),'source':'TWS','requested':len(symbols),
                                  'fresh_quotes':len(quotes),'latency_ms':response.latency_ms,
                                  'quotes':[{**q.as_record(),'data_type':1} for q in quotes.values()]})

    def authorized(self, request):
        return hmac.compare_digest(request.headers.get('Authorization', ''), 'Bearer '+self.token)

    async def poll(self, request):
        if not self.authorized(request): raise web.HTTPUnauthorized()
        body = await request.json()
        self.last_seen = time.monotonic()
        self.worker_ready = body.get('connected') is True
        now = time.monotonic(); jobs=[]
        for ident, (payload, future, delivered) in list(self.jobs.items()):
            if len(jobs)>=20: break
            if not future.done() and now-delivered > 35:
                jobs.append({'id':ident, **payload})
                self.jobs[ident]=(payload,future,now)
        return web.json_response({'jobs':jobs})

    async def result(self, request):
        if not self.authorized(request): raise web.HTTPUnauthorized()
        body=await request.json()
        entry=self.jobs.get(body.get('id'))
        if entry and not entry[1].done(): entry[1].set_result(body)
        return web.json_response({'ok':True})

    async def rpc(self, op, **params):
        if not self.health()['tws_connected']:
            raise UWError('network','TWS bridge unavailable')
        if len(self.jobs)>=32: raise UWError('rate_limited','TWS relay busy')
        ident=secrets.token_hex(16); future=asyncio.get_running_loop().create_future()
        self.jobs[ident]=({'op':op,'params':params},future,0)
        started=time.monotonic()
        try:
            response=await asyncio.wait_for(future,32)
            self.request_count+=1
            if response.get('error'): raise UWError('network','TWS '+str(response['error'])[:80])
            return response.get('data'), int((time.monotonic()-started)*1000)
        except asyncio.TimeoutError as exc:
            self.error_count+=1
            raise UWError('timeout','TWS bridge request timed out') from exc
        finally: self.jobs.pop(ident,None)

    @staticmethod
    def valid_quotes(rows):
        out=[]; now=datetime.now(timezone.utc)
        for row in rows or []:
            if not isinstance(row,dict) or row.get('data_type')!=1: continue
            qt=quote_from_uw_row(row)
            if qt is None or qt.last_tape_time is None: continue
            if not 0 <= (now-qt.last_tape_time).total_seconds() <= 10: continue
            if qt.bid is None or qt.ask is None or not 0<qt.bid<=qt.ask: continue
            out.append(qt)
        return out

    async def quotes_for(self,symbols):
        if not symbols: return {},None
        rows,ms=await self.rpc('quotes',symbols=list(dict.fromkeys(symbols)),priority=True)
        quotes=self.valid_quotes(rows); allowed=set(symbols)
        return {q.symbol:q for q in quotes if q.symbol in allowed},UWResponse({},200,ms)

    async def option_contracts(self,ticker,expiry=None,option_type=None,symbols=None,page=0,limit=500):
        if symbols:
            quotes,response=await self.quotes_for(symbols)
            return list(quotes.values()),response
        if page: return [],UWResponse({},200,0)
        rows,ms=await self.rpc('chain',ticker=ticker,expiry=expiry.isoformat() if expiry else None,
                               right=option_type,limit=min(limit,60))
        return self.valid_quotes(rows),UWResponse({},200,ms)

    async def chain(self,direction,expiry):
        rows,response=await self.option_contracts('SPX',expiry,direction.value.lower())
        return 'SPX',rows,{'source':'TWS','bounded_chain':True,'latency_ms':[response.latency_ms]}

    async def spot(self,ticker):
        try:
            value,_=await self.rpc('spot',ticker=ticker)
            return dec(value)
        except UWError:
            return None

    async def get(self,*args,**kwargs):
        raise UWError('unsupported','UW flow endpoints unavailable in TWS mode')
