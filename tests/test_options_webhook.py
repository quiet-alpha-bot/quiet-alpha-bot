"""The stocks alert webhook must never enter the SPX signal pipeline."""

import json
import unittest
from unittest.mock import AsyncMock, Mock

from automation.webhook import WebhookServer, parse_options_notice


class OptionsWebhookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Mock()
        self.db.fetchval = AsyncMock(return_value=42)
        self.on_signal = AsyncMock()
        self.on_notice = Mock()
        self.server = WebhookServer(
            db=self.db, secret="unit-test-key", path="/webhook/tradingview",
            port=0, max_body_bytes=1000, intake_enabled=True,
            on_new_signal=self.on_signal, health=lambda: {},
            on_options_notice=self.on_notice,
        )
        self.payload = {
            "secret": "unit-test-key", "ticker": "COIN", "direction": "PUT",
            "timeframe": "60", "signal_time": "2026-12-08T15:30:00Z",
            "price": 100.25, "event_type": "OPTIONS_WATCH",
        }

    def request(self, **fields):
        return Mock(read=AsyncMock(return_value=json.dumps(self.payload | fields).encode()))

    async def test_valid_notice_stays_outside_trading_pipeline(self):
        response = await self.server._handle_options_notice(self.request())
        self.assertEqual(response.status, 202)
        notice = self.on_notice.call_args.args[0]
        self.assertIn("COIN PUT", notice.message)
        self.assertIn("$100.25", notice.message)
        self.db.fetchval.assert_not_called()
        self.on_signal.assert_not_called()

    async def test_rejects_untrusted_or_misrouted_requests(self):
        for fields, status in (
            ({"secret": "incorrect"}, 401),
            ({"ticker": "SPX"}, 400),
            ({"ticker": "QQQ"}, 400),
            ({"timeframe": "5"}, 400),
            ({"price": "NaN"}, 400),
            ({"event_type": "INITIAL"}, 400),
        ):
            with self.subTest(fields=fields):
                response = await self.server._handle_options_notice(self.request(**fields))
                self.assertEqual(response.status, status)
        legacy_response = await self.server._handle_signal(self.request())
        self.assertEqual(legacy_response.status, 400)
        self.on_notice.assert_not_called()
        self.db.fetchval.assert_not_called()

    async def test_existing_spx_signal_still_schedules(self):
        response = await self.server._handle_signal(
            self.request(ticker="SPX", timeframe="5", event_type="INITIAL")
        )
        self.assertEqual(response.status, 200)
        self.on_signal.assert_awaited_once_with(42)
        self.on_notice.assert_not_called()

    def test_equivalent_timestamps_have_the_same_delivery_id(self):
        first = parse_options_notice(self.payload)
        second = parse_options_notice(self.payload | {"signal_time": "2026-12-08T10:30:00-05:00"})
        self.assertEqual(first.id, second.id)
        test = parse_options_notice(self.payload | {"event_type": "OPTIONS_WATCH_TEST"})
        self.assertNotEqual(first.id, test.id)
        self.assertIn("رسالة تجريبية", test.message)
