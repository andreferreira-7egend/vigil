"""Self-describing intake source registry and event context formatting."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vigil.sources.ado import AdoPoller
from vigil.sources.base import (
    AuthFlow,
    CheckResult,
    PollEvent,
    PollResult,
    SettingDef,
    SettingOption,
    SourceFieldDef,
    SourcePoller,
    canonical_message,
    debounce_settings_schema,
    format_history_lines,
    source_schema_dict,
    truncate_text,
)
from vigil.sources.github import GitHubPoller
from vigil.sources.slack import SlackPoller
from vigil.sources.vigil import VigilSource

if TYPE_CHECKING:
    from vigil.store import StoredEvent

POLLERS: dict[str, SourcePoller] = {
    "github": GitHubPoller(),
    "ado": AdoPoller(),
    "slack": SlackPoller(),
    "vigil": VigilSource(),
}


def source_schemas() -> list[dict[str, Any]]:
    """Return ordered self-describing schemas for all registered sources."""
    return [source_schema_dict(poller) for poller in POLLERS.values()]


def format_event_context(
    event: StoredEvent,
    *,
    max_chars: int = 24000,
    prior_events: list[dict[str, Any]] | None = None,
) -> str:
    """Format high-signal event fields wrapped in `<untrusted_content>`."""
    msgs = event.payload.get("messages")
    grouped = [m for m in msgs if isinstance(m, dict)] if isinstance(msgs, list) else []
    lines: list[str] = [
        f"Source: {event.source}",
        f"Event Type: {event.event_type}",
        f"Occurred At: {event.occurred_at}",
        f"Author: {event.author or '(unknown)'}",
        f"Title: {event.title}",
        f"URL: {event.url}",
    ]
    if len(grouped) > 1:
        lines.append(f"Grouped Messages: {len(grouped)}")
    lines.extend(["", "<untrusted_content>"])
    poller = POLLERS.get(event.source)
    if poller is not None:
        lines.extend(poller.format_event(event))
    else:
        lines.append(truncate_text(str(event.payload), 4000))
    if len(grouped) > 1:
        lines.extend(
            format_history_lines(
                grouped,
                heading=f"Grouped Messages ({len(grouped)}, oldest to newest):",
                limit=len(grouped),
                char_limit=1000,
            )
        )
    if prior_events:
        prior_lines: list[str] = []
        for pe in prior_events[-5:]:
            summary = f"- [{pe.get('occurred_at', '')}] {pe.get('author', '')}: "
            summary += truncate_text(str(pe.get("text") or pe.get("title") or ""), 240)
            run_info = pe.get("latest_run")
            if isinstance(run_info, dict):
                run_out = truncate_text(str(run_info.get("final_output") or ""), 180)
                summary += (
                    f" -> Prior run ({run_info.get('workflow_label', '')}, "
                    f"{run_info.get('status', '')})"
                )
                if run_out:
                    summary += f": {run_out}"
            prior_lines.append(summary)
        if prior_lines:
            lines.extend(["", "Prior Vigil Activity in This Conversation:", *prior_lines])
    lines.append("</untrusted_content>")
    return truncate_text("\n".join(lines), max_chars)


__all__ = [
    "POLLERS",
    "AdoPoller",
    "AuthFlow",
    "CheckResult",
    "GitHubPoller",
    "PollEvent",
    "PollResult",
    "SettingDef",
    "SettingOption",
    "SlackPoller",
    "SourceFieldDef",
    "SourcePoller",
    "canonical_message",
    "debounce_settings_schema",
    "format_event_context",
    "format_history_lines",
    "source_schemas",
]
