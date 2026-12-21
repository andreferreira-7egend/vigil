from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from vigil.config import AppConfig, resolve_secret
from vigil.sources.base import (
    AuthFlow,
    CheckResult,
    PollResult,
    SettingDef,
    SourceFieldDef,
    debounce_settings_schema,
)

if TYPE_CHECKING:
    from vigil.store import Store, StoredEvent


class VigilSource:
    name = "vigil"
    label = "Vigil messages"
    description = (
        "Receive messages from other Vigils while this server runs, even with polling off. "
        "Use a trusted network or encrypted tunnel. Anyone who can reach this port can "
        "trigger workflows unless you require a token."
    )
    auth_flow = AuthFlow()
    push = True

    def settings_schema(self) -> tuple[SettingDef, ...]:
        return (
            SettingDef(
                "host",
                "Listen on IP",
                "text",
                "Use 127.0.0.1 for local connections or a tunnel. For direct connections, "
                "enter this machine’s network IP.",
            ),
            SettingDef("port", "Message port", "number", min_value=1, max_value=65535),
            SettingDef(
                "require_token",
                "Require a shared token",
                "toggle",
                "Authenticates messages. Message text travels in cleartext.",
            ),
            SettingDef(
                "token",
                "Shared token",
                "secret",
                "Save the same random token in Environment on both machines.",
                secret_name="VIGIL_TOKEN",
                show_when={"require_token": "true"},
            ),
            *debounce_settings_schema(include_history=False),
        )

    def fields(self) -> tuple[SourceFieldDef, ...]:
        return (
            SourceFieldDef("text", "Message", "{{ event.payload.text }}", "Summarize this report"),
            SourceFieldDef("sender", "Sender", "{{ event.payload.sender }}", "Studio"),
            SourceFieldDef("thread", "Thread", "{{ event.payload.thread }}", "report"),
            SourceFieldDef("peer", "Sender IP", "{{ event.payload.peer }}", "192.0.2.10"),
            SourceFieldDef("hops", "Message hops", "{{ event.payload.hops }}", "1"),
        )

    def default_message_template(self) -> str:
        return "{{ event.payload.text }}"

    def sample_event(self) -> dict[str, Any]:
        payload = {field.key: field.sample for field in self.fields()}
        return {
            "source": self.name,
            "event_type": "message",
            "title": payload["text"],
            "author": payload["sender"],
            "url": "",
            "conversation_key": "vigil:" + payload["thread"],
            "payload": payload,
        }

    def format_event(self, event: StoredEvent) -> list[str]:
        return [str(event.payload.get("text", ""))]

    def validate_enabled(self, config: AppConfig) -> None:
        config.vigil.address()
        if config.vigil.require_token:
            resolve_secret(config, "VIGIL_TOKEN")

    def doctor(self, config: AppConfig) -> CheckResult:
        try:
            self.validate_enabled(config)
        except (RuntimeError, ValueError) as exc:
            return CheckResult(self.name, False, str(exc))
        return CheckResult(
            self.name,
            True,
            f"Valid receiver settings for {config.vigil.host} on TCP port {config.vigil.port}. "
            "Save the enabled source to listen.",
        )

    def poll(
        self,
        store: Store,
        config: AppConfig,
        *,
        since: datetime | None = None,
        dry_run: bool = False,
    ) -> PollResult:
        return PollResult(self.name)

    def hydrate_event(self, event: StoredEvent, config: AppConfig) -> None:
        return None
