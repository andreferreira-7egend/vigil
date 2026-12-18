"""Azure DevOps work item mention poller with CommentCount/Rev diff caching."""

from __future__ import annotations

import base64
import hashlib
import html
import re
import subprocess
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

from vigil.config import AppConfig, managed_secrets
from vigil.http_client import HttpError, HttpTransport, request_json, urllib_transport
from vigil.sources.base import (
    AuthFlow,
    CheckResult,
    PollEvent,
    PollResult,
    SettingDef,
    SourceFieldDef,
    canonical_message,
    debounce_settings_schema,
    format_history_lines,
    truncate_text,
)
from vigil.timeutil import format_iso_utc, parse_iso, resolve_since, utc_now_iso

if TYPE_CHECKING:
    from vigil.store import Store, StoredEvent

_AZ_ADO_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"
_BLOCK_TAGS = {
    "div",
    "p",
    "br",
    "li",
    "tr",
    "blockquote",
    "pre",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
}
_SKIP_TAGS = {"style", "script"}
_HTML_TAG_RE = re.compile(
    r"</?(?:div|p|br|span|a|b|strong|i|em|u|ul|ol|li|pre|code|blockquote|table|tr|td|th|h[1-6]|img|style|script|hr)\b[^>]*>",
    re.IGNORECASE,
)
_GUID_MENTION_RE = re.compile(
    r"@<([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})>"
)
_VSS_MENTION_LINK_RE = re.compile(
    r'data-vss-mention="[^"]*?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"[^>]*>\s*@?([^<]+)<',
    re.IGNORECASE,
)


class _TextExtractor(HTMLParser):
    """Extract readable plain text from Azure DevOps HTML fields."""

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip_depth = 0
        self._pre_depth = 0
        self._link_href: str | None = None
        self._link_start_idx = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if low == "pre":
            self._pre_depth += 1
        if low in _BLOCK_TAGS and self._parts and not self._parts[-1].endswith("\n"):
            self._parts.append("\n")
        if low == "li":
            self._parts.append("- ")
        elif low == "a":
            href = attr_map.get("href", "").strip()
            if href.startswith(("http://", "https://")) and "data-vss-mention" not in attr_map:
                self._link_href = href
                self._link_start_idx = len(self._parts)
        elif low == "img":
            alt = attr_map.get("alt", "").strip()
            self._parts.append(f"[image: {alt}]" if alt else "[image]")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if low == "pre":
            self._pre_depth = max(0, self._pre_depth - 1)
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
        elif low == "a" and self._link_href:
            link_text = "".join(self._parts[self._link_start_idx :]).strip()
            if link_text != self._link_href:
                self._parts.append(f" ({self._link_href})")
            self._link_href = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._pre_depth > 0:
            self._parts.append(data)
        else:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._parts)).replace("\xa0", " ")
        lines = [line.rstrip() for line in raw.splitlines()]
        cleaned: list[str] = []
        for line in lines:
            if line.strip():
                cleaned.append(line if line.startswith("  ") else line.strip())
        return "\n".join(cleaned)


def _resolve_guid_mentions(text: str, mention_map: dict[str, str] | None = None) -> str:
    if not text or not mention_map or "@<" not in text:
        return text

    def _sub(match: re.Match[str]) -> str:
        guid = match.group(1).lower()
        name = mention_map.get(guid)
        return f"@{name}" if name else match.group(0)

    return _GUID_MENTION_RE.sub(_sub, text)


def _extract_mentions_from_html(raw_html: str, mention_map: dict[str, str]) -> None:
    if not raw_html or "data-vss-mention" not in raw_html:
        return
    for match in _VSS_MENTION_LINK_RE.finditer(raw_html):
        guid = match.group(1).lower()
        name = html.unescape(match.group(2)).strip()
        if guid and name:
            mention_map.setdefault(guid, name)


def format_ado_text(
    raw: str,
    *,
    fmt: str | None = None,
    mention_map: dict[str, str] | None = None,
) -> str:
    """Format Azure DevOps HTML or Markdown text cleanly while preserving code and mentions."""
    if not raw:
        return ""
    mode = (fmt or "").strip().lower()
    is_html = mode == "html" or (mode != "markdown" and bool(_HTML_TAG_RE.search(raw)))
    if not is_html:
        return _resolve_guid_mentions(html.unescape(raw).replace("\xa0", " "), mention_map).strip()
    parser = _TextExtractor()
    parser.feed(raw)
    parser.close()
    return _resolve_guid_mentions(parser.get_text(), mention_map).strip()


def html_to_text(raw: str, *, mention_map: dict[str, str] | None = None) -> str:
    """Convert ADO HTML or markdown content to clean plain text."""
    return format_ado_text(raw, mention_map=mention_map)


def _register_identity(field: Any, mention_map: dict[str, str]) -> None:
    if isinstance(field, dict):
        uid = str(field.get("id") or "").lower()
        name = str(field.get("displayName") or field.get("uniqueName") or "").strip()
        if uid and name:
            mention_map.setdefault(uid, name)


def _build_mention_map(
    *,
    fields: dict[str, Any] | None = None,
    comments: list[dict[str, Any]] | None = None,
    my_guid: str = "",
    my_name: str = "",
) -> dict[str, str]:
    mention_map: dict[str, str] = {}
    if my_guid and my_name:
        mention_map[my_guid.lower()] = my_name
    if fields:
        for key in ("System.ChangedBy", "System.CreatedBy", "System.AssignedTo"):
            _register_identity(fields.get(key), mention_map)
        for key in (
            "System.Description",
            "Microsoft.VSTS.TCM.ReproSteps",
            "Microsoft.VSTS.Common.AcceptanceCriteria",
        ):
            _extract_mentions_from_html(str(fields.get(key) or ""), mention_map)
    for cm in comments or []:
        _register_identity(cm.get("createdBy"), mention_map)
        _register_identity(cm.get("modifiedBy"), mention_map)
        _extract_mentions_from_html(str(cm.get("renderedText") or ""), mention_map)
        _extract_mentions_from_html(str(cm.get("text") or ""), mention_map)
        for m in cm.get("mentions") or []:
            if isinstance(m, dict):
                mid = str(m.get("targetId") or m.get("artifactId") or "").lower()
                mname = str(m.get("displayName") or m.get("name") or "").strip()
                if mid and mname:
                    mention_map.setdefault(mid, mname)
    return mention_map


def _identity_id(field: Any) -> str:
    if isinstance(field, dict):
        return str(field.get("id") or "").lower()
    return ""


def _identity_name(field: Any) -> str:
    if isinstance(field, dict):
        return str(field.get("displayName") or field.get("uniqueName") or "")
    return str(field or "")


def is_guid_mentioned(text: str, user_guid: str) -> bool:
    """Detect ADO @mentions in both HTML (`data-vss-mention`) and markdown (`@<GUID>`)."""
    if not text or not user_guid:
        return False
    return user_guid.lower() in text.lower()


def comment_mentions_user(comment: dict[str, Any], user_guid: str) -> bool:
    """Check both the structured `mentions` array and raw text body."""
    target = user_guid.lower()
    for mention in comment.get("mentions") or []:
        if not isinstance(mention, dict):
            continue
        for key in ("targetId", "artifactId"):
            if str(mention.get(key) or "").lower() == target:
                return True
    return is_guid_mentioned(str(comment.get("text") or ""), target)


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _chunked(items: list[int], size: int) -> list[list[int]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


class AdoPoller:
    """Polls Azure DevOps work items changed since the cursor and detects @mentions."""

    name = "ado"
    label = "Azure DevOps"
    description = "Work item comments and description @mentions across your organization."
    auth_flow = AuthFlow(
        kind="secret",
        label="Personal access token",
        secret_name="ADO_PAT",
    )

    def __init__(self, *, transport: HttpTransport = urllib_transport) -> None:
        self._transport = transport
        self._working_auth: str | None = None

    def settings_schema(self) -> tuple[SettingDef, ...]:
        return (
            SettingDef(
                key="org",
                label="Organization",
                kind="text",
                placeholder="your-org",
                description="Organization slug from dev.azure.com/<org>.",
            ),
            SettingDef(
                key="ADO_PAT",
                label="Personal access token",
                kind="secret",
                secret_name="ADO_PAT",
                description="Token with Work Items (Read) scope.",
            ),
            SettingDef(
                key="projects",
                label="Projects filter",
                kind="tags",
                placeholder="Leave empty for all projects",
                description="Optional list of Azure DevOps project names to watch.",
            ),
            SettingDef(
                key="ignore_self",
                label="Ignore your own mentions",
                kind="toggle",
            ),
            *debounce_settings_schema(),
            SettingDef(
                key="lookback_hours",
                label="Initial lookback (hours)",
                kind="number",
                min_value=1,
                max_value=720,
                advanced=True,
            ),
            SettingDef(
                key="overlap_minutes",
                label="Cursor overlap (minutes)",
                kind="number",
                min_value=0,
                max_value=60,
                advanced=True,
            ),
            SettingDef(
                key="max_items_per_poll",
                label="Max items per poll",
                kind="number",
                min_value=1,
                max_value=500,
                advanced=True,
            ),
            SettingDef(
                key="token_env_vars",
                label="PAT secret names",
                kind="tags",
                description="Workspace secret names checked in order.",
                advanced=True,
            ),
            SettingDef(
                key="use_az_cli",
                label="Fallback to local Azure CLI token",
                kind="toggle",
                description="Use `az account get-access-token` if no PAT is saved.",
                advanced=True,
            ),
        )

    def fields(self) -> tuple[SourceFieldDef, ...]:
        return (
            SourceFieldDef("project", "Project", "{{ event.payload.project }}", "CorePlatform"),
            SourceFieldDef(
                "work_item_type", "Work item type", "{{ event.payload.work_item_type }}", "Bug"
            ),
            SourceFieldDef("state", "State", "{{ event.payload.state }}", "Active"),
            SourceFieldDef(
                "comment_text",
                "Comment text",
                "{{ event.payload.comment_text }}",
                "@you can we ship this fix in sprint 14?",
            ),
            SourceFieldDef(
                "description_text",
                "Description",
                "{{ event.payload.description_text }}",
                "Checkout API returns 502 on empty cart payloads.",
            ),
            SourceFieldDef(
                "area_path", "Area path", "{{ event.payload.area_path }}", "CorePlatform\\Checkout"
            ),
            SourceFieldDef("assigned_to", "Assigned to", "{{ event.payload.assigned_to }}", "Sam"),
            SourceFieldDef("tags", "Tags", "{{ event.payload.tags }}", "checkout, urgent"),
            SourceFieldDef(
                "repro_steps_text",
                "Repro steps",
                "{{ event.payload.repro_steps_text }}",
                "1. Open cart with zero items...",
            ),
            SourceFieldDef(
                "acceptance_criteria_text",
                "Acceptance criteria",
                "{{ event.payload.acceptance_criteria_text }}",
                "Returns 400 with validation message.",
            ),
            SourceFieldDef(
                "history",
                "Previous comments",
                "{{ previous_messages }}",
                "Chronological work item discussion before the triggering comment.",
            ),
        )

    def default_message_template(self) -> str:
        return "{{ event.payload.comment_text or event.payload.description_text or event.title }}"

    def sample_event(self) -> dict[str, Any]:
        return {
            "source": "ado",
            "event_type": "work_item_mention",
            "title": "AB#4821 Fix empty cart 502 error",
            "author": "Sam Rivera",
            "url": "https://dev.azure.com/acme/CorePlatform/_workitems/edit/4821",
            "conversation_key": "ado:acme/CorePlatform#4821",
            "payload": {
                "work_item_id": 4821,
                "project": "CorePlatform",
                "area_path": "CorePlatform\\Checkout",
                "work_item_type": "Bug",
                "state": "Active",
                "tags": ["checkout", "api"],
                "comment_text": "Can we verify if this also affects guest sessions before closing?",
                "description_text": "Checkout API returns 502 when cart items array is empty.",
                "history": [
                    canonical_message(
                        msg_id="188001",
                        author="Jordan",
                        occurred_at="2026-12-10T13:10:00Z",
                        text="Reproduced on staging with guest checkout.",
                        kind="comment",
                    )
                ],
                "messages": [
                    canonical_message(
                        msg_id="188002",
                        author="Sam Rivera",
                        occurred_at="2026-12-10T13:50:00Z",
                        text="Can we verify if this also affects guest sessions before closing?",
                        kind="comment",
                    )
                ],
            },
        }

    def format_event(self, event: StoredEvent) -> list[str]:
        p = event.payload
        meta_parts = [f"Project: {p.get('project', '')}", f"Area: {p.get('area_path', '')}"]
        if p.get("iteration_path"):
            meta_parts.append(f"Iteration: {p.get('iteration_path')}")
        lines: list[str] = [
            " | ".join(meta_parts),
            f"Type: {p.get('work_item_type', '')} | State: {p.get('state', '')}",
        ]
        tags = p.get("tags")
        if isinstance(tags, list) and tags:
            lines.append("Tags: " + ", ".join(str(t) for t in tags[:12]))

        desc_text = str(p.get("description_text") or "")
        repro_text = str(p.get("repro_steps_text") or "")
        ac_text = str(p.get("acceptance_criteria_text") or "")
        if desc_text:
            lines.extend(["Work Item Description:", truncate_text(desc_text, 3500)])
        if repro_text and repro_text != desc_text:
            lines.extend(["Repro Steps:", truncate_text(repro_text, 2500)])
        if ac_text:
            lines.extend(["Acceptance Criteria:", truncate_text(ac_text, 2500)])

        history = p.get("history")
        if isinstance(history, list) and history:
            lines.extend(format_history_lines(history, heading="Previous Comments:", limit=10))
        else:
            recent = p.get("recent_comments") or []
            if isinstance(recent, list) and recent:
                lines.append("Recent Comments:")
                for cm in recent[:5]:
                    if isinstance(cm, dict):
                        lines.append(
                            f"- {cm.get('author', '')} ({cm.get('created_date', '')}): "
                            f"{truncate_text(str(cm.get('text', '')), 500)}"
                        )

        msgs = p.get("messages")
        if not (isinstance(msgs, list) and len(msgs) > 1) and p.get("comment_text"):
            lines.extend(["Triggering Comment:", truncate_text(str(p["comment_text"]), 3500)])
        return lines

    def validate_enabled(self, config: AppConfig) -> None:
        if not config.ado.org.strip():
            raise ValueError("Enter your Azure DevOps organization before enabling this source")

    def _candidate_auth_headers(self, config: AppConfig) -> list[tuple[str, str]]:
        candidates: list[tuple[str, str]] = []
        secrets = managed_secrets(config)
        for var in config.ado.token_env_vars:
            val = secrets.get(var)
            if val:
                encoded = base64.b64encode(f":{val.strip()}".encode()).decode()
                candidates.append((var, f"Basic {encoded}"))
        if config.ado.use_az_cli:
            proc = subprocess.run(
                [
                    "az",
                    "account",
                    "get-access-token",
                    "--resource",
                    _AZ_ADO_RESOURCE,
                    "--query",
                    "accessToken",
                    "-o",
                    "tsv",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                candidates.append(("az-cli", f"Bearer {proc.stdout.strip()}"))
        return candidates

    def _request(
        self,
        url: str,
        config: AppConfig,
        *,
        method: str = "GET",
        json_body: Any = None,
    ) -> Any:
        candidates = self._candidate_auth_headers(config)
        candidates.sort(key=lambda pair: pair[1] != self._working_auth)
        if not candidates:
            envs = ", ".join(config.ado.token_env_vars)
            raise RuntimeError(f"Save an Azure DevOps PAT in Sources or Environment ({envs})")

        last_err: HttpError | None = None
        for _, auth_header in candidates:
            try:
                resp = request_json(
                    url,
                    method=method,
                    headers={"Authorization": auth_header, "Accept": "application/json"},
                    json_body=json_body,
                    timeout=30.0,
                    transport=self._transport,
                )
                self._working_auth = auth_header
                return resp.json()
            except HttpError as err:
                if err.status in (401, 403):
                    last_err = err
                    continue
                raise
        assert last_err is not None
        raise last_err

    def _get_me(self, config: AppConfig) -> tuple[str, str]:
        if not config.ado.org.strip():
            raise ValueError("Enter your Azure DevOps organization")
        url = (
            f"https://dev.azure.com/{config.ado.org}/_apis/connectionData?api-version=7.1-preview.1"
        )
        data = self._request(url, config)
        user = data.get("authenticatedUser") or {}
        uid = str(user.get("id") or "").lower()
        name = str(user.get("providerDisplayName") or "")
        if not uid:
            raise RuntimeError("Azure DevOps connectionData did not return authenticatedUser.id")
        return uid, name

    def doctor(self, config: AppConfig) -> CheckResult:
        """Verify Azure DevOps authentication and user identity."""
        try:
            uid, name = self._get_me(config)
        except Exception as err:
            return CheckResult(source=self.name, ok=False, detail=str(err))
        return CheckResult(
            source=self.name,
            ok=True,
            identity=f"{name} ({uid})",
            detail=f"Connected to org {config.ado.org} as {name}",
        )

    def poll(
        self,
        store: Store,
        config: AppConfig,
        *,
        since: datetime | None = None,
        dry_run: bool = False,
    ) -> PollResult:
        """Query recently changed ADO work items, diff against cache, and capture @mentions."""
        result = PollResult(source=self.name)
        try:
            my_guid, my_name = self._get_me(config)
        except Exception as err:
            result.error = str(err)
            return result

        cursor_row = store.get_cursor(self.name)
        cursor_iso = cursor_row[0] if cursor_row else None
        since_dt = resolve_since(
            since,
            cursor_iso,
            lookback_hours=config.ado.lookback_hours,
            overlap_minutes=config.ado.overlap_minutes,
        )
        since_iso = format_iso_utc(since_dt)

        wiql = self._build_wiql(since_iso, config.ado.projects)
        wiql_url = (
            f"https://dev.azure.com/{config.ado.org}/_apis/wit/wiql"
            f"?api-version=7.1&timePrecision=true&$top={config.ado.max_items_per_poll}"
        )
        try:
            wiql_resp = self._request(wiql_url, config, method="POST", json_body={"query": wiql})
        except Exception as err:
            result.error = f"ADO WIQL query failed: {err}"
            return result

        ids = [int(row["id"]) for row in (wiql_resp.get("workItems") or []) if "id" in row]
        result.fetched_raw = len(ids)
        if not ids:
            next_cursor = cursor_iso or utc_now_iso()
            result.cursor = next_cursor
            if not dry_run:
                store.set_cursor(self.name, next_cursor, {"user_id": my_guid, "name": my_name})
            return result

        items = self._fetch_batch(ids, config)
        comment_targets: list[tuple[int, str]] = []
        cached_by_id: dict[int, AdoItemState | None] = {}
        for item in items:
            fields = item.get("fields") or {}
            wid = int(item["id"])
            project = str(fields.get("System.TeamProject") or "")
            rev = int(fields.get("System.Rev") or 0)
            comment_count = int(fields.get("System.CommentCount") or 0)
            cached = store.get_ado_item(wid)
            cached_by_id[wid] = cached
            if comment_count > 0 and (
                cached is None or comment_count > cached.comment_count or rev > cached.rev
            ):
                comment_targets.append((wid, project))

        fetched_comments: dict[int, list[dict[str, Any]]] = {}
        failed_comment_ids: set[int] = set()
        if comment_targets:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {
                    wid: pool.submit(self._fetch_comments, project, wid, config)
                    for wid, project in comment_targets
                }
                for wid, future in futures.items():
                    try:
                        fetched_comments[wid] = future.result()
                    except HttpError as err:
                        failed_comment_ids.add(wid)
                        result.warnings.append(f"AB#{wid} comments failed: {err}")

        events: list[PollEvent] = []
        max_changed_dt = parse_iso(cursor_iso or since_iso)
        max_changed = format_iso_utc(max_changed_dt)
        failed_changed_dts: list[datetime] = []
        context_limit = max(0, config.ado.context_messages)

        for item in items:
            fields = item.get("fields") or {}
            wid = int(item["id"])
            project = str(fields.get("System.TeamProject") or "")
            rev = int(fields.get("System.Rev") or 0)
            comment_count = int(fields.get("System.CommentCount") or 0)
            changed_date = str(fields.get("System.ChangedDate") or "")
            changed_dt = parse_iso(changed_date) if changed_date else None
            if wid in failed_comment_ids and changed_dt is not None:
                failed_changed_dts.append(changed_dt)
            elif changed_dt is not None and changed_dt > max_changed_dt:
                max_changed_dt = changed_dt
                max_changed = format_iso_utc(changed_dt)

            comments = fetched_comments.get(wid) or []
            mention_map = _build_mention_map(
                fields=fields,
                comments=comments,
                my_guid=my_guid,
                my_name=my_name,
            )

            desc = str(fields.get("System.Description") or "")
            repro = str(fields.get("Microsoft.VSTS.TCM.ReproSteps") or "")
            ac = str(fields.get("Microsoft.VSTS.Common.AcceptanceCriteria") or "")
            body_blob = desc if not (repro or ac) else f"{desc}\x00{repro}\x00{ac}"
            desc_hash = _hash_text(body_blob)
            cached = cached_by_id.get(wid)
            changed_by_id = _identity_id(fields.get("System.ChangedBy"))
            item_url = (
                f"https://dev.azure.com/{config.ado.org}/{urllib.parse.quote(project)}"
                f"/_workitems/edit/{wid}"
            )
            conv_key = f"ado:{config.ado.org}/{project}#{wid}"
            base_summary = _summarize_work_item(wid, fields, item_url, mention_map=mention_map)
            summarized_comments = [
                _summarize_comment(cm, mention_map=mention_map) for cm in comments
            ]
            recent_context = summarized_comments[:10]

            occurred_at_iso = (
                format_iso_utc(changed_dt) if changed_dt is not None else utc_now_iso()
            )
            desc_mentions_me = (
                is_guid_mentioned(desc, my_guid)
                or is_guid_mentioned(repro, my_guid)
                or is_guid_mentioned(ac, my_guid)
            )
            if (
                (cached is None or cached.description_hash != desc_hash)
                and desc_mentions_me
                and not (config.ado.ignore_self and changed_by_id == my_guid)
            ):
                desc_history = _build_canonical_history(
                    summarized_comments, exclude_comment_id=None, limit=context_limit
                )
                desc_author = _identity_name(fields.get("System.ChangedBy"))
                desc_body = (
                    base_summary["description_text"] or base_summary["acceptance_criteria_text"]
                )
                events.append(
                    PollEvent(
                        source=self.name,
                        external_id=f"desc:{wid}:{desc_hash}",
                        event_type="work_item_description_mention",
                        title=f"AB#{wid} {fields.get('System.Title', '')}",
                        author=desc_author,
                        url=item_url,
                        occurred_at=occurred_at_iso,
                        conversation_key=conv_key,
                        payload={
                            **base_summary,
                            "recent_comments": recent_context,
                            "history": desc_history,
                            "messages": [
                                canonical_message(
                                    msg_id=f"desc:{wid}:{desc_hash}",
                                    author=desc_author,
                                    occurred_at=occurred_at_iso,
                                    text=desc_body,
                                    kind="description",
                                )
                            ],
                        },
                    )
                )

            if wid in fetched_comments:
                # Process mentions chronologically (oldest to newest) so bursts coalesce in order.
                ordered_comments = list(reversed(comments))
                for cm in ordered_comments:
                    if not comment_mentions_user(cm, my_guid):
                        continue
                    cm_author_id = _identity_id(cm.get("createdBy")) or _identity_id(
                        cm.get("modifiedBy")
                    )
                    if config.ado.ignore_self and cm_author_id == my_guid:
                        continue
                    cm_id = int(cm["id"])
                    cm_raw = str(cm.get("text") or "")
                    cm_fmt = str(cm.get("format") or "") or None
                    cm_text = format_ado_text(cm_raw, fmt=cm_fmt, mention_map=mention_map)
                    cm_occurred = str(
                        cm.get("modifiedDate")
                        or cm.get("createdDate")
                        or changed_date
                        or utc_now_iso()
                    )
                    cm_dt = parse_iso(cm_occurred)
                    if cm_dt < since_dt:
                        continue
                    cm_iso = format_iso_utc(cm_dt)
                    cm_author = _identity_name(cm.get("createdBy"))
                    cm_history = _build_canonical_history(
                        summarized_comments,
                        exclude_comment_id=cm_id,
                        up_to_iso=cm_iso,
                        limit=context_limit,
                    )
                    events.append(
                        PollEvent(
                            source=self.name,
                            external_id=f"comment:{wid}:{cm_id}",
                            event_type="work_item_mention",
                            title=f"AB#{wid} {fields.get('System.Title', '')}",
                            author=cm_author,
                            url=item_url,
                            occurred_at=cm_iso,
                            conversation_key=conv_key,
                            payload={
                                **base_summary,
                                "comment_id": cm_id,
                                "comment_text": cm_text,
                                "comment_raw": cm_raw,
                                "recent_comments": recent_context,
                                "history": cm_history,
                                "messages": [
                                    canonical_message(
                                        msg_id=str(cm_id),
                                        author=cm_author,
                                        author_id=cm_author_id,
                                        occurred_at=cm_iso,
                                        text=cm_text,
                                        kind="comment",
                                    )
                                ],
                            },
                        )
                    )

            # Only cache state when comment hydration succeeded so transient 5xx retries next poll.
            if not dry_run and wid not in failed_comment_ids:
                from vigil.store import AdoItemState

                store.upsert_ado_item(
                    AdoItemState(
                        work_item_id=wid,
                        project=project,
                        rev=rev,
                        comment_count=comment_count,
                        description_hash=desc_hash,
                        changed_date=changed_date,
                    )
                )

        if failed_changed_dts:
            earliest_failed_dt = min(failed_changed_dts)
            if earliest_failed_dt < max_changed_dt:
                max_changed_dt = earliest_failed_dt
                max_changed = format_iso_utc(earliest_failed_dt)

        result.events = events
        result.cursor = max_changed
        if not dry_run:
            debounce_secs, max_wait_secs = config.source_debounce(self.name)
            inserted, skipped = store.record_events(
                events,
                debounce_seconds=debounce_secs,
                max_wait_seconds=max_wait_secs,
            )
            result.inserted = inserted
            result.skipped = skipped
            store.set_cursor(self.name, max_changed, {"user_id": my_guid, "name": my_name})
        return result

    def hydrate_event(self, event: StoredEvent, config: AppConfig) -> dict[str, Any] | None:
        """Re-fetch work item fields and comments for an existing Azure DevOps event."""
        p = dict(event.payload)
        wid_raw = p.get("work_item_id")
        project = str(p.get("project") or "")
        if not wid_raw or not project:
            return None
        wid = int(wid_raw)
        my_guid, my_name = self._get_me(config)
        batch = self._fetch_batch([wid], config)
        fields = (batch[0].get("fields") or {}) if batch else {}
        comments = self._fetch_comments(project, wid, config)
        mention_map = _build_mention_map(
            fields=fields, comments=comments, my_guid=my_guid, my_name=my_name
        )
        item_url = str(p.get("url") or event.url)
        if fields:
            p.update(_summarize_work_item(wid, fields, item_url, mention_map=mention_map))

        summarized = [_summarize_comment(cm, mention_map=mention_map) for cm in comments]
        p["recent_comments"] = summarized[:10]

        existing_msgs = [dict(m) for m in (p.get("messages") or []) if isinstance(m, dict)]
        known_ids = {str(m.get("id") or "") for m in existing_msgs if m.get("id")}
        baseline_ts = max(
            (str(m.get("occurred_at") or "") for m in existing_msgs),
            default=event.occurred_at,
        )
        baseline_dt = parse_iso(baseline_ts) if baseline_ts else None

        for cm in reversed(comments):
            cid = str(cm.get("id") or "")
            if not cid or cid in known_ids:
                continue
            cm_author_id = _identity_id(cm.get("createdBy")) or _identity_id(cm.get("modifiedBy"))
            if config.ado.ignore_self and cm_author_id == my_guid:
                continue
            cm_ts = str(cm.get("modifiedDate") or cm.get("createdDate") or "")
            cm_dt = parse_iso(cm_ts) if cm_ts else None
            if baseline_dt is not None and cm_dt is not None and cm_dt <= baseline_dt:
                continue
            cm_text = format_ado_text(
                str(cm.get("text") or ""),
                fmt=str(cm.get("format") or "") or None,
                mention_map=mention_map,
            )
            if not cm_text:
                continue
            known_ids.add(cid)
            existing_msgs.append(
                canonical_message(
                    msg_id=cid,
                    author=_identity_name(cm.get("createdBy")),
                    author_id=cm_author_id,
                    occurred_at=format_iso_utc(cm_dt) if cm_dt is not None else cm_ts,
                    text=cm_text,
                    kind="comment",
                )
            )

        raw_history = _build_canonical_history(
            summarized,
            exclude_comment_id=p.get("comment_id"),
            limit=max(10, config.ado.context_messages),
        )
        p["history"] = [h for h in raw_history if not h.get("id") or str(h["id"]) not in known_ids]
        if existing_msgs:
            existing_msgs.sort(key=lambda m: str(m.get("occurred_at") or ""))
            p["messages"] = existing_msgs
            if len(existing_msgs) > 1:
                p["comment_text"] = "\n\n".join(
                    str(m.get("text") or "") for m in existing_msgs if m.get("text")
                )
        return p

    def _build_wiql(self, since_iso: str, projects: tuple[str, ...]) -> str:
        clauses = [f"[System.ChangedDate] >= '{since_iso}'"]
        if projects:
            quoted = ", ".join("'" + p.replace("'", "''") + "'" for p in projects)
            clauses.append(f"[System.TeamProject] IN ({quoted})")
        where = " AND ".join(clauses)
        return f"SELECT [System.Id] FROM WorkItems WHERE {where} ORDER BY [System.ChangedDate] DESC"

    def _fetch_batch(self, ids: list[int], config: AppConfig) -> list[dict[str, Any]]:
        url = f"https://dev.azure.com/{config.ado.org}/_apis/wit/workitemsbatch?api-version=7.1"
        fields = [
            "System.Id",
            "System.TeamProject",
            "System.AreaPath",
            "System.IterationPath",
            "System.WorkItemType",
            "System.Title",
            "System.State",
            "System.Tags",
            "System.Parent",
            "System.ChangedDate",
            "System.ChangedBy",
            "System.CreatedBy",
            "System.AssignedTo",
            "System.CommentCount",
            "System.Rev",
            "System.Description",
            "Microsoft.VSTS.TCM.ReproSteps",
            "Microsoft.VSTS.Common.AcceptanceCriteria",
        ]
        results: list[dict[str, Any]] = []
        for chunk in _chunked(ids, 200):
            data = self._request(
                url,
                config,
                method="POST",
                json_body={"ids": chunk, "fields": fields},
            )
            results.extend(data.get("value") or [])
        return results

    def _fetch_comments(
        self,
        project: str,
        wid: int,
        config: AppConfig,
    ) -> list[dict[str, Any]]:
        url = (
            f"https://dev.azure.com/{config.ado.org}/{urllib.parse.quote(project)}"
            f"/_apis/wit/workItems/{wid}/comments"
            "?api-version=7.1-preview.4&$top=50&order=desc&$expand=renderedText"
        )
        data = self._request(url, config)
        return list(data.get("comments") or [])


def _summarize_work_item(
    wid: int,
    fields: dict[str, Any],
    url: str,
    *,
    mention_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    desc_text = format_ado_text(
        str(fields.get("System.Description") or ""), mention_map=mention_map
    )
    repro_text = format_ado_text(
        str(fields.get("Microsoft.VSTS.TCM.ReproSteps") or ""), mention_map=mention_map
    )
    ac_text = format_ado_text(
        str(fields.get("Microsoft.VSTS.Common.AcceptanceCriteria") or ""), mention_map=mention_map
    )
    raw_tags = str(fields.get("System.Tags") or "")
    tags = [t.strip() for t in raw_tags.split(";") if t.strip()]
    return {
        "work_item_id": wid,
        "project": str(fields.get("System.TeamProject") or ""),
        "area_path": str(fields.get("System.AreaPath") or ""),
        "iteration_path": str(fields.get("System.IterationPath") or ""),
        "work_item_type": str(fields.get("System.WorkItemType") or ""),
        "state": str(fields.get("System.State") or ""),
        "title": str(fields.get("System.Title") or ""),
        "tags": tags,
        "parent_id": fields.get("System.Parent"),
        "assigned_to": _identity_name(fields.get("System.AssignedTo")),
        "created_by": _identity_name(fields.get("System.CreatedBy")),
        "changed_by": _identity_name(fields.get("System.ChangedBy")),
        "changed_date": str(fields.get("System.ChangedDate") or ""),
        "description_text": desc_text or repro_text,
        "repro_steps_text": repro_text,
        "acceptance_criteria_text": ac_text,
        "url": url,
    }


def _summarize_comment(
    cm: dict[str, Any],
    *,
    mention_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    fmt = str(cm.get("format") or "") or None
    return {
        "id": cm.get("id"),
        "author": _identity_name(cm.get("createdBy")),
        "author_id": _identity_id(cm.get("createdBy")),
        "created_date": cm.get("createdDate") or "",
        "modified_date": cm.get("modifiedDate") or "",
        "text": format_ado_text(str(cm.get("text") or ""), fmt=fmt, mention_map=mention_map),
    }


def _build_canonical_history(
    summarized_comments: list[dict[str, Any]],
    *,
    exclude_comment_id: Any = None,
    up_to_iso: str = "",
    limit: int = 10,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    exclude_str = str(exclude_comment_id) if exclude_comment_id is not None else ""
    cutoff_dt = parse_iso(up_to_iso) if up_to_iso else None
    chronological = list(reversed(summarized_comments))
    entries: list[dict[str, Any]] = []
    for cm in chronological:
        cid = str(cm.get("id") or "")
        if exclude_str and cid == exclude_str:
            continue
        ts = str(cm.get("created_date") or cm.get("modified_date") or "")
        if cutoff_dt is not None and ts:
            try:
                if parse_iso(ts) > cutoff_dt:
                    continue
            except ValueError:
                pass
        text = str(cm.get("text") or "").strip()
        if not text:
            continue
        entries.append(
            canonical_message(
                msg_id=cid,
                author=str(cm.get("author") or ""),
                author_id=str(cm.get("author_id") or ""),
                occurred_at=ts,
                text=text,
                kind="comment",
            )
        )
    entries.sort(key=lambda m: str(m.get("occurred_at") or ""))
    return entries[-limit:]
