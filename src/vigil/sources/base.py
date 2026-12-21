"""Shared types, metadata schemas, and protocol for intake source pollers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from vigil.config import AppConfig
    from vigil.store import Store, StoredEvent

SettingKind = Literal["toggle", "text", "number", "select", "multiselect", "tags", "secret"]
AuthKind = Literal["none", "secret", "slack_oauth"]


@dataclass(frozen=True, slots=True)
class SettingOption:
    """Selectable option for `select` or `multiselect` source settings."""

    value: str
    label: str

    def to_dict(self) -> dict[str, str]:
        return {"value": self.value, "label": self.label}


@dataclass(frozen=True, slots=True)
class SettingDef:
    """Self-describing configuration field rendered by the dashboard Sources editor."""

    key: str
    label: str
    kind: SettingKind
    description: str = ""
    placeholder: str = ""
    options: tuple[SettingOption, ...] = ()
    min_value: int | None = None
    max_value: int | None = None
    secret_name: str = ""
    advanced: bool = False
    show_when: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "description": self.description,
            "placeholder": self.placeholder,
            "options": [opt.to_dict() for opt in self.options],
            "min": self.min_value,
            "max": self.max_value,
            "secret_name": self.secret_name,
            "advanced": self.advanced,
            "show_when": self.show_when,
        }


@dataclass(frozen=True, slots=True)
class SourceFieldDef:
    """Payload field exposed to workflow mappings, conditions, and dry-run previews."""

    key: str
    label: str
    template: str
    sample: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "key": self.key,
            "label": self.label,
            "template": self.template,
            "sample": self.sample,
        }


@dataclass(frozen=True, slots=True)
class AuthFlow:
    """Describes how a source authenticates in the dashboard."""

    kind: AuthKind = "none"
    label: str = ""
    secret_name: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "label": self.label, "secret_name": self.secret_name}


@dataclass(frozen=True, slots=True)
class PollEvent:
    """Normalized intake event queued for workflows."""

    source: str
    external_id: str
    event_type: str
    title: str
    occurred_at: str
    author: str = ""
    url: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    conversation_key: str = ""


def canonical_message(
    *,
    msg_id: str,
    author: str,
    occurred_at: str,
    text: str,
    kind: str = "message",
    author_id: str = "",
    is_self: bool = False,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical message/history entry shared across all intake sources."""
    entry: dict[str, Any] = {
        "id": str(msg_id),
        "author": str(author or ""),
        "author_id": str(author_id or ""),
        "is_self": bool(is_self),
        "occurred_at": str(occurred_at or ""),
        "text": str(text or "").strip(),
        "kind": str(kind or "message"),
    }
    if meta:
        entry["meta"] = {k: v for k, v in meta.items() if v not in (None, "")}
    return entry


def debounce_settings_schema(*, include_history: bool = True) -> tuple[SettingDef, ...]:
    """Reusable intake grouping and history depth settings for source plugins."""
    fields = (
        SettingDef(
            key="debounce_seconds",
            label="Group follow-ups for (seconds)",
            kind="number",
            min_value=0,
            max_value=3600,
            description=(
                "Wait before auto-running workflows so rapid messages in the same "
                "conversation merge into one item. 0 dispatches immediately."
            ),
        ),
        SettingDef(
            key="context_messages",
            label="Previous messages to include",
            kind="number",
            min_value=0,
            max_value=50,
            description="Number of earlier conversation messages hydrated as workflow context.",
            advanced=True,
        ),
        SettingDef(
            key="max_wait_seconds",
            label="Max grouping wait cap (seconds)",
            kind="number",
            min_value=0,
            max_value=86400,
            description=(
                "Maximum total wait from the first message before releasing a grouped batch."
            ),
            advanced=True,
        ),
    )
    return tuple(s for s in fields if include_history or s.key != "context_messages")


def format_history_lines(
    entries: list[dict[str, Any]],
    *,
    heading: str = "Previous Messages:",
    limit: int = 12,
    char_limit: int = 500,
) -> list[str]:
    """Format canonical chronological history entries into readable context lines."""
    cleaned = [e for e in entries if isinstance(e, dict)]
    if not cleaned:
        return []
    lines = [heading]
    for msg in cleaned[-limit:]:
        author = str(msg.get("author") or msg.get("user") or "Unknown")
        ts = str(msg.get("occurred_at") or msg.get("created_date") or msg.get("created_at") or "")
        raw_meta = msg.get("meta")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        tags: list[str] = []
        if meta.get("state"):
            tags.append(str(meta["state"]))
        if meta.get("path"):
            loc = str(meta["path"])
            if meta.get("line"):
                loc = f"{loc}:{meta['line']}"
            tags.append(loc)
        suffix = f" [{' · '.join(tags)}]" if tags else ""
        when = f" ({ts})" if ts else ""
        body = truncate_text(str(msg.get("text") or msg.get("body") or ""), char_limit)
        lines.append(f"- {author}{when}{suffix}: {body}")
    return lines


@dataclass(slots=True)
class PollResult:
    """Outcome summary of a single source poll."""

    source: str
    events: list[PollEvent] = field(default_factory=list)
    fetched_raw: int = 0
    inserted: int = 0
    skipped: int = 0
    cursor: str | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize poll outcome for CLI JSON output."""
        return {
            "source": self.source,
            "fetched_raw": self.fetched_raw,
            "candidates": len(self.events),
            "inserted": self.inserted,
            "skipped": self.skipped,
            "cursor": self.cursor,
            "warnings": self.warnings,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Read-only readiness check result for doctor."""

    source: str
    ok: bool
    detail: str
    identity: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "ok": self.ok,
            "identity": self.identity,
            "detail": self.detail,
        }


def truncate_text(text: str, limit: int) -> str:
    """Trim whitespace and cap `text` at `limit` characters with an explicit marker."""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 15)].rstrip() + "\n... [truncated]"


class SourcePoller(Protocol):
    """Contract implemented by each intake source plugin."""

    name: str
    label: str
    description: str
    auth_flow: AuthFlow

    def settings_schema(self) -> tuple[SettingDef, ...]:
        """Return self-describing setting fields for the dashboard UI."""
        ...

    def fields(self) -> tuple[SourceFieldDef, ...]:
        """Return high-signal payload fields for workflow mappings and previews."""
        ...

    def default_message_template(self) -> str:
        """Default Jinja template extracting the main message text for this source."""
        ...

    def sample_event(self) -> dict[str, Any]:
        """Sample event payload used when testing workflows without live inbox items."""
        ...

    def format_event(self, event: StoredEvent) -> list[str]:
        """Format high-signal source fields placed inside `<untrusted_content>`."""
        ...

    def validate_enabled(self, config: AppConfig) -> None:
        """Raise ValueError when required settings are missing for an enabled source."""
        ...

    def poll(
        self,
        store: Store,
        config: AppConfig,
        *,
        since: datetime | None = None,
        dry_run: bool = False,
    ) -> PollResult:
        """Fetch and normalize new events since the stored cursor (or `since`)."""
        ...

    def doctor(self, config: AppConfig) -> CheckResult:
        """Verify credentials and API reachability without modifying state."""
        ...

    def hydrate_event(self, event: StoredEvent, config: AppConfig) -> dict[str, Any] | None:
        """Optionally refresh upstream payload/history for an existing event (e.g. after Wait)."""
        ...


def source_schema_dict(poller: SourcePoller) -> dict[str, Any]:
    """Serialize a `SourcePoller`'s self-describing metadata for the dashboard API."""
    return {
        "name": poller.name,
        "label": poller.label,
        "description": poller.description,
        "push": getattr(poller, "push", False),
        "auth_flow": poller.auth_flow.to_dict(),
        "settings": [s.to_dict() for s in poller.settings_schema()],
        "fields": [f.to_dict() for f in poller.fields()],
        "default_message_template": poller.default_message_template(),
        "sample_event": poller.sample_event(),
    }
