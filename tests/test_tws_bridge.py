import asyncio
import time
import unittest
from datetime import datetime,timezone,timedelta
from unittest.mock import Mock,AsyncMock
from aiohttp import web
from automation.tws_provider import TWSProvider
from automation.uw_client import UWError
from bridge.tws_worker import Feed

class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self): self.p=TWSProvider(None,'t'*40)
    def req(self,body,token='t'*40): return Mock(headers={'Authorization':'Bearer '+token},json=AsyncMock(return_value=body))
    async def test_unauthorized_cannot_poll_or_inject(self):
        for method in (self.p.poll,self.p.result):
            with self.assertRaises(web.HTTPUnauthorized): await method(self.req({},'wrong'))
    async def test_roundtrip_and_cleanup(self):
        await self.p.poll(self.req({'connected':True}))
        task=asyncio.create_task(self.p.rpc('quotes',symbols=['SPXW261208C07300000']))
        await asyncio.sleep(0)
        response=await self.p.poll(self.req({'connected':True}))
        import json
        job=json.loads(response.body)['jobs'][0]
        await self.p.result(self.req({'id':job['id'],'data':[]}))
        self.assertEqual((await task)[0],[]); self.assertFalse(self.p.jobs)
    async def test_disconnect_and_stale_heartbeat_fail_closed(self):
        with self.assertRaises(UWError): await self.p.rpc('quotes')
        self.p.worker_ready=True; self.p.last_seen=time.monotonic()-11
        with self.assertRaises(UWError): await self.p.rpc('quotes')
    def test_rejects_delayed_crossed_stale_and_future_quotes(self):
        now=datetime.now(timezone.utc)
        row={'option_symbol':'SPXW261208C07300000','nbbo_bid':2,'nbbo_ask':2.1,'data_type':1,'last_tape_time':now.isoformat()}
        self.assertEqual(len(self.p.valid_quotes([row])),1)
        for change in ({'data_type':3},{'nbbo_bid':3},{'nbbo_ask':'NaN'},
                       {'last_tape_time':(now-timedelta(seconds=11)).isoformat()},
                       {'last_tape_time':(now+timedelta(seconds=2)).isoformat()}):
            self.assertFalse(self.p.valid_quotes([row|change]))

class FeedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self): self.f=Feed();self.f.client=Mock();self.f.ready.set()
    async def test_initial_volume_not_activity_and_disconnect_clears(self):
        sub=await self.f.subscribe('SPXW261208C07300000');rid=sub['id']; self.f.kind(rid,1)
        self.f.tick(rid,1,2);self.f.tick(rid,2,2.1);self.f.tick(rid,8,1000)
        self.assertFalse(self.f.activity)
        self.f.tick(rid,8,1003)
        self.assertEqual(self.f.activity[sub['symbol']][0][1],3)
        self.f.invalidate();self.assertFalse(self.f.activity);self.assertFalse(self.f.subs)
    async def test_size_ticks_do_not_refresh_price(self):
        sub=await self.f.subscribe('SPXW261208C07300000');rid=sub['id'];self.f.kind(rid,1)
        sub['ticks']={1:(2,time.time()-20),2:(2.1,time.time()-20)}
        self.f.tick(rid,0,10);self.f.tick(rid,3,10)
        self.assertIsNone(self.f.row(sub))
    async def test_tracking_subscriptions_not_evicted(self):
        self.f.limit=1
        await self.f.subscribe('SPXW261208C07300000',priority=True)
        with self.assertRaisesRegex(RuntimeError,'CAPACITY'): await self.f.subscribe('SPXW261208P07300000')
    async def test_missing_greeks_do_not_break_quote_feed(self):
        sub=await self.f.subscribe('SPXW261208C07300000')
        self.f.greeks(sub['id'],None,None)
        self.assertNotIn('delta',sub)
        self.f.greeks(sub['id'],.2,.4)
        self.assertEqual(sub['delta'],.4)

    async def test_delayed_price_is_never_usable(self):
        sub=await self.f.subscribe('SPXW261208C07300000');rid=sub['id']
        self.f.kind(rid,3);self.f.tick(rid,1,2);self.f.tick(rid,2,2.1)
        self.assertIsNone(self.f.row(sub))

class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_tws_mode_keeps_company_filter_and_tracking_without_uw(self):
        import os
        from unittest.mock import patch
        from automation.config import load_settings
        from automation.runtime import AutomationRuntime
        env={'MARKET_DATA_PROVIDER':'TWS','TWS_BRIDGE_TOKEN':'z'*40,'BOT_TOKEN':'test','SIGNAL_CHAT_ID':'-1001',
             'DATABASE_URL':'postgresql://unused','OWNER_USER_ID':'123','TV_WEBHOOK_SECRET':'test',
             'TRACKING_ENABLED':'true','SELECTION_ENABLED':'true','UW_WATCH_ENABLED':'true'}
        db=Mock(connect=AsyncMock(),migrate=AsyncMock())
        pub=Mock(text=AsyncMock(),text_once=AsyncMock())
        with patch.dict(os.environ,env,clear=True),patch('automation.runtime.Database',return_value=db),\
             patch('automation.runtime.Publisher',return_value=pub),patch('automation.runtime.WebhookServer.start',new=AsyncMock()),\
             patch.object(AutomationRuntime,'_leader_loop',new=AsyncMock()):
            rt=AutomationRuntime(Mock(bot=Mock()),load_settings(),Mock())
            await rt._start()
            self.assertTrue(rt.ready)
            self.assertEqual(rt.uw.source,'TWS')
            self.assertTrue(rt.settings.flags.tracking)
            self.assertFalse(rt.settings.flags.uw_watch)
            self.assertIsNotNone(rt.webhook._on_options_notice)
            self.assertIsNotNone(rt.company_tracking)
            self.assertIsNone(rt.watch)
            self.assertIsNone(rt.contract_support)
            await rt._leader_task
