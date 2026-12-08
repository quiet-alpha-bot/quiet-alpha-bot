"""Wires the automation layer into the existing python-telegram-bot app.

Called from main.py only when AUTOMATION_ENABLED=true:

    setup_automation(application, renderers)

Guarantees:
* Never raises into main.py; any failure leaves the manual bot running.
* Telegram polling stays exactly as it is (run_polling in main.py).
* The webhook server, UW watch engine and tracker live in the same process,
  started from post_init and stopped from post_shutdown.
* Watch engine, tracker and sweeps run only on the instance holding the
  PostgreSQL advisory lock (no duplicates during Railway redeploys).
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from . import queries as q
from . import channel_routing as routing
from .approval import ApprovalHandler
from .radar_publication import RadarPublication
from .session_finish import SessionFinish, stopped as session_stopped, requested_channels
from .delete_trade import command as delete_trade_command
from .manual_tracking import ManualTracking
from .manual_exit import ManualExit
from .contract_support import ContractSupport
from .company_radar import CompanyRadar
from .company_tracking import CompanyTracking
from .company_reports import CompanyReports
from .opening_prayer import OpeningPrayer, enabled as prayer_enabled
from .hero import is_hero
from .weekly_messages import WeeklyMessages
from .closing_message import ClosingMessage, enabled as closing_enabled
from .autonomous import AutonomousOpportunities, SPXRadar, enabled as opportunity_enabled
from .cards import CardRenderers, Publisher
from .config import Settings, load_settings
from .db import Database, LeaderLock
from .daily_report import daily_report_text
from .report_sections import admin_report, pages, send_pages
from .weekly_report import WeeklyReport, enabled as weekly_report_enabled
from .private_continuation import PrivateContinuation
from .pipeline import SignalPipeline
from .liquidity import LiquidityService
from .radar import LiquidityRadar, radar_text
from .telegram_ui import decision_footer, usd
from .timeutil import et_date, et_datetime, to_et, utcnow
from .tracker import Tracker
from .uw_client import UWClient
from .watch_engine import WatchEngine
from .webhook import OptionsNotice, WebhookServer

logger = logging.getLogger("quiet-alpha.runtime")

LEADER_RETRY_SECONDS = 15
MAINTENANCE_SECONDS = 30
DAILY_REPORT_DELAY_MINUTES = 2


class AutomationRuntime:
    def __init__(self, application: Application, settings: Settings,
                 renderers: CardRenderers) -> None:
        self.app = application
        self.settings = settings
        self.renderers = renderers
        self.ready = False
        self.is_leader = False
        self.db: Optional[Database] = None
        self.uw: Optional[UWClient] = None
        self.publisher: Optional[Publisher] = None
        self.pipeline: Optional[SignalPipeline] = None
        self.tracker: Optional[Tracker] = None
        self.watch: Optional[WatchEngine] = None
        self.liquidity = None
        self.radar = None
        self.contract_support = None
        self.company_radar = None
        self.company_tracking = None
        self.company_reports = None
        self.spx_radar = None
        self.opportunities = None
        self.webhook: Optional[WebhookServer] = None
        self.approval = ApprovalHandler(self)
        self.radar_publication = RadarPublication(self)
        self.session_finish = SessionFinish(self)
        self.manual = ManualTracking(self)
        self.manual_exit = ManualExit(self)
        self.opening_prayer = OpeningPrayer(self)
        self.closing_message = ClosingMessage(self)
        self.weekly_messages = WeeklyMessages(self)
        self.weekly_report = WeeklyReport(self)
        self.private_continuation = PrivateContinuation(self)
        self._tasks: set[asyncio.Task] = set()
        self._leader_children: list[asyncio.Task] = []
        self._leader_task: Optional[asyncio.Task] = None
        self._lock: Optional[LeaderLock] = None
        self.disabled: list[str] = []

    # -----------------------------------------------------
    # Startup / shutdown (never raise)
    # -----------------------------------------------------
    async def start(self, _app: Application) -> None:
        try:
            await self._start()
        except Exception:
            logger.exception("Automation failed to start — manual bot continues")
            self.ready = False

    async def _start(self) -> None:
        s = self.settings
        problems = s.problems()
        for problem in problems:
            logger.warning("Automation config: %s", problem)

        if not (s.bot_token and s.signal_chat_id and s.database_url):
            logger.error("Automation disabled: core configuration missing")
            return

        self.db = Database(s.database_url)
        await self.db.connect()
        await self.db.migrate()

        self.publisher = Publisher(self.app.bot, s.signal_chat_id, self.db)

        # Effective flags: a component whose requirements are missing is
        # switched off (fail closed) instead of half-running.
        off: dict[str, bool] = {}
        tws_mode = os.getenv("MARKET_DATA_PROVIDER", "UW").upper() == "TWS"
        if tws_mode:
            for name in ("uw_watch", "uw_watch_notify", "flow_selection"):
                if hasattr(s.flags, name): off[name] = False
        if not s.uw_api_key and not tws_mode:
            for name in ("uw_watch", "selection", "tracking", "liquidity_radar", "flow_selection"):
                if getattr(s.flags, name):
                    off[name] = False
                    self.disabled.append(f"{name}: UW_API_KEY missing")
        if s.flags.proposals and s.owner_user_id is None:
            off["proposals"] = False
            self.disabled.append("proposals: OWNER_USER_ID missing/invalid")
        if s.flags.tv_intake and not s.tv_webhook_secret:
            off["tv_intake"] = False
            self.disabled.append("tv_intake: TV_WEBHOOK_SECRET missing")
        if off:
            s = replace(s, flags=replace(s.flags, **off))
            self.settings = s

        if tws_mode:
            from .tws_provider import TWSProvider
            self.uw = TWSProvider(s.uw)
            await self.uw.start()
        elif s.uw_api_key:
            self.uw = UWClient(s.uw_api_key, s.uw)
            await self.uw.start()

        if self.uw is not None:
            self.company_tracking = CompanyTracking(s,self.db,self.app.bot,self.uw)
            self.company_reports = CompanyReports(self.company_tracking)
            if tws_mode:
                from .tws_radar import TWSActivity
                self.liquidity = TWSActivity(self.uw)
                self.radar = LiquidityRadar(s,self.db,self.publisher,self.liquidity)
            else:
                self.liquidity = LiquidityService(self.uw,s.selection.flow_max_pages)
                self.radar = LiquidityRadar(s,self.db,self.publisher,self.liquidity)
                self.contract_support = ContractSupport(s,self.db,self.publisher,self.liquidity)
                self.company_radar = CompanyRadar(s,self.db,self.publisher,self.uw)
                self.company_radar.company_tracking = self.company_tracking
        self.pipeline = SignalPipeline(s,self.db,self.uw,self.publisher,None if tws_mode else self.liquidity)
        if self.uw is not None and not tws_mode:
            self.spx_radar = SPXRadar(s,self.db,self.publisher,self.uw)
            self.opportunities = AutonomousOpportunities(s,self.db,self.uw,self.liquidity,
                                                         self.pipeline,self._schedule_signal)
            self.pipeline.autonomous = self.opportunities
            self.watch = WatchEngine(s,self.db,self.uw,self.publisher)
        self.tracker = Tracker(s,self.db,self.uw,self.publisher,self.renderers)

        options_callback = None
        if s.owner_user_id is not None and s.owner_user_id > 0:
            options_publisher = Publisher(self.app.bot, str(s.owner_user_id), self.db)

            def schedule_options_notice(notice: OptionsNotice) -> None:
                self._spawn(
                    options_publisher.text_once("options_alert", notice.id, "OPTIONS_ALERT", notice.message),
                    f"qa-options-alert-{notice.id}",
                )

            options_callback = schedule_options_notice

        self.webhook = WebhookServer(
            db=self.db,
            secret=s.tv_webhook_secret,
            path=s.webhook_path,
            port=s.port,
            max_body_bytes=s.webhook_max_body_bytes,
            intake_enabled=s.flags.tv_intake,
            on_new_signal=self._schedule_signal,
            health=self.health,
            on_options_notice=options_callback,
        )
        self.webhook.market_data = self.uw if tws_mode else None
        await self.webhook.start()

        self.ready = True
        self._leader_task = asyncio.create_task(self._leader_loop(), name="qa-leader")
        logger.info("Automation started: %s", self.flag_summary())
        await self.publisher.text(
            "🟢 <b>QUIET ALPHA Automation</b> بدأ\n"
            f"<code>{self.flag_summary()}</code>"
            + ("\n⚠️ " + "\n⚠️ ".join(self.disabled) if self.disabled else "")
        )

    async def stop(self, _app: Application) -> None:
        try:
            for task in list(self._leader_children) + list(self._tasks):
                task.cancel()
            if self._leader_task is not None:
                self._leader_task.cancel()
            await asyncio.gather(
                *self._leader_children, *self._tasks,
                *([self._leader_task] if self._leader_task else []),
                return_exceptions=True,
            )
            if self.webhook is not None:
                await self.webhook.stop()
            if self._lock is not None:
                await self._lock.release()
            if self.uw is not None:
                await self.uw.close()
            if self.db is not None:
                await self.db.close()
        except Exception:
            logger.exception("Automation shutdown error")

    # -----------------------------------------------------
    def flag_summary(self) -> str:
        f = self.settings.flags
        names = [name for name, on in vars(f).items() if on]
        return "flags=" + (",".join(names) if names else "none")

    def health(self) -> dict:
        return {
            "automation_ready": self.ready,
            "leader": self.is_leader,
            "flags": {k: v for k, v in vars(self.settings.flags).items()},
            "market_data": self.uw.health() if getattr(self.uw, "source", None) == "TWS" else {"source":"UW"},
        }

    def _spawn(self, coro, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _schedule_signal(self, signal_db_id: int) -> None:
        if self.pipeline is not None:
            self._spawn(self.pipeline.process(signal_db_id), f"qa-signal-{signal_db_id}")

    # -----------------------------------------------------
    # Leader election + leader-only loops
    # -----------------------------------------------------
    async def _leader_loop(self) -> None:
        assert self.settings.database_url
        self._lock = LeaderLock(self.settings.database_url)
        while True:
            try:
                acquired = await self._lock.try_acquire()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("Leader lock unavailable: %s", type(error).__name__)
                acquired = False

            if not acquired:
                self.is_leader = False
                await asyncio.sleep(LEADER_RETRY_SECONDS)
                continue

            self.is_leader = True
            logger.info("This instance is the automation leader")
            self._leader_children = [
                asyncio.create_task(self._maintenance_loop(), name="qa-maintenance")
            ]
            self._leader_children.append(asyncio.create_task(self.weekly_messages.run(), name="qa-weekly-messages"))
            self._leader_children.append(asyncio.create_task(self.weekly_report.run(), name="qa-weekly-report"))
            if self.uw is not None:
                self._leader_children.append(asyncio.create_task(self.private_continuation.run(), name="qa-private-continuation"))
            if closing_enabled():
                self._leader_children.append(asyncio.create_task(self.closing_message.run(), name="qa-closing-message"))
            if prayer_enabled():
                self._leader_children.append(asyncio.create_task(self.opening_prayer.run(), name="qa-opening-prayer"))
            f = self.settings.flags
            if f.liquidity_radar and self.radar is not None:
                self._leader_children.append(asyncio.create_task(self.radar.run(), name="qa-radar"))
            if f.liquidity_radar and self.company_radar is not None:
                self._leader_children.append(asyncio.create_task(self.company_radar.run(), name="qa-company-radar"))
            if f.tracking and self.company_tracking is not None:
                self._leader_children.append(asyncio.create_task(self.company_tracking.run(), name="qa-company-tracking"))
                self._leader_children.append(asyncio.create_task(self.company_reports.run(), name="qa-company-reports"))
            if opportunity_enabled('SPX_RADAR') and self.spx_radar is not None:
                self._leader_children.append(asyncio.create_task(self.spx_radar.run(), name="qa-spx-unusual"))
            if self.opportunities is not None and (opportunity_enabled('REENTRY') or opportunity_enabled('SPX_RADAR')):
                self._leader_children.append(asyncio.create_task(self.opportunities.run(), name="qa-opportunities"))
            if f.tracking and self.contract_support is not None:
                self._leader_children.append(asyncio.create_task(self.contract_support.run(), name="qa-contract-support"))
            if f.uw_watch and self.watch is not None:
                self._leader_children.append(
                    asyncio.create_task(self.watch.run(), name="qa-watch")
                )
            if f.tracking or f.proposals:
                self._leader_children.append(
                    asyncio.create_task(self.tracker.run(), name="qa-tracker")
                )
            try:
                while await self._lock.still_held():
                    await asyncio.sleep(LEADER_RETRY_SECONDS)
            finally:
                for task in self._leader_children:
                    task.cancel()
                await asyncio.gather(*self._leader_children, return_exceptions=True)
                self._leader_children = []
                self.is_leader = False
            logger.warning("Leader lock lost; retrying")

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                await self._maintenance()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Maintenance tick failed")
            await asyncio.sleep(MAINTENANCE_SECONDS)

    async def _maintenance(self) -> None:
        db = self.db
        assert db is not None and self.publisher is not None
        # Signals stored but never processed (e.g. crash right after insert).
        for row in await db.fetch(q.UNPROCESSED_SIGNALS, 20.0):
            await self._schedule_signal(row["id"])
        await db.fetch(q.FAIL_STALE_PROCESSING, 600.0)
        await db.fetch(q.RECOVER_STUCK_APPROVING, 120.0)
        # Expired proposals: remove buttons.
        for proposal in await db.fetch(q.EXPIRE_PROPOSALS):
            if proposal["classification"] == "MANUAL":
                # Private previews expire silently; never leak them to the channel.
                continue
            for message_id in (proposal["message_id"], proposal["reconfirm_message_id"]):
                if message_id:
                    try:
                        await self.app.bot.edit_message_reply_markup(
                            chat_id=self.settings.signal_chat_id,
                            message_id=message_id,
                            reply_markup=None,
                        )
                    except Exception:
                        pass
            await self.publisher.text(f"⌛ Proposal #{proposal['id']} EXPIRED")
        for trade in await db.fetch(q.PENDING_OWNER_EXITS):
            await self.tracker.send_public_exit(trade)
            if self.settings.flags.highest_card:
                await self.tracker.send_highest_card(trade)
        for trade in await db.fetch("""SELECT t.* FROM trades t WHERE t.status='CLOSED'
            AND t.approval_quote->>'trade_mode'='HERO_OR_ZERO'
            AND t.close_reason IS DISTINCT FROM 'OWNER_DELETED'
            AND (NOT EXISTS (SELECT 1 FROM events e WHERE e.entity_type='trade' AND e.entity_id=t.id
                AND e.event_type='HIGHEST_CARD' AND e.status='SENT')
            OR (t.publication_chat_id='both' AND NOT EXISTS (SELECT 1 FROM events e
                WHERE e.entity_type='trade' AND e.entity_id=t.id
                AND e.event_type='HIGHEST_CARD_PRIVATE' AND e.status='SENT')))
            ORDER BY t.closed_at LIMIT 50"""):
            await self.tracker.send_highest_card(trade)
        # Retry definite closing-card failures even after the trade leaves TRACKING.
        for trade in await db.fetch(routing.PENDING_CLOSE_PUBLICATIONS):
            reason = trade['close_reason']
            if reason == 'BREAKEVEN_EXIT':
                await self.tracker.send_breakeven_exit(trade)
            elif reason in ('STOP_LOSS_30','STOP_LOSS_35','STOP_LOSS_50'):
                if self.settings.flags.stop_loss_card:
                    await self.tracker.send_stop_loss_card(trade)
            else:
                await self.tracker.send_public_exit(trade)
            if reason != 'BREAKEVEN_EXIT' and self.settings.flags.highest_card:
                await self.tracker.send_highest_card(trade)

        await self._send_daily_report_if_due()

    async def _send_daily_report_if_due(self) -> None:
        """Send one report after all of today's trades have closed."""
        assert self.db is not None and self.publisher is not None
        await self.session_finish.tick()
        now = utcnow()
        local = to_et(now)
        if local.weekday() >= 5:
            return
        day = et_date(now)
        report_at = et_datetime(day, self.settings.market.close_et) + timedelta(
            minutes=DAILY_REPORT_DELAY_MINUTES
        )
        if now < report_at:
            return
        trades = await self.db.fetch(q.DAILY_TRADES, day)
        if not trades and not (day.weekday()==4 and weekly_report_enabled() and routing.enabled()):
            return
        # Each channel closes its own report independently of other channels.
        finished = await requested_channels(self.db, day)
        groups = routing.report_groups(trades)
        if day.weekday()==4 and weekly_report_enabled() and routing.enabled():
            groups.setdefault(routing.PRIVATE_CHAT, [])
            groups.setdefault(routing.PUBLIC_CHAT, [])
        for chat_id, group in groups.items():
            if chat_id in finished:continue
            if any(t['status'] == 'TRACKING' for t in group):
                continue
            from .channel_wrapup import send as send_wrapup
            ids={t['id'] for t in group}
            await send_wrapup(self,day,chat_id,group,[t for t in trades if t['id'] in ids])
        if any(trade['status'] == 'TRACKING' for trade in trades):
            return
        text = admin_report(trades, day, self.settings.tracking.success_premium_gain)
        await send_pages(self, "daily", int(day.strftime("%Y%m%d")),
                         "DAILY_REPORT", text)

    # -----------------------------------------------------
    # Owner-only automation commands
    # -----------------------------------------------------
    def _is_owner(self, update: Update) -> bool:
        owner = self.settings.owner_user_id
        user = update.effective_user
        return owner is not None and user is not None and user.id == owner

    async def _guard(self, update: Update) -> bool:
        if update.message is None:
            return False
        if not self._is_owner(update):
            logger.warning(
                "Unauthorized automation command from user %s",
                getattr(update.effective_user, "id", None),
            )
            await update.message.reply_text("⛔ غير مصرح.")
            return False
        if not self.ready:
            await update.message.reply_text("⚠️ الأتمتة غير جاهزة. راجعي السجل.")
            return False
        return True

    async def cmd_continue_recovery(self, update, context):
        from .recovery import continue_command
        await continue_command(self, update, context)

    async def cmd_radar_stop(self, update, context):
        from .radar_session import stop_command
        await stop_command(self, update, context)

    async def radar_session_callback(self, update, context):
        from .radar_session import callback
        await callback(self, update, context)

    async def cmd_prayer_retry(self, update, context):
        from .prayer_retry import command
        await command(self, update, context)

    async def prayer_retry_callback(self, update, context):
        from .prayer_retry import callback
        await callback(self, update, context)

    async def cmd_execution_exit(self, update, context):
        from .execution_exit import command
        await command(self, update, context)

    async def execution_exit_callback(self, update, context):
        from .execution_exit import callback
        await callback(self, update, context)

    async def cmd_resume_execution(self, update, context):
        from .execution_control import command
        await command(self, update, context, False)

    async def delete_callback(self, update, context):
        from .delete_trade import callback
        await callback(self, update, context)

    async def cmd_delete(self, update, context):
        await delete_trade_command(self, update, context)

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        trades = await self.db.fetch(q.TRACKING_TRADES)
        last_obs = await self.db.fetchval(q.LAST_GOOD_OBSERVATION)
        lines = [
            "🦋 <b>QUIET ALPHA — Automation Status</b>",
            f"Leader: {'yes' if self.is_leader else 'no'}",
            self.flag_summary(),
            f"Tracking trades: {len(trades)}",
            f"Last UW watch observation: {last_obs.isoformat() if last_obs else '—'}",
        ]
        lines.append(f"Tracking cadence: target {self.settings.tracking.poll_seconds}s · live message {self.settings.tracking.message_refresh_seconds}s")
        cycle = getattr(self.tracker, 'last_cycle_seconds', None)
        if cycle is not None:
            lines.append(f"Last tracking cycle: {cycle:.2f}s")
        lines.append('Automatic entries: '+('paused for today' if await session_stopped(self.db) else 'enabled'))
        lines.append('Channels: '+('enabled · public/private/both selection' if routing.enabled() else 'admin only for new trades'))
        lines.append(f"Approval price tolerance: ${self.settings.approval.confirmation_tolerance_abs} · configured price range enforced")
        if self.uw is not None:
            lines.append(
                f"{getattr(self.uw, 'source', 'UW')} requests (this process): {self.uw.request_count} · "
                f"429: {self.uw.rate_limited_count} · errors: {self.uw.error_count}"
            )
            if self.uw.last_rate:
                lines.append("UW headers: " + ", ".join(
                    f"{k.replace('x-uw-', '')}={v}" for k, v in self.uw.last_rate.items()
                ))
        if getattr(self.uw, "source", None) == "TWS":
            state=self.uw.health()
            lines.append("TWS bridge: "+("connected" if state["tws_connected"] else "OFFLINE — quotes unavailable"))
            lines.append("SPX radar: bounded activity estimates · UW flow scanners paused")
        if self.tracker and self.tracker.last_error:
            lines.append(f"Tracker last error: {self.tracker.last_error}")
        if self.liquidity and self.liquidity.last_error:
            lines.append(f"Liquidity data: {self.liquidity.last_error}")
        if self.radar and self.radar.last_error:
            lines.append(f"Radar data: {self.radar.last_error}")
        if self.watch and self.watch.last_error:
            lines.append(f"Watch last error: {self.watch.last_error}")
        if self.contract_support is not None and self.settings.flags.tracking:
            lines.append("Contract support: enabled · once after success · checks every 60s")
            if self.contract_support.last_error:
                lines.append(f"Contract support data: {self.contract_support.last_error}")
        lines.append(f"Opening prayer: {'enabled' if prayer_enabled() else 'disabled'} · 15m before NY open (16:15 summer / 17:15 winter Riyadh) · approval stays available")
        lines.append('Daily report: market close + 2m · waits for closed trades')
        lines.append("Stop loss: public 50% · private 35% · independent channels · Hero excluded")
        lines.append("Recovery: drawdown >=25% then entry + $0.10 alert · return protection after rising above · /C owner private override")
        lines.append(f"Successful trade protection: entry - ${self.settings.tracking.protected_stop_buffer*100}/contract")
        lines.append("Open positions limit: 10 per direction per channel")
        from .execution_control import GET as GET_EXECUTION_CONTROL
        execution=await self.db.fetchrow(GET_EXECUTION_CONTROL)
        lines.append('Execution intake (simulation): '+('paused' if not execution or execution['paused'] else 'enabled')+' · private source · /P pause · /R resume')
        lines.append("Private continuation: disabled · existing trades continue")
        lines.append("Weekly report: Friday · public/private · daily → weekly → weekly closing")
        lines.append("Closing message: automatic · after daily/weekly reports")
        lines.append('Hero or Zero: /H · no stops · tracks until expiry session close')
        lines.append("Weekly messages: Monday 12:00 Riyadh · welcome then instructions · owner approval stays available")
        if self.weekly_messages.last_error:
            lines.append(f"Weekly messages data: {self.weekly_messages.last_error}")
        if self.closing_message.last_error:
            lines.append(f"Closing message data: {self.closing_message.last_error}")
        if self.opening_prayer.last_error:
            lines.append(f"Opening prayer data: {self.opening_prayer.last_error}")
        if self.opportunities is not None:
            lines.append(f"Reentry watch: {'enabled' if opportunity_enabled('REENTRY') else 'disabled'} · previous entry + configured tolerance · private only · approval required")
            lines.append(f"SPX unusual radar: {'enabled' if opportunity_enabled('SPX_RADAR') else 'disabled'} · 0DTE · $1M / 5m · >=3x · approval required")
            if self.opportunities.last_error:
                lines.append(f"Opportunity data: {self.opportunities.last_error}")
            if opportunity_enabled('SPX_RADAR') and self.spx_radar is not None:
                lines.append(f"SPX radar check: {self.spx_radar.last_check_at or 'waiting'} · checked {self.spx_radar.scanned} · insufficient history {self.spx_radar.insufficient_history}")
                if self.spx_radar.last_error:
                    lines.append(f"SPX radar data: {self.spx_radar.last_error}")
        if self.company_tracking is not None:
            lines.append("Company channel: -1004471084642 · automatic · text only · no admin copies")
            lines.append("Company tracking: Ask entry / Bid updates · stop 50% even after target · expiry close · no recovery protection")
            lines.append("Company reports: daily + Friday weekly · open positions carry forward")
            company_open=await self.db.fetchval("SELECT count(*) FROM company_positions WHERE status='OPEN'")
            company_pending=await self.db.fetchval("SELECT count(*) FROM company_positions WHERE status='PENDING'")
            lines.append(f"Company positions: open {company_open} · pending publication {company_pending}")
            if self.company_tracking.last_error:
                lines.append(f"Company tracking last error: {self.company_tracking.last_error}")
        if self.company_radar is not None and self.settings.flags.liquidity_radar:
            monitor = self.company_radar
            lines.append("Company radar: enabled · 10 stocks · all expiries · $1M / 5m · activity >=3x")
            lines.append(f"Company radar check: {monitor.last_check_at or 'waiting for session'} · checked {monitor.scanned} · insufficient history {monitor.insufficient_history}")
            if monitor.last_error:
                lines.append(f"Company radar data: {monitor.last_error}")
        for warning in self.disabled:
            lines.append(f"⚠️ {warning}")
        for t in trades[:10]:
            lines.append(
                f"#{t['id']} {t['option_symbol']} entry {usd(t['approved_entry'])} "
                f"bid {usd(t['current_bid'])} high {usd(t['highest_bid'])}"
            )
        await update.message.reply_html("\n".join(lines))

    async def cmd_close(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        if len(context.args) != 1 or not context.args[0].isdigit():
            await update.message.reply_text("الاستخدام: /qa_close <trade_id>")
            return
        try:
            closed = await self.tracker.close(int(context.args[0]), "MANUAL_CLOSE")
        except ValueError as error:
            await update.message.reply_text(str(error))
            return
        await update.message.reply_text(
            "✅ تم إغلاق المتابعة." if closed else "لا توجد صفقة TRACKING بهذا الرقم."
        )

    async def cmd_channels(self, update, context):
        if not await self._guard(update):
            return
        lines = ['🦋 QUIET ALPHA — قنوات النشر']
        for chat in (routing.PUBLIC_CHAT,routing.PRIVATE_CHAT):
            try:
                await routing.check_permission(self.app.bot,chat,self.settings.signal_chat_id)
                lines.append(f'✅ {routing.channel_name(chat)}: البوت يملك صلاحية النشر')
            except Exception:
                lines.append(f'❌ {routing.channel_name(chat)}: تعذر التحقق من صلاحية النشر')
        lines.append('اختيار القنوات: '+('مفعّل' if routing.enabled() else 'غير مفعّل'))
        await update.message.reply_text('\n'.join(lines))

    async def cmd_daily(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Owner-only preview; does not consume the automatic daily report."""
        if not await self._guard(update):
            return
        day = et_date(utcnow())
        if len(context.args) > 1:
            await update.message.reply_text("الاستخدام: /qa_daily أو /qa_daily yesterday أو /qa_daily YYYY-MM-DD")
            return
        if context.args:
            requested = context.args[0].strip().lower()
            if requested in ("yesterday", "أمس", "امس"):
                day -= timedelta(days=1)
            else:
                try:
                    day = date.fromisoformat(requested)
                except ValueError:
                    await update.message.reply_text("التاريخ بصيغة YYYY-MM-DD، أو اكتبي /qa_daily yesterday")
                    return
        trades = await self.db.fetch(q.DAILY_TRADES, day)
        if not trades:
            await update.message.reply_text(f"لا توجد صفقات مسجلة بتاريخ {day.isoformat()} حسب توقيت سوق نيويورك.")
            return
        text = admin_report(trades, day, self.settings.tracking.success_premium_gain, preview=True)
        for part in pages(text):
            await update.message.reply_html(part)

    async def cmd_liquidity_check(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        if self.uw is None:
            await update.message.reply_text("UW غير متصل.")
            return
        from .uw_client import UWError
        try:
            response = await self.uw.get("/api/option-trades", {
                "ticker_symbol": "SPX", "min_dte": 0, "max_dte": 0, "limit": 1,
            })
        except UWError as error:
            await update.message.reply_text(
                f"تعذر التحقق من بيانات التدفقات: {error.kind}. "
                "لا يُفعّل اختيار السيولة قبل التأكد من صلاحية هذا المصدر في اشتراك UW."
            )
            return
        await update.message.reply_text(
            "✅ مصدر التدفقات متاح للاشتراك. "
            "يظل فحص اكتمال وحداثة البيانات مطلوبًا أثناء الجلسة."
        )

    async def cmd_radar(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        if self.liquidity is None:
            await update.message.reply_text("بيانات UW غير متاحة.")
            return
        now = utcnow()
        from .timeutil import within_session
        if to_et(now).weekday() >= 5 or not within_session(now, self.settings.market.open_et, self.settings.market.close_et):
            await update.message.reply_text("المعاينة الحية متاحة أثناء جلسة السوق فقط؛ لا نعرض جلسة قديمة كقراءة اليوم.")
            return
        task = getattr(self, "_radar_preview_task", None)
        if task is not None and not task.done():
            await update.message.reply_text("فحص الرادار جارٍ؛ سأرسل النتيجة عند اكتماله.")
            return
        await update.message.reply_text("جاري فحص الرادار؛ بقية الأوامر متاحة أثناء الفحص.")
        self._radar_preview_task = self._spawn(self._radar_preview(update), "qa-radar-preview")

    async def _radar_preview(self, update):
        try:
            now = utcnow()
            opened = et_datetime(et_date(now), self.settings.market.open_et)
            end = now.replace(second=0, microsecond=0)
            start = max(opened, end - timedelta(hours=1))
            snapshot = await asyncio.wait_for(self.liquidity.radar_snapshot(start, end), timeout=90)
            observed_at = utcnow()
            if not snapshot.fresh(observed_at, max_age=180):
                await update.message.reply_text("بانتظار تدفقات مكتملة وحديثة. " + (snapshot.reason or "NO_FRESH_DATA"))
                return
            await update.message.reply_html(radar_text(snapshot, observed_at, start == opened))
        except asyncio.TimeoutError:
            try:
                await update.message.reply_text("تأخر مصدر بيانات الرادار. انتهى هذا الفحص؛ يمكن إعادة طلبه، وبقية الأوامر تعمل.")
            except Exception:
                logger.warning("Could not deliver radar preview timeout")
        except Exception:
            logger.exception("Radar preview failed")
            try:
                await update.message.reply_text("تعذر إكمال فحص الرادار الآن؛ يمكنك إعادة طلبه لاحقًا.")
            except Exception:
                logger.warning("Could not deliver radar preview error")

    async def cmd_highest(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        if not self.settings.flags.highest_card:
            await update.message.reply_text("HIGHEST_CARD_ENABLED غير مفعّل.")
            return
        if len(context.args) != 1 or not context.args[0].isdigit():
            await update.message.reply_text("الاستخدام: /qa_highest <trade_id>")
            return
        trade = await self.db.fetchrow(q.GET_TRADE, int(context.args[0]))
        if trade is None:
            await update.message.reply_text("لا توجد صفقة بهذا الرقم.")
            return
        sent = await self.tracker.send_highest_card(trade)
        if sent:
            await update.message.reply_text("✅ أُرسلت بطاقة Highest Price إلى القناة.")
        else:
            await update.message.reply_text(
                "لم تُرسل: إما أُرسلت سابقًا، أو الصفقة لم تحقق +$50، "
                "أو أعلى Observed Bid ليس أعلى من الدخول."
            )


    async def cmd_reconcile(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._guard(update):
            return
        args = context.args or []
        if len(args) != 2 or not args[0].isdigit() or args[1] not in ("sent", "resend"):
            await update.message.reply_text(
                "الاستخدام: /qa_reconcile <event_id> sent|resend"
            )
            return
        row = await self.tracker.reconcile_event(int(args[0]), args[1])
        if row is None:
            await update.message.reply_text(
                "لا يوجد حدث بهذا الرقم بحالة NEEDS_RECONCILIATION."
            )
            return
        await update.message.reply_text(
            f"✅ Event #{row['id']} → {row['status']}"
            + (" (سيُعاد إرساله في الـPoll التالي)" if row["status"] == "FAILED" else "")
        )


def setup_automation(application: Application, renderers: CardRenderers) -> Optional[AutomationRuntime]:
    """Register automation hooks/handlers. Never raises."""
    try:
        settings = load_settings()
    except Exception:
        logger.exception("Automation settings invalid — manual bot only")
        return None

    runtime = AutomationRuntime(application, settings, renderers)

    previous_init = application.post_init
    previous_shutdown = application.post_shutdown

    async def post_init(app: Application) -> None:
        if previous_init is not None:
            await previous_init(app)
        await runtime.start(app)

    async def post_shutdown(app: Application) -> None:
        await runtime.stop(app)
        if previous_shutdown is not None:
            await previous_shutdown(app)

    application.post_init = post_init
    application.post_shutdown = post_shutdown

    application.add_handler(
        CallbackQueryHandler(runtime.approval.on_callback, pattern=r"^qa:")
    )
    application.add_handler(CallbackQueryHandler(runtime.radar_publication.callback, pattern=r"^qar:"))
    application.add_handler(CallbackQueryHandler(runtime.opening_prayer.callback, pattern=r"^qad:"))
    application.add_handler(CallbackQueryHandler(runtime.weekly_messages.callback, pattern=r"^qaw:"))
    application.add_handler(CallbackQueryHandler(runtime.closing_message.callback, pattern=r"^qac:"))
    application.add_handler(CommandHandler(["h", "H"], runtime.manual.hero_command))
    application.add_handler(CommandHandler("qa_track", runtime.manual.command))
    application.add_handler(CommandHandler(["qa_exit", "e", "E"], runtime.manual_exit.command))
    application.add_handler(CallbackQueryHandler(runtime.manual.callback, pattern=r"^qam:"))
    application.add_handler(CommandHandler(["d", "D"], runtime.cmd_delete))
    application.add_handler(CallbackQueryHandler(runtime.delete_callback, pattern=r"^qdel:"))
    application.add_handler(CommandHandler("r", runtime.cmd_resume_execution))
    application.add_handler(CommandHandler("x", runtime.cmd_execution_exit))
    application.add_handler(CallbackQueryHandler(runtime.execution_exit_callback, pattern=r"^qex:"))
    application.add_handler(CommandHandler("qa_prayer_retry", runtime.cmd_prayer_retry))
    application.add_handler(CallbackQueryHandler(runtime.prayer_retry_callback,pattern=r"^qpr:"))
    application.add_handler(CommandHandler("finish", runtime.session_finish.command))
    application.add_handler(CallbackQueryHandler(runtime.session_finish.callback, pattern=r"^qaf:"))
    application.add_handler(CommandHandler("c", runtime.cmd_continue_recovery))
    application.add_handler(CommandHandler("rs", runtime.cmd_radar_stop))
    application.add_handler(CallbackQueryHandler(runtime.radar_session_callback, pattern=r"^qrs:"))
    application.add_handler(CommandHandler("qa_status", runtime.cmd_status))
    application.add_handler(CommandHandler("qa_channels", runtime.cmd_channels))
    application.add_handler(CommandHandler("qa_close", runtime.cmd_close))
    application.add_handler(CommandHandler("qa_daily", runtime.cmd_daily))
    application.add_handler(CommandHandler("qa_radar", runtime.cmd_radar))
    application.add_handler(CommandHandler("qa_liquidity_check", runtime.cmd_liquidity_check))
    application.add_handler(CommandHandler("qa_highest", runtime.cmd_highest))
    application.add_handler(CommandHandler("qa_reconcile", runtime.cmd_reconcile))
    application.bot_data["quiet_alpha_runtime"] = runtime
    logger.info("Automation hooks registered")
    return runtime


__all__ = ["setup_automation", "AutomationRuntime", "Decimal", "decision_footer", "utcnow"]
