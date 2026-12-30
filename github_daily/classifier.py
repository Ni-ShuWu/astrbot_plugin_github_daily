"""Classify GitHub activities as coding or ordinary activity."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from .config import DEFAULT_CODE_EVENT_TYPES
from .models import REPOSITORY_SLUG_PATTERN, ActivitySummary, GitHubActivity


def filter_by_repository(
    activities: Iterable[GitHubActivity], repository: str
) -> list[GitHubActivity]:
    """Return the activities that happened in one ``owner/name`` repository."""
    target = repository.strip().lower()
    return [item for item in activities if (item.repository or "").strip().lower() == target]


def recent_activities(
    activities: Iterable[GitHubActivity], window_hours: int, now: datetime
) -> list[GitHubActivity]:
    """Return events in the check window, newest first."""
    cutoff = now - timedelta(hours=window_hours)
    return sorted(
        (item for item in activities if cutoff <= item.created_at.astimezone(timezone.utc) <= now),
        key=lambda item: item.created_at,
        reverse=True,
    )


def submitted_repositories(
    activities: Iterable[GitHubActivity], window_hours: int, now: datetime
) -> dict[str, list[GitHubActivity]]:
    """Group pushes and newly opened PRs in order of most recent submission."""
    groups: dict[str, list[GitHubActivity]] = {}
    for item in recent_activities(activities, window_hours, now):
        if not item.repository or not REPOSITORY_SLUG_PATTERN.fullmatch(item.repository):
            continue
        if item.event_type == "PushEvent" or (
            item.event_type == "PullRequestEvent" and item.action == "opened"
        ):
            groups.setdefault(item.repository.lower(), []).append(item)
    return groups


def summarize_activities(
    activities: Iterable[GitHubActivity],
    *,
    window_hours: int,
    code_event_types: Iterable[str] = DEFAULT_CODE_EVENT_TYPES,
    now: datetime | None = None,
) -> ActivitySummary:
    """Summarize activities that fall within the configured time window."""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    code_types = set(code_event_types)
    recent = recent_activities(activities, window_hours, current)
    counts = Counter(item.event_type for item in recent)
    code_count = sum(1 for item in recent if item.event_type in code_types)
    return ActivitySummary(
        total_count=len(recent),
        code_count=code_count,
        ordinary_count=len(recent) - code_count,
        event_counts=dict(counts),
        latest_activity=recent[0] if recent else None,
    )


def classify_summary(summary: ActivitySummary) -> tuple[bool, str]:
    """Return whether a summary supports a coding conclusion and its status."""
    if summary.code_count > 0:
        return True, "coding"
    if summary.total_count > 0:
        return False, "active"
    return False, "idle"
