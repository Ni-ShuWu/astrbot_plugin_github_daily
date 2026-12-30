"""Half-hour group subscriptions with an in-memory AstrBot KV store."""

from __future__ import annotations

import asyncio
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.data = {
            "group": [
                {"username": "alice", "display_name": "小明", "owner_id": "1"},
                {"username": "bob", "owner_id": "2"},
            ],
            "other": [{"username": "alice"}],
        }
        self.context = SimpleNamespace(send_message=AsyncMock())
        self.chat = SimpleNamespace(
            get_group_id=lambda: "group",
            is_admin=lambda: False,
            get_sender_id=lambda: "1",
            unified_msg_origin="platform:GroupMessage:group",
            plain_result=str,
        )
        self.plugin = self.make_plugin()
        self.service = self.plugin._service

    def make_plugin(self, **overrides):
        async def load(key, default):
            await asyncio.sleep(0)
            return deepcopy(self.data)

        async def save(key, data):
            await asyncio.sleep(0)
            self.data = deepcopy(data)

        plugin = main.GithubDailyPlugin(
            self.context, {"allowed_group_ids": ["group", "other"], **overrides}
        )
        plugin.get_kv_data = load
        plugin.put_kv_data = save
        plugin._service._adapter.fetch_user_events = AsyncMock(return_value=[])
        return plugin

    async def command(self, *args):
        replies = [reply async for reply in self.plugin.github_watch(self.chat, *args)]
        self.assertEqual(len(replies), 1)
        return replies[0]

    async def start(self, target="alice", now=None):
        return await self.service.set_subscription(
            "group", self.chat.unified_msg_origin, target, True, now=now or self.now
        )

    async def test_24_rounds_even_with_unchanged_results(self):
        await self.start()
        due, wake = await self.service.claim_subscriptions(self.now + timedelta(minutes=29))
        self.assertFalse(due)
        self.assertEqual(wake, self.now + timedelta(minutes=30))
        for number in range(1, 25):
            now = self.now + timedelta(minutes=30 * number)
            due, _ = await self.service.claim_subscriptions(now)
            self.assertEqual(len(due), 1)
            for (scope, origin), accounts in due.items():
                await self.plugin._send_subscription(scope, origin, accounts)
            self.assertEqual(self.context.send_message.await_count, number)
            destination, chain = self.context.send_message.await_args.args
            self.assertEqual(destination, self.chat.unified_msg_origin)
            self.assertIn(f"第 {number}/24 次", chain.chain[0].text)
            self.assertIn("(@alice)", chain.chain[0].text)
            self.assertEqual("订阅结束" in chain.chain[0].text, number == 24)
            duplicate, _ = await self.service.claim_subscriptions(now)
            self.assertFalse(duplicate)
        self.assertEqual(
            await self.service.claim_subscriptions(self.now + timedelta(hours=13)), ({}, None)
        )
        self.assertIsNone((await self.service.find_account("group", "alice")).subscription)

    async def test_batch_and_cancel_keep_bindings_and_other_groups_independent(self):
        self.assertIn("2 个账户", await self.command("sub"))
        self.assertIn("订阅至", await self.command("ls"))
        self.assertIsNone((await self.service.find_account("other", "alice")).subscription)
        due, _ = await self.service.claim_subscriptions(self.now + timedelta(minutes=31))
        self.assertEqual(len(due), 1)
        for (scope, origin), accounts in due.items():
            await self.plugin._send_subscription(scope, origin, accounts)
        self.context.send_message.assert_awaited_once()
        message = self.context.send_message.await_args.args[1].chain[0].text
        self.assertIn("(@alice)", message)
        self.assertIn("(@bob)", message)
        self.assertIn("已取消 1", await self.command("unsub", "小明"))
        self.assertIn("已取消 1", await self.command("unsubscribe"))
        self.assertEqual(len(await self.service.list_accounts("group")), 2)
        self.assertNotIn("订阅至", await self.command("list"))

    async def test_only_current_bindings_and_query_permission(self):
        self.assertIn("已绑定", await self.command("subscribe", "unknown"))
        self.assertIn("已订阅 @alice", await self.command("sub", "小明"))
        self.assertIn("到期时间不变", await self.command("subscribe", "ALICE"))
        self.assertIn("已移除", await self.command("rm", "alice"))
        self.assertEqual(
            await self.service.claim_subscriptions(self.now + timedelta(hours=1)), ({}, None)
        )
        self.plugin = self.make_plugin(allow_public_query=False)
        self.assertIn("管理员", await self.command("sub"))
        self.chat.is_admin = lambda: True
        self.assertIn("已订阅", await self.command("sub", "bob"))
        self.chat.get_group_id = lambda: "not-allowed"
        self.assertIn("白名单", await self.command("sub"))

    async def test_restart_skips_backlog_without_extending_deadlines(self):
        await self.start()
        restored = self.make_plugin()._service
        now = self.now + timedelta(hours=3, minutes=5)
        due, wake = await restored.claim_subscriptions(now)
        account = next(iter(due.values()))[0]
        self.assertEqual(account.subscription.last_round, 6)
        self.assertEqual(wake, self.now + timedelta(hours=3, minutes=30))
        self.assertEqual(account.subscription.expires_at, self.now + timedelta(hours=12))
        self.assertEqual(await self.make_plugin()._service.claim_subscriptions(now), ({}, wake))
        self.assertEqual(
            await restored.claim_subscriptions(self.now + timedelta(hours=13)), ({}, None)
        )

    async def test_removed_whitelist_disables_existing_schedule(self):
        await self.start()
        restored = self.make_plugin(allowed_group_ids=["other"])._service
        self.assertEqual(
            await restored.claim_subscriptions(self.now + timedelta(minutes=30)), ({}, None)
        )
        self.assertIsNone((await restored.find_account("group", "alice")).subscription)

    async def test_expired_on_restart_but_live_timer_can_wake_slightly_late(self):
        await self.start()
        late = self.now + timedelta(hours=12, seconds=1)
        self.assertEqual(await self.make_plugin()._service.claim_subscriptions(late), ({}, None))
        await self.start()
        due, wake = await self.service.claim_subscriptions(late, running=True)
        self.assertEqual(next(iter(due.values()))[0].subscription.last_round, 24)
        self.assertIsNone(wake)

    async def test_failed_delivery_does_not_stop_the_next_round(self):
        await self.start(now=self.now - timedelta(minutes=31))
        delivered = asyncio.Event()

        async def send(origin, chain):
            if self.context.send_message.await_count == 1:
                raise RuntimeError("delivery failed")
            delivered.set()

        self.context.send_message.side_effect = send
        # Start midway through round 1, then advance to round 2 without a real wait.
        with patch.object(main, "datetime") as clock, patch.object(main.logger, "exception") as log:
            clock.now.side_effect = lambda tz: (
                self.now + timedelta(minutes=30)
                if self.context.send_message.await_count
                else self.now
            )
            await self.plugin.initialize()
            try:
                await asyncio.wait_for(delivered.wait(), timeout=2)
                self.assertEqual(self.context.send_message.await_count, 2)
                self.assertIn(
                    "第 2/24 次", self.context.send_message.await_args.args[1].chain[0].text
                )
                log.assert_called_once()
            finally:
                await self.plugin.terminate()

    async def test_cancel_during_query_prevents_delivery(self):
        await self.start()
        due, _ = await self.service.claim_subscriptions(self.now + timedelta(minutes=30))

        async def fetch(username):
            await self.command("unsub", username)
            return []

        self.service._adapter.fetch_user_events.side_effect = fetch
        for (scope, origin), accounts in due.items():
            await self.plugin._send_subscription(scope, origin, accounts)
        self.context.send_message.assert_not_awaited()

    async def test_ordinary_monitor_skips_subscribers(self):
        await self.command("sub", "alice")
        await self.plugin._run_auto_check()
        self.service._adapter.fetch_user_events.assert_awaited_once_with("bob")

    async def test_missing_platform_is_reported_and_next_round_still_runs(self):
        await self.start()
        self.context.send_message.side_effect = [False, True]
        with patch.object(main.logger, "warning") as log:
            for minutes in (30, 60):
                due, _ = await self.service.claim_subscriptions(
                    self.now + timedelta(minutes=minutes)
                )
                for (scope, origin), accounts in due.items():
                    await self.plugin._send_subscription(scope, origin, accounts)
            log.assert_called_once()
            self.assertIn("未找到匹配的消息平台", log.call_args.args[0])
        self.assertEqual(self.context.send_message.await_count, 2)

    async def test_workers_start_once_on_activation_and_stop_on_unload(self):
        plugin = self.make_plugin(auto_check_enabled=True)
        self.assertIsNone(plugin._task)
        self.assertIsNone(plugin._subscription_task)
        await plugin.initialize()
        workers = (plugin._task, plugin._subscription_task)
        try:
            await plugin.initialize()
            self.assertEqual(workers, (plugin._task, plugin._subscription_task))
            self.assertTrue(all(not worker.done() for worker in workers))
        finally:
            await plugin.terminate()
        self.assertTrue(all(worker.done() for worker in workers))

    async def test_concurrent_updates_preserve_subscriptions(self):
        await asyncio.gather(
            self.start(), self.start("bob"), self.service.remember_scope("group", "origin", "group")
        )
        self.assertTrue(all(a.subscription for a in await self.service.list_accounts("group")))
        self.assertIn("group", self.data["_scopes"])

    async def test_worker_resumes_without_auto_check_and_stops_on_unload(self):
        await self.start(now=self.now - timedelta(minutes=31))
        plugin = self.make_plugin()
        delivered = asyncio.Event()
        self.context.send_message.side_effect = lambda *args: delivered.set()
        await plugin.initialize()
        try:
            await asyncio.wait_for(delivered.wait(), timeout=2)
            self.context.send_message.assert_awaited_once()
        finally:
            await plugin.terminate()
        self.assertTrue(plugin._subscription_task.done())
