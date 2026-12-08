"""Read-only TWS market data worker. Outbound HTTPS only; no order methods.
Run with a private JSON config containing url/token/port/client_id.
"""
import argparse
import fcntl
import asyncio
import json
import math
import os
import stat
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from ibapi.client import EClient
from ibapi.wrapper import EWrapper
from ibapi.contract import Contract

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from automation.occ import parse_occ

UTC=timezone.utc
NY=ZoneInfo('America/New_York')

class Feed(EWrapper):
    def __init__(self,port=7496,client_id=179):
        self.loop=asyncio.get_running_loop(); self.client=EClient(self)
        self.port,self.client_id=port,client_id
        self.ready=asyncio.Event(); self.counter=30000; self.pending={}
        self.subs={}; self.by_id={}; self.chains={}; self.activity={}
        self.limit=85; self.lock=asyncio.Lock(); self.connection_lock=asyncio.Lock()

    def next_id(self): self.counter+=1; return self.counter
    def nextValidId(self,orderId): self.loop.call_soon_threadsafe(self.ready.set)
    def connectionClosed(self): self.loop.call_soon_threadsafe(self.invalidate)
    def invalidate(self):
        self.ready.clear(); self.subs.clear(); self.by_id.clear(); self.activity.clear(); self.chains.clear()
        for future,rows in self.pending.values():
            if not future.done(): future.set_exception(RuntimeError('TWS_DISCONNECTED'))
        self.pending.clear()
    def error(self,*args):
        if len(args)>=4 and isinstance(args[2],int): rid,code=args[0],args[2]
        else: rid,code=args[0],args[1]
        self.loop.call_soon_threadsafe(self.on_error,rid,code)
    def on_error(self,rid,code):
        if code in (1100,1101,1300,2110): self.invalidate()
        if code==1102: self.ready.set()
        if rid in self.pending and code not in (2104,2106,2158):
            future,_=self.pending[rid]
            if not future.done(): future.set_exception(RuntimeError('TWS_CODE_'+str(code)))
        if rid in self.by_id and code not in (2104,2106,2158):
            self.by_id[rid]['error']=code
    def marketDataType(self,rid,kind): self.loop.call_soon_threadsafe(self.kind,rid,kind)
    def kind(self,rid,kind):
        if rid in self.by_id:
            self.by_id[rid]['kind']=kind
            if kind!=1: self.by_id[rid]['ticks'].clear()
    def tickPrice(self,rid,field,price,attrib):
        if field in (1,2,4,9): self.loop.call_soon_threadsafe(self.tick,rid,field,float(price))
    def tickSize(self,rid,field,size):
        if field in (0,3,8,27,28): self.loop.call_soon_threadsafe(self.tick,rid,field,float(size))
    def tickOptionComputation(self,rid,field,attrib,iv,delta,*args):
        if field in (10,11,12,13): self.loop.call_soon_threadsafe(self.greeks,rid,iv,delta)
    def greeks(self,rid,iv,delta):
        sub=self.by_id.get(rid)
        if sub:
            if delta is not None and math.isfinite(delta) and abs(delta)<=1: sub['delta']=delta
            if iv is not None and math.isfinite(iv) and 0<=iv<10: sub['iv']=iv
    def tick(self,rid,field,value):
        sub=self.by_id.get(rid)
        if not sub or not math.isfinite(value) or value<0: return
        now=time.time(); old=sub['ticks'].get(field)
        sub['ticks'][field]=(value,now)
        if field==8 and sub.get('kind')==1:
            # Never count initial cumulative volume, restarts, or gaps as new activity.
            if old and 0<=now-old[1]<=60 and value>=old[0]:
                delta=int(value-old[0]); bid=sub['ticks'].get(1); ask=sub['ticks'].get(2)
                if delta>0 and bid and ask and 0<bid[0]<=ask[0] and now-min(bid[1],ask[1])<=10:
                    history=self.activity.setdefault(sub['symbol'],deque())
                    history.append((now,delta,delta*(bid[0]+ask[0])/2*100))
                    while history and now-history[0][0]>3700: history.popleft()
    def historicalData(self,rid,bar): self.loop.call_soon_threadsafe(self.detail,rid,float(bar.close))
    def historicalDataEnd(self,rid,start,end): self.loop.call_soon_threadsafe(self.finish,rid)
    def contractDetails(self,rid,details): self.loop.call_soon_threadsafe(self.detail,rid,details.contract)
    def detail(self,rid,contract):
        if rid in self.pending: self.pending[rid][1].append(contract)
    def contractDetailsEnd(self,rid): self.loop.call_soon_threadsafe(self.finish,rid)
    def finish(self,rid):
        entry=self.pending.get(rid)
        if entry and not entry[0].done(): entry[0].set_result(entry[1])

    async def connect(self):
        async with self.connection_lock:
            if self.ready.is_set(): return
            if self.client.isConnected(): self.client.disconnect()
            self.invalidate()
            await asyncio.to_thread(self.client.connect,'127.0.0.1',self.port,self.client_id)
            threading.Thread(target=self.client.run,daemon=True).start()
            await asyncio.wait_for(self.ready.wait(),10)
            self.client.reqMarketDataType(1)

    async def details(self,contract):
        rid=self.next_id(); future=self.loop.create_future(); self.pending[rid]=(future,[])
        self.client.reqContractDetails(rid,contract)
        try: return await asyncio.wait_for(future,15)
        finally: self.pending.pop(rid,None)

    def option(self,symbol):
        occ=parse_occ(symbol)
        if not occ: raise ValueError('INVALID_OPTION_SYMBOL')
        c=Contract(); c.symbol='SPX' if occ.root=='SPXW' else occ.root
        c.secType='OPT'; c.exchange='SMART'; c.currency='USD'; c.multiplier='100'
        c.lastTradeDateOrContractMonth=occ.expiry.strftime('%Y%m%d')
        c.right='C' if occ.right=='CALL' else 'P'; c.strike=float(occ.strike)
        c.tradingClass=occ.root
        return c

    async def subscribe(self,symbol,contract=None,priority=False):
        async with self.lock:
            now=time.time()
            if symbol in self.subs:
                sub=self.subs[symbol]; sub['used']=now
                if priority: sub['protected_until']=now+120
                return sub
            if len(self.subs)>=self.limit:
                candidates=[s for s in self.subs.values() if s['protected_until']<now]
                if not candidates: raise RuntimeError('MARKET_DATA_CAPACITY')
                victim=min(candidates,key=lambda s:s['used'])
                self.client.cancelMktData(victim['id']); self.subs.pop(victim['symbol']); self.by_id.pop(victim['id'])
                self.activity.pop(victim['symbol'],None)
            rid=self.next_id()
            sub={'id':rid,'symbol':symbol,'ticks':{},'kind':None,'used':now,'protected_until':now+120 if priority else 0}
            self.subs[symbol]=sub; self.by_id[rid]=sub
            self.client.reqMktData(rid,contract or self.option(symbol),'100,101' if parse_occ(symbol) else '',False,False,[])
            await asyncio.sleep(.025)
            return sub

    def row(self,sub):
        ticks=sub['ticks']; bid=ticks.get(1); ask=ticks.get(2); now=time.time()
        if sub.get('error') or sub['kind']!=1 or not bid or not ask: return None
        stamp=min(bid[1],ask[1])
        if not 0<=now-stamp<=10 or not 0<bid[0]<=ask[0]: return None
        return {'option_symbol':sub['symbol'],'nbbo_bid':bid[0],'nbbo_ask':ask[0],
                'last_price':ticks.get(4,(None,))[0], 'volume':int(ticks[8][0]) if 8 in ticks else None,
                'open_interest':int(ticks.get(27,ticks.get(28))[0]) if 27 in ticks or 28 in ticks else None,
                'delta':sub.get('delta'),'implied_volatility':sub.get('iv'),
                'last_tape_time':datetime.fromtimestamp(stamp,UTC).isoformat(),'data_type':1}

    async def quotes(self,symbols,priority=False):
        if len(symbols)>85: raise RuntimeError('TOO_MANY_CONTRACTS')
        subs=[]
        for symbol in dict.fromkeys(symbols):
            subs.append(await self.subscribe(symbol,priority=priority))
        deadline=time.monotonic()+5
        while time.monotonic()<deadline and not all(self.row(s) for s in subs): await asyncio.sleep(.1)
        return [row for s in subs if (row:=self.row(s))]

    async def spot(self,ticker):
        if not ticker.isalpha() or len(ticker)>6: raise ValueError('INVALID_TICKER')
        c=Contract(); c.symbol=ticker; c.secType='IND' if ticker=='SPX' else 'STK'
        c.exchange='CBOE' if ticker=='SPX' else 'SMART'; c.currency='USD'
        sub=await self.subscribe('@'+ticker,c)
        for _ in range(50):
            last=sub['ticks'].get(4)
            if sub['kind']==1 and last and last[0]>0 and time.time()-last[1]<=30: return last[0]
            await asyncio.sleep(.1)
        raise RuntimeError('NO_FRESH_UNDERLYING')

    async def chain(self,ticker='SPX',expiry=None,right=None,limit=60):
        if ticker!='SPX': raise RuntimeError('COMPANY_SELECTION_NOT_CONFIGURED')
        expiry=expiry or datetime.now(NY).date().isoformat()
        try: spot=await self.spot(ticker)
        except RuntimeError:
            # Historical close is only a search centre; never an executable price.
            key_seed='SPX-search-centre'; cached_seed=self.chains.get(key_seed)
            if cached_seed and time.time()-cached_seed[0]<300: spot=cached_seed[1]
            else:
                c=Contract(); c.symbol='SPX'; c.secType='IND'; c.exchange='CBOE'; c.currency='USD'
                rid=self.next_id(); future=self.loop.create_future(); self.pending[rid]=(future,[])
                self.client.reqHistoricalData(rid,c,'','2 D','1 day','TRADES',1,1,False,[])
                try:
                    history=await asyncio.wait_for(future,10)
                    if not history or history[-1]<=0: raise RuntimeError('NO_CHAIN_SEARCH_CENTRE')
                    spot=history[-1]; self.chains[key_seed]=(time.time(),spot)
                finally:
                    self.pending.pop(rid,None); self.client.cancelHistoricalData(rid)
        key=(ticker,expiry,right); cached=self.chains.get(key)
        if cached and time.time()-cached[0]<300: contracts=cached[1]
        else:
            c=Contract(); c.symbol='SPX'; c.secType='OPT'; c.exchange='SMART'; c.currency='USD'; c.multiplier='100'
            c.tradingClass='SPXW'; c.lastTradeDateOrContractMonth=expiry.replace('-','')
            if right: c.right='C' if right.lower() in ('call','c') else 'P'
            contracts=await self.details(c); self.chains[key]=(time.time(),contracts)
        valid=[c for c in contracts if c.multiplier=='100' and c.tradingClass=='SPXW' and parse_occ(c.localSymbol)]
        # Equal call/put coverage; bounded around the underlying, not a full-chain promise.
        selected=[]
        for side in ('C','P'):
            part=sorted((c for c in valid if c.right==side),key=lambda c:abs(c.strike-spot))
            selected.extend(part[:limit if right else limit//2])
        symbols=[]
        for c in selected:
            symbol=parse_occ(c.localSymbol).symbol; symbols.append(symbol)
            await self.subscribe(symbol,c)
        return await self.quotes(symbols)

    async def activity_report(self,start,end):
        await self.chain(limit=40)
        a=datetime.fromisoformat(start).timestamp(); b=datetime.fromisoformat(end).timestamp()
        rows=[]
        for symbol,history in self.activity.items():
            occ=parse_occ(symbol)
            if not occ or occ.root!='SPXW' or occ.expiry!=datetime.now(NY).date(): continue
            samples=[x for x in history if a<=x[0]<=b]
            if samples:
                rows.append({'symbol':symbol,'volume':sum(x[1] for x in samples),
                             'estimated_value':sum(x[2] for x in samples),'last_at':samples[-1][0]})
        return {'rows':rows,'coverage':sum(1 for s in self.subs if s.startswith('SPXW')),'partial':True}

    async def execute(self,job):
        if not self.ready.is_set(): raise RuntimeError('TWS_DISCONNECTED')
        params=job.get('params',{}); op=job['op']
        if op=='quotes': return await self.quotes(**params)
        if op=='chain': return await self.chain(**params)
        if op=='spot': return await self.spot(**params)
        if op=='activity': return await self.activity_report(**params)
        raise ValueError('UNSUPPORTED_OPERATION')

async def main(config):
    feed=Feed(config.get('port',7496),config.get('client_id',179))
    url=config['url'].rstrip('/')
    if not url.startswith('https://'): raise ValueError('HTTPS_REQUIRED')
    tasks=set(); seen=set(); semaphore=asyncio.Semaphore(3)
    async def warm_radar():
        while True:
            local=datetime.now(NY)
            minute=local.hour*60+local.minute
            if feed.ready.is_set() and local.weekday()<5 and 565<=minute<965:
                try:
                    async with semaphore: await asyncio.wait_for(feed.chain(limit=40),28)
                except Exception: pass
            await asyncio.sleep(30)
    radar_task=asyncio.create_task(warm_radar())
    async with httpx.AsyncClient(timeout=10,headers={'Authorization':'Bearer '+config['token']}) as http:
        async def run_job(job):
            try:
                async with semaphore:
                    data=await asyncio.wait_for(feed.execute(job),28)
                result={'id':job['id'],'data':data}
            except Exception as exc: result={'id':job['id'],'error':type(exc).__name__+':'+str(exc)[:80]}
            try:
                response=await http.post(url+'/bridge/tws/result',json=result); response.raise_for_status()
            except httpx.HTTPError: pass
            finally: seen.discard(job['id'])
        try:
            while True:
                if not feed.ready.is_set():
                    try: await feed.connect()
                    except Exception: print('TWS reconnect pending',flush=True)
                try:
                    response=await http.post(url+'/bridge/tws/poll',json={'connected':feed.ready.is_set()})
                    response.raise_for_status()
                    for job in response.json()['jobs']:
                        if job['id'] not in seen:
                            seen.add(job['id']); task=asyncio.create_task(run_job(job)); tasks.add(task); task.add_done_callback(tasks.discard)
                except (httpx.HTTPError,ValueError): print('Cloud link unavailable; retrying',flush=True)
                await asyncio.sleep(.5)
        finally:
            radar_task.cancel()
            await asyncio.gather(radar_task,return_exceptions=True)
            for task in tasks: task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            feed.client.disconnect()

if __name__=='__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('--config',required=True); args=parser.parse_args()
    path=Path(args.config); info=path.stat()
    if info.st_mode & 0o077 or info.st_uid!=os.getuid() or not stat.S_ISREG(info.st_mode): raise SystemExit('Config must be private (0600)')
    lock=path.with_suffix('.lock').open('w')
    try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: raise SystemExit('TWS bridge is already running')
    asyncio.run(main(json.loads(path.read_text())))
