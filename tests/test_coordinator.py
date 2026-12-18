import asyncio
import unittest

from tests.support import load_modules


class CoordinatorAndSenderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        loaded = load_modules(
            [
                "CloudGameUID/utils/sender.py",
                "CloudGameUID/cloudgameuid_core/coordinator.py",
                "CloudGameUID/cloudgameuid_core/registry.py",
            ]
        )
        self.sender_mod = loaded["CloudGameUID/utils/sender.py"]
        self.coord_mod = loaded["CloudGameUID/cloudgameuid_core/coordinator.py"]
        self.reg_mod = loaded["CloudGameUID/cloudgameuid_core/registry.py"]

    async def test_send_at_user_in_group_vs_direct(self):
        group_msgs = []
        direct_msgs = []

        async def _send_g(p):
            group_msgs.append(p)

        async def _send_d(p):
            direct_msgs.append(p)

        g_sender = self.sender_mod.SessionSender(_send_g, user_id="10086", is_group=True)
        d_sender = self.sender_mod.SessionSender(_send_d, user_id="10086", is_group=False)

        await self.sender_mod.send_at_user(g_sender, "10086", "每日完成")
        await self.sender_mod.send_at_user(d_sender, "10086", "每日完成")

        self.assertEqual(
            group_msgs[0],
            [{"type": "at", "data": "10086"}, {"type": "text", "data": "\n每日完成"}],
        )
        self.assertEqual(direct_msgs[0], "每日完成")

    async def test_cross_game_shared_fifo_queue(self):
        coord = self.coord_mod.CloudTaskCoordinator()
        events = []
        release_sra = asyncio.Event()
        sra_msgs = []
        okww_msgs = []

        async def sra_send(p):
            sra_msgs.append(p)

        async def okww_send(p):
            okww_msgs.append(p)

        async def exec_sra(ctx):
            events.append("sra_start")
            await ctx.report_started("SRA已启动")
            await release_sra.wait()
            events.append("sra_end")

        async def exec_okww(ctx):
            events.append("okww_start")
            self.assertTrue(ctx.was_queued)
            await ctx.report_started("OKWW开始执行")
            events.append("okww_end")

        sra_entry = self.coord_mod.CloudTaskEntry(
            game_id="sra",
            game_label="星铁 SRA",
            session_type="task",
            session_label="每日任务",
            user_id="10001",
            alias="大号",
            account_key="sra_10001_main",
            execute=exec_sra,
            send=sra_send,
        )
        okww_entry = self.coord_mod.CloudTaskEntry(
            game_id="okww",
            game_label="鸣潮 OK-WW",
            session_type="task",
            session_label="每日任务",
            user_id="10002",
            alias="鸣潮号",
            account_key="okww_10002_main",
            execute=exec_okww,
            send=okww_send,
        )

        r1 = await coord.enqueue(sra_entry)
        self.assertTrue(r1.accepted)
        self.assertEqual(r1.status, "started")
        self.assertEqual(r1.reply, "SRA已启动")

        # While SRA is still running, OK-WW MUST queue and wait
        r2 = await coord.enqueue(okww_entry)
        self.assertTrue(r2.accepted)
        self.assertEqual(r2.status, "queued")
        self.assertEqual(r2.position, 1)
        self.assertIn("星铁 SRA", r2.reply)
        self.assertEqual(events, ["sra_start"])

        # Duplicate enqueue of same OK-WW account is rejected
        dup = self.coord_mod.CloudTaskEntry(
            game_id="okww",
            game_label="鸣潮 OK-WW",
            session_type="task",
            session_label="每日任务",
            user_id="10002",
            alias="鸣潮号",
            account_key="okww_10002_main",
            execute=exec_okww,
            send=okww_send,
        )
        r_dup = await coord.enqueue(dup)
        self.assertFalse(r_dup.accepted)
        self.assertEqual(r_dup.status, "already_queued")

        # Release SRA -> OK-WW automatically runs next
        release_sra.set()
        await asyncio.wait_for(okww_entry.done_event.wait(), timeout=2.0)
        self.assertEqual(events, ["sra_start", "sra_end", "okww_start", "okww_end"])
        # Queued task start is pushed with an @mention of the owning user (group chat).
        self.assertIn(
            [{"type": "at", "data": "10002"}, {"type": "text", "data": "\nOKWW开始执行"}],
            okww_msgs,
        )
        self.assertIsNone(coord.active_entry)
        self.assertEqual(coord.pending_entries, [])

    async def test_owner_can_force_interrupt_any_game_and_advance_queue(self):
        coord = self.coord_mod.CloudTaskCoordinator()
        aborted = []
        sra_user_msgs = []
        okww_started = asyncio.Event()

        async def sra_send(p):
            sra_user_msgs.append(p)

        async def exec_sra(ctx):
            async def _abort(reason):
                aborted.append(reason)
                return "已退出游戏"

            ctx.set_abort(_abort)
            await ctx.report_started("SRA运行中")
            await ctx.cancel_event.wait()

        async def exec_okww(ctx):
            await ctx.report_started("OKWW启动")
            okww_started.set()

        e1 = self.coord_mod.CloudTaskEntry(
            game_id="sra",
            game_label="星铁 SRA",
            session_type="task",
            session_label="每日任务",
            user_id="10001",
            alias="星铁大号",
            account_key="sra_1",
            execute=exec_sra,
            send=self.sender_mod.SessionSender(sra_send, user_id="10001", is_group=True),
        )
        e2 = self.coord_mod.CloudTaskEntry(
            game_id="okww",
            game_label="鸣潮 OK-WW",
            session_type="single",
            session_label="单任务",
            user_id="10002",
            alias="鸣潮号",
            account_key="okww_1",
            execute=exec_okww,
        )
        await coord.enqueue(e1)
        await coord.enqueue(e2)

        # Non-owner cannot stop another user's task
        ok_deny, msg_deny = await coord.stop_current(user_id="10002", user_pm=6)
        self.assertFalse(ok_deny)
        self.assertIn("仅本人或 Bot 主人", msg_deny)

        # Even Bot owner cannot stop SRA via game_id="okww", nor cancel OK-WW queue via game_id="sra"
        ok_wrong_game, msg_wrong_game = await coord.stop_current(
            user_id="99999", user_pm=0, game_id="okww"
        )
        self.assertFalse(ok_wrong_game)
        self.assertIn("未予停止", msg_wrong_game)

        ok_wrong_cancel, msg_wrong_cancel = await coord.cancel_queued(
            user_id="99999", user_pm=0, selector="1", game_id="sra"
        )
        self.assertFalse(ok_wrong_cancel)
        self.assertIn("鸣潮 OK-WW", msg_wrong_cancel)

        # Bot owner (pm=0) force-stops SRA via global stop (game_id=None) -> notifies user1 with @ -> advances to OK-WW
        ok_stop, msg_stop = await coord.stop_current(user_id="99999", user_pm=0)
        self.assertTrue(ok_stop)
        self.assertEqual(aborted, ["admin_interrupt"])
        self.assertIn("已强制中断", msg_stop)
        self.assertIn("已退出游戏", msg_stop)
        self.assertIn("自动推进队列", msg_stop)

        await asyncio.wait_for(okww_started.wait(), timeout=2.0)
        await asyncio.wait_for(e2.done_event.wait(), timeout=2.0)
        # Original SRA user was notified with @mention
        self.assertTrue(any(isinstance(m, list) and m[0]["type"] == "at" for m in sra_user_msgs))

    async def test_skip_auto_daily_only_affects_same_game(self):
        coord = self.coord_mod.CloudTaskCoordinator()
        release = asyncio.Event()
        sra_ran = asyncio.Event()
        skipped_msgs = []

        async def _send_skip(p):
            skipped_msgs.append(p)

        async def exec_first(ctx):
            await ctx.report_started("running")
            await release.wait()
            skipped = await ctx.skip_game_auto_daily("停服维护")
            self.assertEqual(skipped, 1)

        async def exec_noop(ctx):
            await ctx.report_started("ok")

        async def exec_sra(ctx):
            await ctx.report_started("sra_ok")
            sra_ran.set()

        await coord.enqueue(
            self.coord_mod.CloudTaskEntry(
                game_id="okww",
                game_label="鸣潮 OK-WW",
                session_type="task",
                session_label="每日任务",
                user_id="1",
                alias="A1",
                account_key="okww_a1",
                execute=exec_first,
                is_auto_daily=True,
            )
        )
        okww_pending = self.coord_mod.CloudTaskEntry(
            game_id="okww",
            game_label="鸣潮 OK-WW",
            session_type="task",
            session_label="每日任务",
            user_id="2",
            alias="A2",
            account_key="okww_a2",
            execute=exec_noop,
            send=self.sender_mod.SessionSender(_send_skip, user_id="2", is_group=True),
            is_auto_daily=True,
        )
        sra_pending = self.coord_mod.CloudTaskEntry(
            game_id="sra",
            game_label="星铁 SRA",
            session_type="task",
            session_label="每日任务",
            user_id="3",
            alias="S1",
            account_key="sra_s1",
            execute=exec_sra,
            is_auto_daily=True,
        )
        await coord.enqueue(okww_pending)
        await coord.enqueue(sra_pending)

        release.set()
        await asyncio.wait_for(sra_ran.wait(), timeout=2.0)
        await asyncio.wait_for(sra_pending.done_event.wait(), timeout=2.0)
        self.assertEqual(okww_pending.stop_reason, "maintenance_skip")
        self.assertTrue(skipped_msgs)

    async def test_format_queue_text_masks_other_users_and_shutdown_cancels_tasks(self):
        coord = self.coord_mod.CloudTaskCoordinator()
        aborted = []

        async def exec_wait(ctx):
            async def _abort(reason):
                aborted.append(reason)

            ctx.set_abort(_abort)
            await ctx.report_started("running")
            await ctx.cancel_event.wait()

        e1 = self.coord_mod.CloudTaskEntry(
            game_id="sra",
            game_label="星铁 SRA",
            session_type="task",
            session_label="每日任务",
            user_id="123456789",
            alias="大号",
            account_key="sra_1",
            execute=exec_wait,
        )
        e2 = self.coord_mod.CloudTaskEntry(
            game_id="okww",
            game_label="鸣潮 OK-WW",
            session_type="task",
            session_label="每日任务",
            user_id="987654321",
            alias="鸣潮号",
            account_key="okww_1",
            execute=exec_wait,
        )
        await coord.enqueue(e1)
        await coord.enqueue(e2)

        # Non-owner viewing queue sees own QQ unmasked, other QQ masked
        user1_view = coord.format_queue_text(viewer_user_id="123456789", is_owner=False)
        self.assertIn("123456789", user1_view)
        self.assertNotIn("987654321", user1_view)
        self.assertIn("98***21", user1_view)

        # Owner sees all full QQs
        owner_view = coord.format_queue_text(viewer_user_id="99999", is_owner=True)
        self.assertIn("123456789", owner_view)
        self.assertIn("987654321", owner_view)

        # Graceful shutdown cancels active and pending tasks
        await coord.shutdown()
        self.assertEqual(aborted, ["shutdown"])
        self.assertIsNone(coord.active_entry)
        self.assertEqual(coord.pending_entries, [])
        self.assertEqual(e2.stop_reason, "shutdown")

    async def test_queued_start_notice_mentions_user_in_group_but_not_in_private_or_immediate(self):
        coord = self.coord_mod.CloudTaskCoordinator()
        release = asyncio.Event()
        group_msgs: list = []
        direct_msgs: list = []

        async def _g(p):
            group_msgs.append(p)

        async def _d(p):
            direct_msgs.append(p)

        g_send = self.sender_mod.SessionSender(_g, user_id="20002", is_group=True)
        d_send = self.sender_mod.SessionSender(_d, user_id="20003", is_group=False)

        async def exec_first(ctx):
            self.assertFalse(ctx.was_queued)
            await ctx.report_started("立即开始")
            await release.wait()

        async def exec_group(ctx):
            await ctx.report_started("▶️ 排队已轮到你！\n🚀 已启动")

        async def exec_direct(ctx):
            await ctx.report_started("▶️ 排队已轮到你！\n🚀 已启动")

        def _entry(game_id, uid, key, fn, send):
            return self.coord_mod.CloudTaskEntry(
                game_id=game_id,
                game_label=game_id,
                session_type="task",
                session_label="每日任务",
                user_id=uid,
                alias="主号",
                account_key=key,
                execute=fn,
                send=send,
            )

        first = _entry("sra", "20001", "k1", exec_first, None)
        grp = _entry("okww", "20002", "k2", exec_group, g_send)
        prv = _entry("okef", "20003", "k3", exec_direct, d_send)

        r1 = await coord.enqueue(first)
        self.assertEqual(r1.reply, "立即开始")  # immediate start -> direct reply only, no extra push
        await coord.enqueue(grp)
        await coord.enqueue(prv)
        self.assertEqual(group_msgs, [])
        release.set()
        await asyncio.wait_for(prv.done_event.wait(), timeout=2.0)

        self.assertEqual(len(group_msgs), 1)
        self.assertEqual(group_msgs[0][0], {"type": "at", "data": "20002"})
        self.assertIn("排队已轮到你", group_msgs[0][1]["data"])
        self.assertEqual(len(direct_msgs), 1)
        self.assertIsInstance(direct_msgs[0], str)
        self.assertIn("排队已轮到你", direct_msgs[0])

    async def test_report_started_keeps_rich_payloads_unwrapped(self):
        coord = self.coord_mod.CloudTaskCoordinator()
        release = asyncio.Event()
        got: list = []

        async def _s(p):
            got.append(p)

        send = self.sender_mod.SessionSender(_s, user_id="30002", is_group=True)

        async def blocker(ctx):
            await ctx.report_started("busy")
            await release.wait()

        async def rich(ctx):
            await ctx.report_started([{"type": "text", "data": "login-link"}])

        def _entry(uid, key, fn, snd):
            return self.coord_mod.CloudTaskEntry(
                game_id="okww",
                game_label="okww",
                session_type="task",
                session_label="x",
                user_id=uid,
                alias="a",
                account_key=key,
                execute=fn,
                send=snd,
            )

        await coord.enqueue(_entry("30001", "a", blocker, None))
        queued = _entry("30002", "b", rich, send)
        await coord.enqueue(queued)
        release.set()
        await asyncio.wait_for(queued.done_event.wait(), timeout=2.0)
        self.assertEqual(got, [[{"type": "text", "data": "login-link"}]])
