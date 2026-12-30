"""AstrBot entry point for the GitHub contribution watcher."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

try:  # Merged forward messages ("合并转发") exist since AstrBot 4.9.2.
    from astrbot.api.message_components import Node, Nodes, Plain, Reply
except ImportError:  # pragma: no cover - only for unusually old AstrBot builds
    Node = Nodes = Plain = Reply = None  # type: ignore[assignment]

__version__ = "1.7.0"

#: AstrBot platforms whose adapters understand merged forward ("Nodes") messages.
FORWARD_CAPABLE_PLATFORMS = frozenset({"aiocqhttp", "satori"})

#: Canonical command names keyed by their user-facing shorthand.
ACTION_ALIASES = {
    "a": "add",
    "rm": "remove",
    "ls": "list",
    "c": "check",
    "s": "status",
    "r": "repo",
    "rs": "repos",
    "sub": "subscribe",
    "unsub": "unsubscribe",
    "d": "detail",
    "h": "help",
}
SELF_MANAGED_ACTIONS = frozenset({"add", "remove"})
PUBLIC_QUERY_ACTIONS = frozenset(
    {
        "check",
        "status",
        "list",
        "repo",
        "repos",
        "detail",
        "subscribe",
        "unsubscribe",
    }
)

REPOS_USAGE = (
    "用法：/ghw repos <GitHub用户名或昵称> [页码]，也可以引用 GitHub 播报后发送 /ghw repos。"
)

DETAIL_USAGE = (
    "用法：/github_watch detail <GitHub用户名> [条数]，"
    "或者引用一条 GitHub 播报消息后发送 /github_watch detail [条数]。"
)


def _collect_text(component: Any, depth: int = 0) -> list[str]:
    """Flatten the text a message component carries, following nested nodes."""
    if depth > 4:
        return []
    texts: list[str] = []
    for attribute in ("text", "message_str"):
        value = getattr(component, attribute, None)
        if isinstance(value, str) and value.strip():
            texts.append(value)
    for attribute in ("content", "nodes"):
        children = getattr(component, attribute, None)
        if isinstance(children, (list, tuple)):
            for child in children:
                texts.extend(_collect_text(child, depth + 1))
    return texts


def _quoted_text(event: AstrMessageEvent) -> str:
    """Return the text of the message this event replies to, when available.

    AstrBot fetches the referenced message and fills ``Reply.message_str`` and
    ``Reply.chain`` for OneBot platforms, which is what makes "reply to the
    scheduled broadcast to see its detail" work.
    """
    if Reply is None:
        return ""
    parts: list[str] = []
    for component in event.get_messages():
        if isinstance(component, Reply):
            parts.extend(_collect_text(component))
    cleaned = [part.strip() for part in parts if part.strip()]
    return "\n".join(dict.fromkeys(cleaned))


def _forward_result(event: AstrMessageEvent, blocks: list[str]) -> Any | None:
    """Wrap text blocks into one merged forward message, or return ``None``.

    Only the OneBot-compatible adapters (``aiocqhttp`` and ``satori``) can render
    an AstrBot ``Nodes`` chain; every other platform falls back to plain text so
    the command still answers instead of sending something unreadable.
    """
    if Nodes is None or Node is None or Plain is None:
        return None
    get_platform_name = getattr(event, "get_platform_name", None)
    platform = str(get_platform_name() or "").strip().lower() if callable(get_platform_name) else ""
    if platform not in FORWARD_CAPABLE_PLATFORMS:
        return None
    self_id = str(event.get_self_id() or "").strip() or "0"
    nodes = [Node([Plain(block)], name="GitHub Daily", uin=self_id) for block in blocks]
    return event.chain_result([Nodes(nodes)])


def _import_bundled_modules() -> tuple[type, type, type, type]:
    """Import bundled modules in a way that survives AstrBot plugin reloads.

    AstrBot purges plugin modules from ``sys.modules`` on reload, but only for
    names under its ``data.plugins.<plugin>`` prefix. Importing the bundle as a
    relative subpackage keeps it inside that namespace, so reloads pick up new
    code instead of reusing classes cached by an earlier plugin version.
    """
    if __package__:
        try:
            from .github_daily.config import PluginConfig
            from .github_daily.errors import GitHubDailyError, PermissionDeniedError
            from .github_daily.service import ContributionService

            return PluginConfig, GitHubDailyError, PermissionDeniedError, ContributionService
        except ImportError:
            pass  # Parent package is unavailable; fall through to path import.

    plugin_root = Path(__file__).resolve().parent
    if str(plugin_root) not in sys.path:
        sys.path.insert(0, str(plugin_root))
    for module_name in [
        name
        for name in list(sys.modules)
        if name == "github_daily" or name.startswith("github_daily.")
    ]:
        del sys.modules[module_name]

    from github_daily.config import PluginConfig
    from github_daily.errors import GitHubDailyError, PermissionDeniedError
    from github_daily.service import ContributionService

    return PluginConfig, GitHubDailyError, PermissionDeniedError, ContributionService


PluginConfig, GitHubDailyError, PermissionDeniedError, ContributionService = (
    _import_bundled_modules()
)


class GithubDailyPlugin(Star):
    """Monitor configured GitHub accounts in AstrBot chat scopes."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        """Initialize configuration, persistence service and optional monitor."""
        super().__init__(context)
        raw_config = dict(config or {})
        self._config = PluginConfig.from_mapping(raw_config)
        if not hasattr(self._config, "is_group_allowed"):
            raise RuntimeError(
                "github_daily 内部模块版本不一致，请删除插件目录后重新安装并重启 AstrBot。",
            )
        self._service = ContributionService(self._config, self._load_data, self._save_data)
        self._subscription_changed = asyncio.Event()
        self._subscription_task: asyncio.Task[None] | None = None
        self._task: asyncio.Task[None] | None = None

    async def initialize(self) -> None:
        """Start workers after AstrBot has activated the plugin and bound its KV store."""
        if self._config.auto_check_enabled and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._monitor_loop())
        if self._subscription_task is None or self._subscription_task.done():
            self._subscription_task = asyncio.create_task(self._subscription_loop())

    @filter.command("github_watch", alias={"ghw"})
    async def github_watch(
        self, event: AstrMessageEvent, action: str = "help", target: str = "", extra: str = ""
    ):
        """管理 GitHub 监督：add/remove/list/sub/unsub/check/repo/repos/detail/status/help。"""
        group_id = str(event.get_group_id() or "").strip()
        if not self._config.is_group_allowed(group_id):
            yield event.plain_result("当前群聊不在 GitHub 监督白名单内。")
            return
        scope = group_id
        action = action.lower().strip()
        action = ACTION_ALIASES.get(action, action)
        is_admin = event.is_admin()
        try:
            if not self._is_action_allowed(action, is_admin):
                yield event.plain_result(self._denied_text(action))
                return
            await self._service.remember_scope(scope, event.unified_msg_origin, group_id)
            if action == "add":
                if not target:
                    yield event.plain_result("用法：/github_watch add <GitHub用户名> [昵称]")
                    return
                account = await self._service.add_account(
                    scope,
                    target,
                    extra or None,
                    owner_id=event.get_sender_id(),
                    is_admin=is_admin,
                )
                yield event.plain_result(f"已开始监督 {account.label}（@{account.username}）。")
            elif action == "remove":
                if not target:
                    yield event.plain_result("用法：/github_watch remove <GitHub用户名>")
                    return
                removed = await self._service.remove_account(
                    scope,
                    target,
                    actor_id=event.get_sender_id(),
                    is_admin=is_admin,
                )
                if removed:
                    self._subscription_changed.set()
                yield event.plain_result("已移除监督账户。" if removed else "未找到该监督账户。")
            elif action in {"subscribe", "unsubscribe"}:
                if extra:
                    yield event.plain_result(f"用法：/ghw {action} [用户名或昵称]")
                    return
                reply = await self._service.set_subscription(
                    scope, event.unified_msg_origin, target, enabled=action == "subscribe"
                )
                self._subscription_changed.set()
                yield event.plain_result(reply)
            elif action == "list":
                accounts = await self._service.list_accounts(scope)
                if not accounts:
                    yield event.plain_result("当前群没有配置监督账户。")
                    return
                yield event.plain_result(self._service.format_account_list(accounts))
            elif action == "repo":
                if not target:
                    yield event.plain_result("用法：/github_watch repo <owner/repo>")
                    return
                if not await self._service.list_accounts(scope):
                    yield event.plain_result("当前群没有配置监督账户。")
                    return
                report = await self._service.check_repository(scope, target)
                yield event.plain_result(self._service.format_repo_report(report))
            elif action in {"check", "status"}:
                accounts = await self._service.list_accounts(scope)
                if not accounts:
                    yield event.plain_result("当前群没有配置监督账户。")
                    return
                targets = [target] if target else [item.username for item in accounts]
                results = [await self._service.check_account(scope, item) for item in targets]
                yield event.plain_result(
                    "\n\n".join(self._service.format_result(item) for item in results)
                )
            elif action in {"detail", "repos"}:
                username = target
                if action == "detail":
                    tokens = [item for item in (target, extra) if item]
                    username = next((item for item in tokens if not item.isdigit()), "")
                    limit = next(
                        (int(item) for item in tokens if item.isdigit()),
                        self._config.detail_default_entries,
                    )
                elif extra and (not extra.isdecimal() or int(extra) < 1):
                    yield event.plain_result(REPOS_USAGE)
                    return
                accounts = await self._service.list_accounts(scope)
                if not username:
                    # No explicit name: fall back to the quoted announcement.
                    username = self._service.username_from_text(_quoted_text(event), accounts)
                if not username:
                    yield event.plain_result(REPOS_USAGE if action == "repos" else DETAIL_USAGE)
                    return
                account = next(
                    (item for item in accounts if item.username.lower() == username.lower()),
                    None,
                )
                if account is None:  # Allow referring to a binding by its nickname.
                    account = next((item for item in accounts if item.label == username), None)
                if account is not None:
                    username = account.username
                label = account.label if account is not None else username
                if action == "repos":
                    report = await self._service.build_user_repos(username, label, int(extra or 1))
                    yield event.plain_result(report)
                    return
                limit = max(1, min(limit, self._config.detail_max_entries))
                activities, stale = await self._service.fetch_activities(
                    username, detail_limit=limit
                )
                if not activities:
                    yield event.plain_result(f"{label} (@{username}) 目前没有公开活动记录。")
                    return
                blocks = self._service.build_detail(
                    activities,
                    username=username,
                    label=label,
                    limit=limit,
                    stale=stale,
                )
                forward = (
                    _forward_result(event, blocks) if self._config.detail_use_forward else None
                )
                yield forward if forward is not None else event.plain_result("\n\n".join(blocks))
            else:
                yield event.plain_result(self._help_text())
        except PermissionDeniedError as exc:
            yield event.plain_result(str(exc))
        except (GitHubDailyError, RuntimeError, ValueError) as exc:
            yield event.plain_result(f"操作失败：{exc}")
        except Exception:
            logger.exception("github_daily command failed")
            yield event.plain_result("操作失败：插件遇到未预期错误，请查看日志。")

    async def terminate(self) -> None:
        """Stop both workers without discarding saved subscription times."""
        tasks = [task for task in (self._task, self._subscription_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _subscription_loop(self) -> None:
        """Sleep until the next absolute deadline or a binding change."""
        running = False
        while True:
            try:
                self._subscription_changed.clear()
                due, next_at = await self._service.claim_subscriptions(
                    datetime.now(timezone.utc), running=running
                )
                running = True
                if due:
                    for (scope, origin), accounts in due.items():
                        try:
                            await self._send_subscription(scope, origin, accounts)
                        except Exception:
                            logger.exception(
                                "github_daily subscription delivery failed for %s", scope
                            )
                    # Re-read after network I/O to retire completed schedules.
                    continue
                delay = None
                if next_at is not None:
                    delay = max(0.0, (next_at - datetime.now(timezone.utc)).total_seconds())
                try:
                    await asyncio.wait_for(self._subscription_changed.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
            except Exception:
                logger.exception("github_daily subscription scheduler failed")
                await asyncio.sleep(30)

    async def _send_subscription(self, scope: str, origin: str, accounts: list) -> None:
        """Combine due accounts into one message and honor cancellation during a fetch."""
        if not self._config.is_group_allowed(scope):
            return
        reports = []
        for account in accounts:
            try:
                result = await self._service.check_account(scope, account.username)
                report = self._service.format_result(result, compact=len(accounts) > 1)
            except Exception:
                logger.exception("github_daily subscription check failed for %s", account.username)
                report = f"{account.label} (@{account.username}) 本轮查询失败。"
            reports.append((account, report))

        active = {
            item.username.lower(): item.subscription
            for item in await self._service.list_accounts(scope)
        }
        blocks = []
        for account, report in reports:
            sub = account.subscription
            if sub and active.get(account.username.lower()) == sub:
                end = "，订阅结束" if sub.last_round == sub.ROUNDS else ""
                blocks.append(f"第 {sub.last_round}/{sub.ROUNDS} 次{end} · {report}")
        if blocks:
            message = "GitHub 订阅播报\n" + "\n\n".join(blocks)
            await self._send_report(origin, message)

    async def _send_report(self, origin: str, message: str) -> None:
        """AstrBot returns False rather than raising if no platform matches the origin."""
        delivered = await self.context.send_message(origin, MessageChain().message(message))
        if delivered is False:
            logger.warning("github_daily: 未找到匹配的消息平台，本轮播报未发送。")

    async def _monitor_loop(self) -> None:
        """Periodically check whitelisted scopes and announce meaningful changes."""
        while True:
            try:
                await asyncio.sleep(self._config.auto_check_interval_seconds)
                await self._run_auto_check()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("github_daily monitor loop failed")

    async def _run_auto_check(self) -> None:
        """Check every eligible scope once and push the results that matter."""
        targets = await self._service.auto_check_targets(self._config.is_group_allowed)
        budget_wait = self._service.rate_limit_wait_seconds()
        if budget_wait > 0:
            # Every account in every scope would be rejected right now, so skip
            # the whole round instead of spending it on guaranteed failures.
            logger.warning(
                "github_daily: 跳过本轮自动检查，GitHub 额度已用尽，预计 %s 后恢复",
                self._service.format_wait(budget_wait),
            )
            return
        for scope, umo in targets:
            results, failures = await self._service.check_all(scope, skip_subscribed=True)
            for failure in failures:
                logger.warning("automatic GitHub check failed for %s: %s", scope, failure)
            for result in results:
                try:
                    if not await self._service.should_announce(scope, result):
                        continue
                    await self._send_report(umo, self._service.format_result(result))
                except Exception:
                    logger.exception(
                        "failed to announce GitHub status for %s in scope %s",
                        result.account.username,
                        scope,
                    )

    async def _load_data(self) -> dict[str, Any]:
        """Load plugin data from AstrBot's asynchronous KV store."""
        raw = await self.get_kv_data("watch_data", {})
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                return {}
        return raw if isinstance(raw, dict) else {}

    async def _save_data(self, data: dict[str, Any]) -> None:
        """Persist plugin data to AstrBot's asynchronous KV store."""
        await self.put_kv_data("watch_data", data)

    def _is_action_allowed(self, action: str, is_admin: bool) -> bool:
        """Return whether the sender may run an action under the current config."""
        if is_admin:
            return True
        if action in SELF_MANAGED_ACTIONS:
            return self._config.allow_self_bind
        if action in PUBLIC_QUERY_ACTIONS:
            return self._config.allow_public_query
        return True  # help and unknown actions only print usage.

    @staticmethod
    def _denied_text(action: str) -> str:
        """Explain why a non-admin action was refused."""
        if action in {"add", "remove"}:
            return "当前配置不允许自助绑定 GitHub 账户，请联系管理员操作。"
        if action in PUBLIC_QUERY_ACTIONS - {"list"}:
            return "当前配置仅允许管理员查询 GitHub 状态。"
        if action == "list":
            return "当前配置仅允许管理员查看监督列表。"
        return "当前配置不允许该操作。"

    @staticmethod
    def _help_text() -> str:
        """Return command help text."""
        return (
            "GitHub 监督命令（/ghw 为 /github_watch 简写）：\n"
            "/github_watch add/a <用户名> [昵称] - 绑定自己的 GitHub 账户\n"
            "/github_watch remove/rm <用户名> - 解绑（本人或管理员）\n"
            "/github_watch list/ls - 查看监督账户和订阅到期时间\n"
            "/github_watch subscribe/sub [用户名或昵称] - 订阅本群已绑定账户，每 30 分钟推送一次，持续 12 小时\n"
            "/github_watch unsubscribe/unsub [用户名或昵称] - 取消订阅，保留绑定\n"
            "订阅或取消时省略用户名，对本群全部已绑定账户生效。\n"
            "/github_watch check/status/c/s [用户名] - 检查贡献状态\n"
            "/github_watch detail/d <用户名> [条数] - 查看指定用户最新活动的详情（默认 1 条，合并转发）\n"
            "/github_watch repo/r <owner/repo> - 查看绑定成员在该仓库的贡献\n"
            "/github_watch repos/rs <用户名或昵称> [页码] - 查看该用户提交过的仓库及贡献\n"
            "/github_watch help/h - 查看帮助\n"
            "引用一条播报消息后可发送 /ghw detail [条数] 查看活动详情，或发送 /ghw repos 查看仓库贡献。"
        )
