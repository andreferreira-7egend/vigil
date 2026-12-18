"""GitHub PR review and mention poller."""

from __future__ import annotations

import re
import subprocess
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from vigil.config import AppConfig, managed_secrets
from vigil.http_client import HttpError, HttpTransport, request_json, urllib_transport
from vigil.sources.base import (
    AuthFlow,
    CheckResult,
    PollEvent,
    PollResult,
    SettingDef,
    SettingOption,
    SourceFieldDef,
    canonical_message,
    debounce_settings_schema,
    format_history_lines,
    truncate_text,
)
from vigil.timeutil import format_iso_utc, resolve_since, utc_now_iso

if TYPE_CHECKING:
    from vigil.store import Store, StoredEvent

_API_BASE = "https://api.github.com"
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_LAST_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="last"')
_SUBJECT_RE = re.compile(r"/repos/([^/]+/[^/]+)/(pulls|issues)/(\d+)$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _clean_github_markdown(text: str) -> str:
    """Strip noisy HTML comments outside fenced code blocks while preserving Markdown."""
    if not text or "<!--" not in text:
        return text.strip()
    parts = re.split(r"(```.*?```)", text, flags=re.DOTALL)
    cleaned_parts = [
        part if part.startswith("```") else _HTML_COMMENT_RE.sub("", part) for part in parts
    ]
    cleaned = "".join(cleaned_parts)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _trim_diff_hunk(hunk: str, max_lines: int = 10) -> str:
    if not hunk:
        return ""
    lines = hunk.splitlines()
    if len(lines) <= max_lines:
        return hunk.strip()
    return "\n".join([lines[0], "...", *lines[-(max_lines - 1) :]]).strip()


def resolve_gh_cli_token() -> str:
    """Resolve a GitHub token from local `gh auth token` when explicitly opted in."""
    proc = subprocess.run(
        ["gh", "auth", "token"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = proc.stderr.strip() or "run `gh auth login`"
        raise RuntimeError(f"Unable to resolve GitHub token via gh CLI: {detail}")
    return proc.stdout.strip()


class GitHubPoller:
    """Polls GitHub /notifications and open PR review queues."""

    name = "github"
    label = "GitHub"
    description = "Pull request review requests, mentions, and issue comments."
    auth_flow = AuthFlow(
        kind="secret",
        label="Personal access token",
        secret_name="GITHUB_TOKEN",
    )

    def __init__(
        self,
        *,
        transport: HttpTransport = urllib_transport,
        token_provider: Callable[[], str] | None = None,
    ) -> None:
        self._transport = transport
        self._token_provider = token_provider

    def settings_schema(self) -> tuple[SettingDef, ...]:
        return (
            SettingDef(
                key="GITHUB_TOKEN",
                label="Access token",
                kind="secret",
                secret_name="GITHUB_TOKEN",
                description="Token with notifications and repository read scope.",
                placeholder="ghp_... or github_pat_...",
            ),
            SettingDef(
                key="reasons",
                label="Notification reasons",
                kind="multiselect",
                description="Only collect GitHub notifications matching these reasons.",
                options=(
                    SettingOption("review_requested", "Review requested"),
                    SettingOption("mention", "Mention"),
                    SettingOption("comment", "Comment"),
                    SettingOption("author", "Author"),
                    SettingOption("assign", "Assigned"),
                    SettingOption("team_mention", "Team mention"),
                    SettingOption("state_change", "State change"),
                ),
            ),
            SettingDef(
                key="subject_types",
                label="Item types",
                kind="multiselect",
                options=(
                    SettingOption("PullRequest", "Pull requests"),
                    SettingOption("Issue", "Issues"),
                    SettingOption("Discussion", "Discussions"),
                ),
            ),
            SettingDef(
                key="include_review_search",
                label="Include open review search",
                kind="toggle",
                description="Also search open PRs requesting your review or mentioning you.",
            ),
            SettingDef(
                key="ignore_self",
                label="Ignore your own comments",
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
                key="max_pages",
                label="Max notification pages",
                kind="number",
                min_value=1,
                max_value=20,
                advanced=True,
            ),
            SettingDef(
                key="use_gh_cli",
                label="Fallback to local gh CLI token",
                kind="toggle",
                description="Use `gh auth token` if no workspace token is saved.",
                advanced=True,
            ),
        )

    def fields(self) -> tuple[SourceFieldDef, ...]:
        return (
            SourceFieldDef("repo", "Repository", "{{ event.payload.repo }}", "acme/api"),
            SourceFieldDef("reason", "Reason", "{{ event.payload.reason }}", "review_requested"),
            SourceFieldDef(
                "latest_comment",
                "Latest comment",
                "{{ event.payload.latest_comment.body }}",
                "Could you double-check the migration rollback?",
            ),
            SourceFieldDef(
                "body",
                "Description body",
                "{{ event.payload.body }}",
                "Refactors retry handling for webhook delivery.",
            ),
            SourceFieldDef("draft", "Is draft PR", "{{ event.payload.draft }}", "False"),
            SourceFieldDef(
                "head_ref", "Source branch", "{{ event.payload.head_ref }}", "fix/retry"
            ),
            SourceFieldDef("base_ref", "Target branch", "{{ event.payload.base_ref }}", "main"),
            SourceFieldDef("state", "State", "{{ event.payload.state }}", "open"),
            SourceFieldDef("labels", "Labels", "{{ event.payload.labels }}", "bug, high-priority"),
            SourceFieldDef(
                "history",
                "Previous comments",
                "{{ previous_messages }}",
                "Chronological PR/issue comments and reviews before the latest message.",
            ),
        )

    def default_message_template(self) -> str:
        return "{{ event.payload.latest_comment.body or event.payload.body or event.title }}"

    def sample_event(self) -> dict[str, Any]:
        return {
            "source": "github",
            "event_type": "pr_review",
            "title": "[acme/api] Fix retry backoff on webhook timeouts",
            "author": "alex",
            "url": "https://github.com/acme/api/pull/412",
            "conversation_key": "github:acme/api#412",
            "payload": {
                "repo": "acme/api",
                "repo_ref": "acme/api#412",
                "number": 412,
                "subject_type": "PullRequest",
                "reason": "review_requested",
                "draft": False,
                "state": "open",
                "labels": ["reliability"],
                "base_ref": "main",
                "head_ref": "fix/webhook-backoff",
                "body": "Adds jittered exponential backoff when webhook endpoints time out.",
                "latest_comment": {
                    "id": 9002,
                    "user": "alex",
                    "body": "Could you check if the 30s cap looks right for production?",
                    "created_at": "2026-12-10T11:00:00Z",
                },
                "history": [
                    canonical_message(
                        msg_id="9001",
                        author="maya",
                        occurred_at="2026-12-10T10:30:00Z",
                        text="Looks solid, left one question on the backoff ceiling.",
                        kind="review",
                    )
                ],
                "messages": [
                    canonical_message(
                        msg_id="9002",
                        author="alex",
                        occurred_at="2026-12-10T11:00:00Z",
                        text="Could you check if the 30s cap looks right for production?",
                        kind="comment",
                    )
                ],
            },
        }

    def format_event(self, event: StoredEvent) -> list[str]:
        p = event.payload
        is_pr = p.get("subject_type") == "PullRequest" or bool(
            p.get("head_ref") or p.get("base_ref")
        )
        header_parts = [
            f"Repo: {p.get('repo', '')}",
            f"Type: {p.get('subject_type', 'PullRequest' if is_pr else 'Issue')}",
            f"Reason: {p.get('reason', '')}",
        ]
        if p.get("state"):
            header_parts.append(f"State: {p.get('state')}")
        if is_pr:
            header_parts.append(f"Draft: {p.get('draft', False)}")
        lines: list[str] = [" | ".join(header_parts)]

        labels = p.get("labels")
        if isinstance(labels, list) and labels:
            lines.append("Labels: " + ", ".join(str(lb) for lb in labels[:10]))

        if is_pr:
            if p.get("head_ref") or p.get("base_ref"):
                lines.append(f"Branch: {p.get('head_ref', '')} -> {p.get('base_ref', '')}")
            if p.get("changed_files_count") is not None:
                lines.append(
                    f"Changes: {p.get('changed_files_count', '?')} files "
                    f"(+{p.get('additions', '?')}/-{p.get('deletions', '?')})"
                )
            files = [str(f.get("filename")) for f in (p.get("files") or []) if isinstance(f, dict)]
            if files:
                lines.append("Files: " + ", ".join(files[:15]))

        body_text = _clean_github_markdown(str(p.get("body") or ""))
        if body_text:
            lines.extend(["Body:", truncate_text(body_text, 3000)])

        reviews = [
            rv
            for rv in (p.get("reviews") or [])
            if isinstance(rv, dict) and (rv.get("state") or rv.get("body"))
        ]
        if reviews:
            lines.append("Reviews:")
            for rv in reviews[-6:]:
                state = str(rv.get("state") or "")
                rv_body = _clean_github_markdown(str(rv.get("body") or ""))
                snippet = f": {truncate_text(rv_body, 300)}" if rv_body else ""
                lines.append(f"- {rv.get('user', '')} [{state}]{snippet}")

        history = p.get("history")
        if isinstance(history, list) and history:
            lines.extend(format_history_lines(history, heading="Previous Comments:", limit=10))
        else:
            for label, key in (
                ("Review Comments", "review_comments"),
                ("Issue Comments", "issue_comments"),
            ):
                entries = p.get(key) or []
                if isinstance(entries, list) and entries:
                    lines.append(f"{label}:")
                    for cm in entries[-5:]:
                        if isinstance(cm, dict):
                            loc = _format_comment_location(cm)
                            lines.append(
                                f"- {cm.get('user', '')}{loc}: "
                                f"{truncate_text(str(cm.get('body', '')), 400)}"
                            )

        msgs = p.get("messages")
        latest_cm = p.get("latest_comment")
        if not (isinstance(msgs, list) and len(msgs) > 1) and isinstance(latest_cm, dict):
            cm_body = _clean_github_markdown(str(latest_cm.get("body") or ""))
            if cm_body:
                loc = _format_comment_location(latest_cm)
                lines.append(f"Latest Comment ({latest_cm.get('user', '')}{loc}):")
                if latest_cm.get("diff_hunk"):
                    lines.append(
                        "```diff\n" + _trim_diff_hunk(str(latest_cm["diff_hunk"]), 8) + "\n```"
                    )
                lines.append(truncate_text(cm_body, 2000))
        return lines

    def validate_enabled(self, config: AppConfig) -> None:
        del config

    def _token(self, config: AppConfig) -> str:
        secrets = managed_secrets(config)
        key = secrets.get("GITHUB_TOKEN") or secrets.get("GH_TOKEN")
        if key:
            return key
        if self._token_provider is not None:
            return str(self._token_provider())
        if config.github.use_gh_cli:
            return resolve_gh_cli_token()
        raise RuntimeError("Save GITHUB_TOKEN in Sources or Environment first")

    def _headers(self, token: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "vigil/0.1",
        }
        if extra:
            hdrs.update(extra)
        return hdrs

    def _get_json(
        self,
        url: str,
        token: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        resp = request_json(
            url,
            headers=self._headers(token, extra_headers),
            transport=self._transport,
        )
        if resp.status == 304:
            return 304, resp.headers, None
        return resp.status, resp.headers, resp.json()

    def doctor(self, config: AppConfig) -> CheckResult:
        """Check GitHub authentication and token scopes."""
        try:
            token = self._token(config)
            _, hdrs, user = self._get_json(f"{_API_BASE}/user", token)
        except Exception as err:
            return CheckResult(source=self.name, ok=False, detail=str(err))
        login = str(user.get("login", ""))
        scopes = hdrs.get("x-oauth-scopes", "")
        return CheckResult(
            source=self.name,
            ok=True,
            identity=login,
            detail=f"Authenticated as {login} (scopes: {scopes or 'fine-grained'})",
        )

    def poll(
        self,
        store: Store,
        config: AppConfig,
        *,
        since: datetime | None = None,
        dry_run: bool = False,
    ) -> PollResult:
        """Fetch GitHub notifications + open review requests and hydrate PR/issue context."""
        result = PollResult(source=self.name)
        try:
            token = self._token(config)
            _, _, user = self._get_json(f"{_API_BASE}/user", token)
            login = str(user.get("login", ""))
        except Exception as err:
            result.error = str(err)
            return result

        cursor_row = store.get_cursor(self.name)
        cursor_iso = cursor_row[0] if cursor_row else None
        cursor_meta = cursor_row[1] if cursor_row else {}
        since_dt = resolve_since(since, cursor_iso, lookback_hours=config.github.lookback_hours)
        since_iso = format_iso_utc(since_dt)

        extra_headers: dict[str, str] = {}
        # Only honor If-Modified-Since on incremental runs (not explicit --since overrides).
        if since is None and cursor_meta.get("last_modified"):
            extra_headers["If-Modified-Since"] = str(cursor_meta["last_modified"])

        notifications, last_modified, warnings = self._fetch_notifications(
            token, since_iso, extra_headers, max_pages=config.github.max_pages
        )
        result.warnings.extend(warnings)
        result.fetched_raw += len(notifications)

        events: list[PollEvent] = []
        seen_prs: dict[str, str] = {}
        max_updated = cursor_iso or since_iso

        allowed_reasons = set(config.github.reasons)
        allowed_types = set(config.github.subject_types)

        for notif in notifications:
            reason = str(notif.get("reason", ""))
            subject = notif.get("subject") or {}
            subj_type = str(subject.get("type", ""))
            updated_at = str(notif.get("updated_at", ""))
            if updated_at > max_updated:
                max_updated = updated_at
            if reason not in allowed_reasons or subj_type not in allowed_types:
                continue

            event = self._build_notification_event(
                notif,
                token,
                login,
                ignore_self=config.github.ignore_self,
                context_limit=max(0, config.github.context_messages),
            )
            if event is None:
                continue
            events.append(event)
            repo_ref = event.payload.get("repo_ref")
            if isinstance(repo_ref, str):
                prev = seen_prs.get(repo_ref, "")
                if updated_at > prev:
                    seen_prs[repo_ref] = updated_at

        if config.github.include_review_search:
            search_events, search_raw, search_warn = self._poll_open_review_search(
                store,
                token,
                login,
                since_dt=since_dt,
                seen_prs=seen_prs,
                ignore_self=config.github.ignore_self,
                context_limit=max(0, config.github.context_messages),
            )
            result.fetched_raw += search_raw
            result.warnings.extend(search_warn)
            events.extend(search_events)
            for ev in search_events:
                if ev.occurred_at > max_updated:
                    max_updated = ev.occurred_at

        result.events = events
        result.cursor = max_updated

        if not dry_run:
            debounce_secs, max_wait_secs = config.source_debounce(self.name)
            inserted, skipped = store.record_events(
                events,
                debounce_seconds=debounce_secs,
                max_wait_seconds=max_wait_secs,
            )
            result.inserted = inserted
            result.skipped = skipped
            next_meta = {
                "login": login,
                "last_modified": last_modified or cursor_meta.get("last_modified", ""),
            }
            store.set_cursor(self.name, max_updated, next_meta)
        return result

    def hydrate_event(self, event: StoredEvent, config: AppConfig) -> dict[str, Any] | None:
        """Re-fetch PR/issue comments and reviews for an existing GitHub event."""
        p = dict(event.payload)
        repo = str(p.get("repo") or "")
        number_raw = p.get("number")
        if not repo or not number_raw:
            return None
        number = int(number_raw)
        kind = "pulls" if p.get("subject_type") == "PullRequest" else "issues"
        token = self._token(config)
        context_limit = max(10, config.github.context_messages)
        hydrated = self._hydrate_item(token, repo, kind, number, context_limit=context_limit)
        if not hydrated:
            return None

        p.update(hydrated)
        newest_cm = _pick_latest_activity(hydrated)
        if newest_cm is not None:
            p["latest_comment"] = newest_cm

        existing_msgs = [dict(m) for m in (p.get("messages") or []) if isinstance(m, dict)]
        known_ids = {str(m.get("id") or "") for m in existing_msgs if m.get("id")}
        baseline_ts = max(
            (str(m.get("occurred_at") or "") for m in existing_msgs),
            default=event.occurred_at,
        )
        all_activity = _build_canonical_history(hydrated, exclude_comment_id=None, limit=50)
        for item in all_activity:
            iid = str(item.get("id") or "")
            its = str(item.get("occurred_at") or "")
            if iid and iid in known_ids:
                continue
            if its and baseline_ts and its <= baseline_ts:
                continue
            known_ids.add(iid)
            existing_msgs.append(item)

        latest_cm = p.get("latest_comment")
        exclude_id = latest_cm.get("id") if isinstance(latest_cm, dict) else None
        raw_history = _build_canonical_history(
            hydrated,
            exclude_comment_id=exclude_id,
            limit=context_limit,
        )
        p["history"] = [h for h in raw_history if not h.get("id") or str(h["id"]) not in known_ids]
        if existing_msgs:
            existing_msgs.sort(key=lambda m: str(m.get("occurred_at") or ""))
            p["messages"] = existing_msgs
        return p

    def _fetch_notifications(
        self,
        token: str,
        since_iso: str,
        extra_headers: dict[str, str],
        *,
        max_pages: int,
    ) -> tuple[list[dict[str, Any]], str | None, list[str]]:
        url: str | None = (
            f"{_API_BASE}/notifications?all=true&since={urllib.parse.quote(since_iso)}&per_page=50"
        )
        items: list[dict[str, Any]] = []
        last_modified: str | None = None
        warnings: list[str] = []

        for page in range(max_pages):
            if url is None:
                break
            page_headers = extra_headers if page == 0 else None
            try:
                status, hdrs, body = self._get_json(url, token, extra_headers=page_headers)
            except HttpError as err:
                warnings.append(f"GitHub notifications failed: {err}")
                break
            if status == 304:
                return [], hdrs.get("last-modified"), warnings
            if page == 0:
                last_modified = hdrs.get("last-modified")
            if isinstance(body, list):
                items.extend(body)
            link = hdrs.get("link", "")
            match = _NEXT_LINK_RE.search(link)
            url = match.group(1) if match else None
        return items, last_modified, warnings

    def _build_notification_event(
        self,
        notif: dict[str, Any],
        token: str,
        login: str,
        *,
        ignore_self: bool,
        context_limit: int = 10,
    ) -> PollEvent | None:
        subject = notif.get("subject") or {}
        repo = (notif.get("repository") or {}).get("full_name", "")
        subj_url = subject.get("url")
        latest_comment_url = subject.get("latest_comment_url")
        updated_at = str(notif.get("updated_at") or utc_now_iso())
        reason = str(notif.get("reason", ""))
        subj_type = str(subject.get("type", ""))
        title = str(subject.get("title", ""))

        latest_comment: dict[str, Any] | None = None
        if isinstance(latest_comment_url, str) and latest_comment_url != subj_url:
            try:
                _, _, latest_comment = self._get_json(latest_comment_url, token)
            except HttpError:
                latest_comment = None

        if (
            ignore_self
            and reason in ("comment", "author", "mention", "team_mention", "subscribed")
            and latest_comment is not None
            and (latest_comment.get("user") or {}).get("login") == login
        ):
            return None

        summarized_latest = _summarize_comment(latest_comment) if latest_comment else None
        parsed = _SUBJECT_RE.search(str(subj_url or ""))
        if parsed:
            repo = parsed.group(1)
            kind = parsed.group(2)
            number = int(parsed.group(3))
            repo_ref = f"{repo}#{number}"
            external_id = f"gh:{repo_ref}:{updated_at}"
            conv_key = f"github:{repo_ref}"
            hydrated = self._hydrate_item(token, repo, kind, number, context_limit=context_limit)
            default_segment = "pull" if kind == "pulls" else "issues"
            html_url = (
                hydrated.get("html_url") or f"https://github.com/{repo}/{default_segment}/{number}"
            )
            author = str((summarized_latest or {}).get("user") or hydrated.get("author") or "")
            history = _build_canonical_history(
                hydrated,
                exclude_comment_id=(summarized_latest or {}).get("id"),
                limit=context_limit,
            )
            msg_text = (
                str(summarized_latest.get("body") or "")
                if summarized_latest
                else str(hydrated.get("body") or title)
            )
            msg_id = str((summarized_latest or {}).get("id") or f"{repo_ref}:{updated_at}")
            payload: dict[str, Any] = {
                "repo": repo,
                "repo_ref": repo_ref,
                "number": number,
                "subject_type": subj_type,
                "reason": reason,
                "unread": bool(notif.get("unread")),
                "notification_id": str(notif.get("id", "")),
                "latest_comment": summarized_latest,
                **hydrated,
                "history": history,
                "messages": [
                    canonical_message(
                        msg_id=msg_id,
                        author=author,
                        occurred_at=str((summarized_latest or {}).get("created_at") or updated_at),
                        text=msg_text,
                        kind="comment" if summarized_latest else "description",
                    )
                ],
            }
        else:
            repo_ref = ""
            notif_id = str(notif.get("id", ""))
            external_id = f"gh-notif:{notif_id}:{updated_at}"
            conv_key = f"github:notif:{notif_id}" if notif_id else ""
            repo_html = str((notif.get("repository") or {}).get("html_url", ""))
            fallback_url = (
                f"{repo_html}/discussions" if subj_type == "Discussion" and repo_html else repo_html
            )
            html_url = str((summarized_latest or {}).get("html_url") or fallback_url)
            author = str((summarized_latest or {}).get("user", ""))
            msg_text = str((summarized_latest or {}).get("body") or title)
            payload = {
                "repo": repo,
                "subject_type": subj_type,
                "reason": reason,
                "notification_id": notif_id,
                "latest_comment": summarized_latest,
                "history": [],
                "messages": [
                    canonical_message(
                        msg_id=str((summarized_latest or {}).get("id") or notif_id),
                        author=author,
                        occurred_at=updated_at,
                        text=msg_text,
                        kind="comment" if summarized_latest else "notification",
                    )
                ],
            }

        if subj_type == "PullRequest":
            event_type = "pr_review"
        elif subj_type == "Discussion":
            event_type = "discussion"
        else:
            event_type = "issue_mention"
        return PollEvent(
            source=self.name,
            external_id=external_id,
            event_type=event_type,
            title=f"[{repo}] {title}" if repo else title,
            author=author,
            url=str(html_url),
            occurred_at=updated_at,
            conversation_key=conv_key,
            payload=payload,
        )

    def _poll_open_review_search(
        self,
        store: Store,
        token: str,
        login: str,
        *,
        since_dt: datetime,
        seen_prs: dict[str, str],
        ignore_self: bool,
        context_limit: int = 10,
    ) -> tuple[list[PollEvent], int, list[str]]:
        since_date = since_dt.date().isoformat()
        queries = [
            ("review_requested", f"is:pr is:open review-requested:@me updated:>={since_date}"),
            ("mention", f"is:pr is:open mentions:@me updated:>={since_date}"),
        ]
        events: list[PollEvent] = []
        warnings: list[str] = []
        raw_count = 0

        for reason, query in queries:
            encoded = urllib.parse.quote(query, safe=":")
            url = f"{_API_BASE}/search/issues?q={encoded}&sort=updated&order=desc&per_page=30"
            try:
                _, _, data = self._get_json(url, token)
            except HttpError as err:
                warnings.append(f"GitHub search ({reason}) failed: {err}")
                continue
            items = data.get("items") or []
            raw_count += len(items)
            for item in items:
                repo_url = str(item.get("repository_url", ""))
                repo = repo_url.split("/repos/")[-1] if "/repos/" in repo_url else ""
                number = int(item.get("number", 0))
                updated_at = str(item.get("updated_at") or utc_now_iso())
                if not repo or not number:
                    continue
                repo_ref = f"{repo}#{number}"
                if seen_prs.get(repo_ref, "") >= updated_at:
                    continue
                stored_latest = store.latest_occurred_for_prefix(self.name, f"gh:{repo_ref}:")
                if stored_latest is not None and stored_latest >= updated_at:
                    continue

                pr_author = str((item.get("user") or {}).get("login", ""))
                hydrated = self._hydrate_item(
                    token, repo, "pulls", number, context_limit=context_limit
                )
                latest_cm = _pick_latest_activity(hydrated)
                active_author = (
                    str(latest_cm.get("user") or pr_author)
                    if (latest_cm is not None and reason == "mention")
                    else pr_author
                )
                if ignore_self and reason == "mention" and active_author == login:
                    continue

                seen_prs[repo_ref] = updated_at
                history = _build_canonical_history(
                    hydrated,
                    exclude_comment_id=(latest_cm or {}).get("id"),
                    limit=context_limit,
                )
                msg_text = (
                    str(latest_cm.get("body") or "")
                    if latest_cm is not None
                    else str(hydrated.get("body") or item.get("title", ""))
                )
                events.append(
                    PollEvent(
                        source=self.name,
                        external_id=f"gh:{repo_ref}:{updated_at}",
                        event_type="pr_review",
                        title=f"[{repo}] {item.get('title', '')}",
                        author=active_author,
                        url=str(item.get("html_url") or hydrated.get("html_url") or ""),
                        occurred_at=updated_at,
                        conversation_key=f"github:{repo_ref}",
                        payload={
                            "repo": repo,
                            "repo_ref": repo_ref,
                            "number": number,
                            "subject_type": "PullRequest",
                            "reason": reason,
                            "latest_comment": latest_cm,
                            **hydrated,
                            "history": history,
                            "messages": [
                                canonical_message(
                                    msg_id=str(
                                        (latest_cm or {}).get("id") or f"{repo_ref}:{updated_at}"
                                    ),
                                    author=active_author,
                                    occurred_at=str(
                                        (latest_cm or {}).get("created_at") or updated_at
                                    ),
                                    text=msg_text,
                                    kind="comment" if latest_cm else "description",
                                )
                            ],
                        },
                    )
                )
        return events, raw_count, warnings

    def _hydrate_item(
        self,
        token: str,
        repo: str,
        kind: str,
        number: int,
        *,
        context_limit: int = 10,
    ) -> dict[str, Any]:
        """Fetch PR/issue body, files, reviews, and newest comments."""
        detail_url = f"{_API_BASE}/repos/{repo}/{kind}/{number}"
        try:
            _, _, detail = self._get_json(detail_url, token)
        except HttpError:
            return {}

        labels = [
            str(lb.get("name"))
            for lb in (detail.get("labels") or [])
            if isinstance(lb, dict) and lb.get("name")
        ]
        info: dict[str, Any] = {
            "html_url": detail.get("html_url", ""),
            "state": detail.get("state", ""),
            "author": (detail.get("user") or {}).get("login", ""),
            "body": _clean_github_markdown(str(detail.get("body") or "")),
            "labels": labels,
        }
        comment_cap = max(20, min(100, context_limit + 5))
        if kind == "pulls":
            info["draft"] = bool(detail.get("draft"))
            info["base_ref"] = (detail.get("base") or {}).get("ref", "")
            info["head_ref"] = (detail.get("head") or {}).get("ref", "")
            info["changed_files_count"] = detail.get("changed_files")
            info["additions"] = detail.get("additions")
            info["deletions"] = detail.get("deletions")
            info["requested_reviewers"] = [
                r.get("login") for r in (detail.get("requested_reviewers") or []) if r.get("login")
            ]
            info["files"] = self._safe_list(
                f"{_API_BASE}/repos/{repo}/pulls/{number}/files?per_page=30",
                token,
                lambda f: {
                    "filename": f.get("filename"),
                    "status": f.get("status"),
                    "additions": f.get("additions"),
                    "deletions": f.get("deletions"),
                },
            )
            review_comments = self._safe_list(
                f"{_API_BASE}/repos/{repo}/pulls/{number}/comments"
                f"?per_page={comment_cap}&sort=created&direction=desc",
                token,
                _summarize_comment,
            )
            review_comments.reverse()
            info["review_comments"] = review_comments
            info["reviews"] = self._fetch_tail_list(
                f"{_API_BASE}/repos/{repo}/pulls/{number}/reviews",
                token,
                lambda rv: {
                    "id": rv.get("id"),
                    "user": (rv.get("user") or {}).get("login", ""),
                    "state": rv.get("state", ""),
                    "body": _clean_github_markdown(str(rv.get("body") or "")),
                    "submitted_at": rv.get("submitted_at") or "",
                },
                per_page=30,
                limit=20,
            )

        raw_comment_count = detail.get("comments")
        total_comments = int(raw_comment_count) if isinstance(raw_comment_count, int) else None
        info["issue_comments"] = self._fetch_tail_list(
            f"{_API_BASE}/repos/{repo}/issues/{number}/comments",
            token,
            _summarize_comment,
            total_count=total_comments,
            per_page=comment_cap,
            limit=max(20, context_limit + 1),
        )
        return info

    def _fetch_tail_list(
        self,
        base_url: str,
        token: str,
        mapper: Any,
        *,
        total_count: int | None = None,
        per_page: int = 30,
        limit: int = 20,
    ) -> list[Any]:
        """Fetch the newest `limit` items from an ascending GitHub REST list endpoint."""
        if total_count is not None and total_count > per_page:
            last_page = (total_count + per_page - 1) // per_page
            tail = self._safe_list(
                f"{base_url}?per_page={per_page}&page={last_page}", token, mapper
            )
            if len(tail) < limit and last_page > 1:
                prev = self._safe_list(
                    f"{base_url}?per_page={per_page}&page={last_page - 1}", token, mapper
                )
                tail = [*prev, *tail]
            return tail[-limit:]

        try:
            _, hdrs, data = self._get_json(f"{base_url}?per_page={per_page}&page=1", token)
        except HttpError:
            return []
        if not isinstance(data, list):
            return []
        first_page = [mapper(item) for item in data]
        last_match = _LAST_LINK_RE.search(hdrs.get("link", ""))
        if not last_match:
            return first_page[-limit:]
        last_url = last_match.group(1)
        tail = self._safe_list(last_url, token, mapper)
        if len(tail) < limit:
            page_match = re.search(r"[?&]page=(\d+)", last_url)
            if page_match and int(page_match.group(1)) > 2:
                prev_page = int(page_match.group(1)) - 1
                prev = self._safe_list(
                    f"{base_url}?per_page={per_page}&page={prev_page}", token, mapper
                )
                tail = [*prev, *tail]
            elif page_match and int(page_match.group(1)) == 2:
                tail = [*first_page, *tail]
        return tail[-limit:]

    def _safe_list(self, url: str, token: str, mapper: Any) -> list[Any]:
        try:
            _, _, data = self._get_json(url, token)
        except HttpError:
            return []
        if not isinstance(data, list):
            return []
        return [mapper(item) for item in data]


def _format_comment_location(comment: dict[str, Any]) -> str:
    path = str(comment.get("path") or "")
    if not path:
        return ""
    line = comment.get("line")
    if line:
        return f" on {path}:{line}"
    return f" on {path}"


def _summarize_comment(comment: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": comment.get("id"),
        "user": (comment.get("user") or {}).get("login", ""),
        "created_at": comment.get("created_at") or "",
        "updated_at": comment.get("updated_at") or "",
        "path": comment.get("path"),
        "line": comment.get("line") or comment.get("original_line"),
        "diff_hunk": _trim_diff_hunk(str(comment.get("diff_hunk") or ""), 12),
        "in_reply_to_id": comment.get("in_reply_to_id"),
        "html_url": comment.get("html_url") or "",
        "body": _clean_github_markdown(str(comment.get("body") or "")),
    }


def _build_canonical_history(
    hydrated: dict[str, Any],
    *,
    exclude_comment_id: Any = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    exclude_str = str(exclude_comment_id) if exclude_comment_id is not None else ""
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for kind, key in (("issue_comment", "issue_comments"), ("review_comment", "review_comments")):
        for cm in hydrated.get(key) or []:
            if not isinstance(cm, dict):
                continue
            cid = str(cm.get("id") or "")
            if exclude_str and cid == exclude_str:
                continue
            body = str(cm.get("body") or "").strip()
            if not body:
                continue
            loc = _format_comment_location(cm)
            text = f"[{loc.removeprefix(' on ')}] {body}" if loc else body
            sig = (kind, cid or text)
            if sig in seen:
                continue
            seen.add(sig)
            entries.append(
                canonical_message(
                    msg_id=cid,
                    author=str(cm.get("user") or ""),
                    occurred_at=str(cm.get("created_at") or cm.get("updated_at") or ""),
                    text=text,
                    kind=kind,
                )
            )

    for rv in hydrated.get("reviews") or []:
        if not isinstance(rv, dict):
            continue
        rid = str(rv.get("id") or "")
        if exclude_str and rid == exclude_str:
            continue
        state = str(rv.get("state") or "")
        body = str(rv.get("body") or "").strip()
        if not body and state not in ("APPROVED", "CHANGES_REQUESTED"):
            continue
        text = f"[{state}] {body}".strip() if state else body
        sig = ("review", rid or text)
        if sig in seen:
            continue
        seen.add(sig)
        entries.append(
            canonical_message(
                msg_id=rid,
                author=str(rv.get("user") or ""),
                occurred_at=str(rv.get("submitted_at") or ""),
                text=text,
                kind="review",
            )
        )

    entries.sort(key=lambda m: str(m.get("occurred_at") or ""))
    return entries[-limit:]


def _pick_latest_activity(hydrated: dict[str, Any]) -> dict[str, Any] | None:
    """Return the most recent comment or review body from hydrated PR/issue data."""
    candidates: list[tuple[str, dict[str, Any]]] = []
    for key in ("issue_comments", "review_comments"):
        for cm in hydrated.get(key) or []:
            if isinstance(cm, dict) and cm.get("body"):
                ts = str(cm.get("updated_at") or cm.get("created_at") or "")
                candidates.append((ts, cm))
    for rv in hydrated.get("reviews") or []:
        if isinstance(rv, dict) and rv.get("body"):
            ts = str(rv.get("submitted_at") or "")
            candidates.append(
                (
                    ts,
                    {
                        "id": rv.get("id"),
                        "user": rv.get("user") or "",
                        "created_at": ts,
                        "updated_at": ts,
                        "body": f"[{rv.get('state')}] {rv.get('body')}".strip()
                        if rv.get("state")
                        else str(rv.get("body") or ""),
                    },
                )
            )
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]
