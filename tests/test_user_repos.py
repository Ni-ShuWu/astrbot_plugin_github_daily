"""Repository reports, conclusion metadata and AstrBot command routing."""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

import main
from github_daily.config import PluginConfig
from github_daily.github_adapter import GitHubAdapter
from github_daily.models import AccountCheckResult, GitHubActivity
from github_daily.service import ContributionService


def event(minutes, repo="Org/App", kind="PushEvent", **fields):
    return GitHubActivity(
        event_id=str(minutes),
        event_type=kind,
        repository=repo,
        actor_login="tester",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes),
        **fields,
    )


def service_for(events, **settings):
    data = {"group": [{"username": "tester", "display_name": "小明"}]}
    service = ContributionService(
        PluginConfig.from_mapping({"allowed_group_ids": ["group"], **settings}),
        AsyncMock(return_value=data),
        AsyncMock(),
    )
    service._adapter.fetch_user_events = AsyncMock(return_value=events)
    service._adapter.fetch_push_commit_count = AsyncMock(return_value=3)
    service._adapter.fetch_repository_language = AsyncMock(return_value="C++")
    return service


class UserRepoTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_window_sort_and_shared_cache(self):
        service = service_for(
            [
                event(20, "org/app", commit_count=2),
                event(10, "Org/Other", "PullRequestEvent", action="opened"),
                event(5, before="abc", head="def"),
                event(3, "Org/Ignore", "PullRequestEvent", action="closed"),
                event(2, "Org/Ignore", "PullRequestReviewEvent"),
                event(1, "Org/Ignore", "WatchEvent"),
                event(1500, "Org/Old"),
            ]
        )
        checked = await service.check_account("group", "tester")
        restored = AccountCheckResult.from_dict(checked.to_dict())
        self.assertEqual(restored, checked)
        self.assertIn("Org/App 以 C++ 为主", service.format_result(restored))
        report = await service.build_user_repos("TESTER", "小明")
        self.assertIn("共 2 个仓库", report)
        self.assertLess(report.index("Org/App"), report.index("Org/Other"))
        self.assertIn("推送 2 次，推送提交数 5，发起 PR 0 次", report)
        self.assertIn("推送 0 次，发起 PR 1 次", report)
        self.assertNotIn("Ignore", report)
        self.assertNotIn("Old", report)
        await service.build_user_repos("tester", "小明")
        service._adapter.fetch_user_events.assert_awaited_once()
        service._adapter.fetch_push_commit_count.assert_awaited_once()
        self.assertEqual(service._adapter.fetch_repository_language.await_count, 2)

    async def test_pr_only_report_labels_creation_time_as_latest_activity(self):
        opened = event(10, kind="PullRequestEvent", action="opened")
        service = service_for([opened])
        report = await service.build_user_repos("tester", "小明")

        self.assertIn("按最近活动排序", report)
        self.assertIn("推送 0 次，发起 PR 1 次", report)
        self.assertIn(f"最近活动 {service._format_local(opened.created_at)}", report)
        self.assertNotIn("最近提交", report)

    async def test_partial_counts_and_unavailable_language(self):
        service = service_for([event(1, commit_count=2), event(2), event(3, "Org/Two")])
        service._adapter.fetch_repository_language.return_value = None
        report = await service.build_user_repos("tester", "tester")
        self.assertIn("主语言 未知", report)
        self.assertIn("至少 2（部分未知）", report)
        self.assertIn("提交数 未知", report)
        result = await service.check_account("group", "tester")
        self.assertIn("结论：不是摸鱼，正在写代码。\n", service.format_result(result))

    async def test_review_only_cannot_supply_a_language(self):
        service = service_for(
            [event(1, kind="PullRequestReviewEvent")],
            random_conclusion=True,
            conclusion_coding_sentences={"only": "项目 {repository} 使用 {language}"},
        )
        result = await service.check_account("group", "tester")
        self.assertTrue(result.is_coding)
        self.assertNotIn("{language}", service.format_result(result))
        self.assertIn("未发现", await service.build_user_repos("tester", "tester"))
        service._adapter.fetch_repository_language.assert_not_awaited()

    async def test_opened_pr_and_custom_templates(self):
        for rotate in (False, True):
            service = service_for(
                [event(2), event(1, "Up/Repo", "PullRequestEvent", action="opened")],
                random_conclusion=rotate,
                conclusion_coding_sentences={"default": "{repository} / {language} {other}"},
            )
            result = await service.check_account("group", "tester")
            self.assertIn("结论：Up/Repo / C++ {other}", service.format_result(result))
            service._adapter.fetch_repository_language.assert_awaited_once_with("Up/Repo")

    async def test_old_default_language_sentence_upgrades(self):
        service = service_for(
            [event(1)],
            conclusion_coding_sentences={"default": "正在写 Rust，borrow checker 还在审他。"},
        )
        result = await service.check_account("group", "tester")
        self.assertIn("C++", service.format_result(result))
        self.assertNotIn("Rust", service.format_result(result))

    async def test_no_metadata_request_for_custom_plain_text(self):
        service = service_for([event(1)], conclusion_coding_sentences={"default": "好耶"})
        result = await service.check_account("group", "tester")
        self.assertIn("结论：好耶\n", service.format_result(result))
        service._adapter.fetch_repository_language.assert_not_awaited()

    async def test_repository_only_template_does_not_require_language(self):
        service = service_for(
            [event(1)], conclusion_coding_sentences={"default": "刚提交到 {repository}"}
        )
        result = await service.check_account("group", "tester")
        self.assertIn("结论：刚提交到 Org/App", service.format_result(result))
        service._adapter.fetch_repository_language.assert_not_awaited()

    async def test_unknown_language_never_borrows_from_an_older_repo(self):
        service = service_for(
            [event(2, "Org/Older"), event(1)],
            conclusion_coding_sentences={"default": "项目主语言 {language}"},
        )
        service._adapter.fetch_repository_language.side_effect = [None, "Go"]
        result = await service.check_account("group", "tester")
        self.assertIn("结论：不是摸鱼，正在写代码。\n", service.format_result(result))
        service._adapter.fetch_repository_language.assert_awaited_once_with("Org/App")

    async def test_compare_budget_shows_partial_total(self):
        service = service_for([event(i, before="a", head=str(i)) for i in range(1, 13)])
        report = await service.build_user_repos("tester", "tester")
        self.assertIn("推送 12 次，推送提交数 至少 30（部分未知）", report)
        self.assertEqual(service._adapter.fetch_push_commit_count.await_count, 10)

    async def test_pagination_limits_enrichment(self):
        service = service_for([event(i, f"Org/app{i}") for i in range(1, 12)])
        report = await service.build_user_repos("unbound", "unbound", 2)
        self.assertIn("第 2/2 页", report)
        self.assertIn("Org/app11", report)
        service._adapter.fetch_repository_language.assert_awaited_once_with("Org/app11")
        with self.assertRaises(ValueError):
            await service.build_user_repos("unbound", "unbound", 3)

    async def test_stale_events_do_not_trigger_extra_requests(self):
        service = service_for([])
        service._get_events = AsyncMock(return_value=([event(1, before="a", head="b")], True))
        report = await service.build_user_repos("tester", "tester")
        self.assertIn("本地缓存", report)
        service._adapter.fetch_repository_language.assert_not_awaited()
        service._adapter.fetch_push_commit_count.assert_not_awaited()

    async def test_concurrent_lookups_share_language(self):
        service = service_for([event(1)])

        async def fetch(repo):
            await asyncio.sleep(0)
            return "Go"

        service._adapter.fetch_repository_language.side_effect = fetch
        await asyncio.gather(
            service.check_account("group", "tester"),
            service.build_user_repos("tester", "tester"),
        )
        service._adapter.fetch_repository_language.assert_awaited_once()

    async def test_command_nickname_quote_and_permission(self):
        plugin = main.GithubDailyPlugin.__new__(main.GithubDailyPlugin)
        plugin._service = service_for([event(1)])
        plugin._config = plugin._service.config
        chat = SimpleNamespace(
            get_group_id=lambda: "group",
            is_admin=lambda: False,
            unified_msg_origin="origin",
            plain_result=str,
        )

        async def command(*args):
            return [reply async for reply in plugin.github_watch(chat, *args)]

        report = await command("rs", "小明")
        self.assertIn("小明 (@tester)", report[0])
        with patch.object(main, "_quoted_text", return_value="播报 (@tester)"):
            self.assertEqual(await command("repos"), report)
        plugin._config = PluginConfig(allowed_group_ids=("group",), allow_public_query=False)
        self.assertIn("仅允许管理员", (await command("rs", "tester"))[0])


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_language_uses_public_repo_metadata_and_observes_budget(self):
        adapter = GitHubAdapter()
        responses = [
            httpx.Response(200, json={"language": "C#"}),
            httpx.Response(200, json={"language": "Go", "private": True}),
            httpx.Response(200, json={"language": None}),
            httpx.Response(
                404, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "4102444800"}
            ),
        ]
        with patch.object(httpx.AsyncClient, "get", side_effect=responses) as get:
            self.assertEqual(await adapter.fetch_repository_language("Org/App"), "C#")
            get.assert_awaited_once_with("https://api.github.com/repos/Org/App")
            for _ in range(4):
                self.assertIsNone(await adapter.fetch_repository_language("Org/App"))
            self.assertEqual(get.await_count, 4)

    def test_count_is_independent_of_display_message_limit(self):
        detail = GitHubAdapter._extract_detail(
            "PushEvent", {"commits": [{"message": "fix"}] * 8}, "Org/App"
        )
        self.assertEqual(detail["commit_count"], 8)
        self.assertEqual(len(detail["commits"]), 5)
