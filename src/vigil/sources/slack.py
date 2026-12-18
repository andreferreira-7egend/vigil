"""Slack mention and DM poller via direct Slack MCP HTTP or claude-mock fallback."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import html
import http.server
import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from vigil.config import AppConfig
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
from vigil.timeutil import format_iso_utc, parse_iso, resolve_since, utc_now_iso

if TYPE_CHECKING:
    from vigil.store import Store, StoredEvent

_DEFAULT_AUTH_ENDPOINT = "https://slack.com/oauth/v2_user/authorize"
_DEFAULT_TOKEN_ENDPOINT = "https://slack.com/api/oauth.v2.user.access"

_RESULT_SPLIT_RE = re.compile(r"^### Result \d+ of \d+\s*$", re.MULTILINE)
_ID_PAREN_RE = re.compile(r"\(ID:\s*([A-Z0-9]+)\)")
_THREAD_ID_PAREN_RE = re.compile(r"\(([UWCDG][A-Z0-9]{5,})\)")
_EMAIL_ANGLE_RE = re.compile(r"<([^<>\s]+@[^<>\s]+)>")
_PARTICIPANT_RE = re.compile(r"([^,()]+?)\s*\((?:ID:\s*)?([UW][A-Z0-9]+)\)")
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)")
_TIME_FMT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\s*(?:GMT|UTC))?$")
_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_USER_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|([^>]+))?>")
_CHANNEL_REF_RE = re.compile(r"<#([CGD][A-Z0-9]+)(?:\|([^>]+))?>")
_SUBTEAM_REF_RE = re.compile(r"<!subteam\^[A-Z0-9]+\|([^>]+)>")
_DATE_REF_RE = re.compile(r"<!date\^[^|>]+(?:\^[^|>]+)?\|([^>]+)>")
_SPECIAL_MENTION_RE = re.compile(r"<!(here|channel|everyone)(?:\|[^>]+)?>")
_MAILTO_REF_RE = re.compile(r"<mailto:([^|>]+)(?:\|([^>]+))?>")
_URL_REF_RE = re.compile(r"<(https?://[^|>]+)(?:\|([^>]+))?>")
_THREAD_META_PREFIXES = (
    "Reactions:",
    "Files:",
    "Attachments:",
    "Permalink:",
    "Thread TS:",
    "Thread_ts:",
    "Reply count:",
    "Replies:",
)


@dataclass(frozen=True, slots=True)
class SlackMessage:
    """Normalized Slack search hit parsed from Slack MCP markdown output."""

    channel_name: str
    channel_id: str
    author: str
    author_id: str
    occurred_at: str
    message_ts: str
    thread_ts: str
    permalink: str
    text: str
    participants: str = ""
    raw_block: str = ""
    author_email: str = ""
    context_before: tuple[dict[str, str], ...] = ()
    context_after: tuple[dict[str, str], ...] = ()
    attachments: tuple[str, ...] = ()


class SlackTransport(Protocol):
    """Unified interface implemented by direct MCP HTTP and claude-mock."""

    def call_tools(self, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        """Execute one or more Slack MCP tool calls and return decoded JSON payloads."""
        ...

    def user_id(self) -> str | None:
        """Return the authenticated Slack user ID if known."""
        ...

    def check(self) -> tuple[bool, str, str]:
        """Return `(ok, identity, detail)` for `doctor`."""
        ...


def parse_slack_time(raw: str, *, message_ts: str = "") -> str:
    """Convert Slack MCP timestamps (with Unix `message_ts` fallback) to RFC 3339 UTC."""
    cleaned = raw.strip()
    match = _TIME_FMT_RE.match(cleaned)
    if match:
        return f"{match.group(1)}T{match.group(2)}Z"
    if cleaned:
        try:
            return format_iso_utc(parse_iso(cleaned))
        except ValueError:
            pass
    if message_ts:
        try:
            ts_val = float(message_ts.strip())
            if ts_val > 0:
                return format_iso_utc(datetime.fromtimestamp(ts_val, tz=UTC))
        except ValueError:
            pass
    return cleaned or utc_now_iso()


def _split_author_field(raw: str) -> tuple[str, str, str]:
    """Split `Name <email> (ID: U...)` into `(display_name, email, user_id)`."""
    val = raw.strip()
    uid_match = _ID_PAREN_RE.search(val) or _THREAD_ID_PAREN_RE.search(val)
    author_id = uid_match.group(1) if uid_match else ""
    email_match = _EMAIL_ANGLE_RE.search(val)
    email = email_match.group(1) if email_match else ""
    cleaned = _ID_PAREN_RE.sub("", val)
    cleaned = _THREAD_ID_PAREN_RE.sub("", cleaned)
    cleaned = _EMAIL_ANGLE_RE.sub("", cleaned).strip(" -")
    return cleaned or author_id, email, author_id


def _parse_participants(raw: str) -> list[tuple[str, str]]:
    """Extract `(display_name, user_id)` pairs from a Slack MCP `Participants:` line."""
    pairs: list[tuple[str, str]] = []
    for match in _PARTICIPANT_RE.finditer(raw):
        name = _EMAIL_ANGLE_RE.sub("", match.group(1)).strip()
        uid = match.group(2).strip()
        if uid:
            pairs.append((name or uid, uid))
    return pairs


def _format_dm_channel_name(
    channel_name: str,
    channel_id: str,
    participants: str,
    self_uid: str | None = None,
) -> str:
    """Replace generic `DM`/`MPIM` labels with readable peer names when known."""
    upper = channel_name.strip().upper()
    if (upper in ("DM", "MPIM", "") or channel_name.strip() == channel_id) and participants:
        peers = [
            name
            for name, uid in _parse_participants(participants)
            if not self_uid or uid != self_uid
        ]
        if peers:
            prefix = "Group DM" if len(peers) > 1 or channel_id.startswith("G") else "DM"
            summary = ", ".join(peers[:3]) + (f" +{len(peers) - 3}" if len(peers) > 3 else "")
            return f"{prefix} · {summary}"
    return channel_name or channel_id


def clean_slack_mrkdwn(text: str, user_map: dict[str, str] | None = None) -> str:
    """Resolve Slack mrkdwn mentions, channel tags, links, and HTML entities."""
    if not text:
        return ""
    users = user_map or {}

    def _replace_user(match: re.Match[str]) -> str:
        uid = match.group(1)
        label = (match.group(2) or users.get(uid) or uid).strip()
        return f"@{label}"

    def _replace_channel(match: re.Match[str]) -> str:
        cid = match.group(1)
        label = (match.group(2) or cid).strip()
        return f"#{label}"

    def _replace_url(match: re.Match[str]) -> str:
        url = match.group(1).strip()
        label = (match.group(2) or "").strip()
        if not label or label == url:
            return url
        return f"{label} ({url})"

    def _replace_mailto(match: re.Match[str]) -> str:
        addr = match.group(1).strip()
        label = (match.group(2) or "").strip()
        return label or addr

    out = _USER_MENTION_RE.sub(_replace_user, text)
    out = _CHANNEL_REF_RE.sub(_replace_channel, out)
    out = _SUBTEAM_REF_RE.sub(lambda m: m.group(1).strip(), out)
    out = _DATE_REF_RE.sub(lambda m: m.group(1).strip(), out)
    out = _SPECIAL_MENTION_RE.sub(lambda m: f"@{m.group(1)}", out)
    out = _MAILTO_REF_RE.sub(_replace_mailto, out)
    out = _URL_REF_RE.sub(_replace_url, out)
    return html.unescape(out).strip()


def _extract_mcp_json_payload(raw_text: str) -> dict[str, Any]:
    """Extract JSON payload returned inside an MCP text content block."""
    cleaned = _SYSTEM_REMINDER_RE.sub("", raw_text).strip()
    if not cleaned:
        return {}
    start = cleaned.find("{")
    if start != -1:
        try:
            loaded, _ = json.JSONDecoder().raw_decode(cleaned, start)
            if isinstance(loaded, dict):
                return loaded
        except json.JSONDecodeError:
            pass
    return {"text": cleaned}


def parse_search_results(results_markdown: str) -> list[SlackMessage]:
    """Parse `slack_search_public_and_private` (`response_format="detailed"`) markdown."""
    blocks = _RESULT_SPLIT_RE.split(results_markdown)
    parsed: list[SlackMessage] = []
    for block in blocks[1:]:
        msg = _parse_detailed_result_block(block)
        if msg is not None:
            parsed.append(msg)
    return parsed


def _parse_detailed_result_block(block: str) -> SlackMessage | None:
    channel_name = ""
    channel_id = ""
    participants = ""
    author = ""
    author_email = ""
    author_id = ""
    raw_time = ""
    message_ts = ""
    thread_ts = ""
    permalink = ""
    text_lines: list[str] = []
    attachments: list[str] = []
    context_before: list[dict[str, str]] = []
    context_after: list[dict[str, str]] = []

    section = "header"
    ctx_item: dict[str, str] | None = None
    ctx_body: list[str] = []

    def _flush_ctx(target: list[dict[str, str]]) -> None:
        nonlocal ctx_item, ctx_body
        if ctx_item is not None and (ctx_body or ctx_item.get("message_ts")):
            ts_val = ctx_item.get("message_ts", "")
            ctx_item["occurred_at"] = parse_slack_time(
                ctx_item.get("occurred_at", ""), message_ts=ts_val
            )
            ctx_item["text"] = "\n".join(ctx_body).strip()
            target.append(ctx_item)
        ctx_item = None
        ctx_body = []

    for line in block.splitlines():
        stripped = line.strip()
        if stripped == "---":
            if section == "context_before":
                _flush_ctx(context_before)
            elif section == "context_after":
                _flush_ctx(context_after)
            break

        if stripped.startswith("Context before:"):
            if section == "context_after":
                _flush_ctx(context_after)
            section = "context_before"
            continue
        if stripped.startswith("Context after:"):
            if section == "context_before":
                _flush_ctx(context_before)
            section = "context_after"
            continue

        if section == "context_before" and line.startswith(
            (
                "Text:",
                "Channel:",
                "Participants:",
                "From:",
                "Time:",
                "Message_ts:",
                "Message TS:",
                "Thread_ts:",
                "Thread TS:",
                "Permalink:",
                "Attachments:",
                "Files:",
            )
        ):
            _flush_ctx(context_before)
            section = "header"

        if section in ("context_before", "context_after"):
            target = context_before if section == "context_before" else context_after
            if stripped.startswith("- From:"):
                _flush_ctx(target)
                name, email, uid = _split_author_field(stripped.removeprefix("- From:"))
                ctx_item = {
                    "author": name,
                    "author_email": email,
                    "author_id": uid,
                    "occurred_at": "",
                    "message_ts": "",
                }
                continue
            if ctx_item is not None:
                if stripped.startswith("Time:"):
                    ctx_item["occurred_at"] = stripped.removeprefix("Time:").strip()
                elif stripped.startswith(("Message_ts:", "Message TS:")):
                    ctx_item["message_ts"] = stripped.split(":", 1)[1].strip()
                elif stripped.startswith("> "):
                    ctx_body.append(stripped[2:])
                elif stripped.startswith(">"):
                    ctx_body.append(stripped[1:])
                elif stripped == "" and ctx_body:
                    ctx_body.append("")
            continue

        if section == "text":
            if line.startswith("> "):
                text_lines.append(line[2:])
                continue
            if line.startswith(">"):
                text_lines.append(line[1:])
                continue
            if stripped == "":
                if text_lines:
                    text_lines.append("")
                continue
            if stripped.startswith(("Attachments:", "Files:")):
                attachments.append(stripped)
                continue
            section = "header"

        if line.startswith("Channel:"):
            val = line.removeprefix("Channel:").strip()
            id_match = _ID_PAREN_RE.search(val)
            channel_id = id_match.group(1) if id_match else ""
            channel_name = _ID_PAREN_RE.sub("", val).strip()
        elif line.startswith("Participants:"):
            participants = line.removeprefix("Participants:").strip()
        elif line.startswith("From:"):
            author, author_email, author_id = _split_author_field(line.removeprefix("From:"))
        elif line.startswith("Time:"):
            raw_time = line.removeprefix("Time:").strip()
        elif line.startswith(("Message_ts:", "Message TS:")):
            message_ts = line.split(":", 1)[1].strip()
        elif line.startswith(("Thread_ts:", "Thread TS:")):
            thread_ts = line.split(":", 1)[1].strip()
        elif line.startswith("Permalink:"):
            val = line.removeprefix("Permalink:").strip()
            link_match = _MARKDOWN_LINK_RE.search(val)
            permalink = link_match.group(1) if link_match else val
        elif line.startswith("Text:"):
            inline = line.removeprefix("Text:").strip()
            if inline:
                text_lines.append(inline)
            section = "text"
        elif stripped.startswith(("Attachments:", "Files:")):
            attachments.append(stripped)

    if section == "context_before":
        _flush_ctx(context_before)
    elif section == "context_after":
        _flush_ctx(context_after)

    if not channel_id or not message_ts:
        return None

    return SlackMessage(
        channel_name=channel_name or channel_id,
        channel_id=channel_id,
        author=author,
        author_id=author_id,
        author_email=author_email,
        occurred_at=parse_slack_time(raw_time, message_ts=message_ts),
        message_ts=message_ts,
        thread_ts=thread_ts,
        permalink=permalink,
        text="\n".join(text_lines).strip(),
        participants=participants,
        raw_block=block.strip(),
        context_before=tuple(context_before),
        context_after=tuple(context_after),
        attachments=tuple(attachments),
    )


def parse_thread_messages(
    messages_markdown: str,
    *,
    user_map: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Parse `slack_read_thread` / `slack_read_channel` markdown into structured dicts."""
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    body_lines: list[str] = []
    in_body = False

    def flush() -> None:
        nonlocal current, body_lines, in_body
        if current is not None and (current.get("message_ts") or body_lines):
            ts_val = current.get("message_ts", "")
            current["occurred_at"] = parse_slack_time(
                current.get("occurred_at", ""), message_ts=ts_val
            )
            current["text"] = "\n".join(body_lines).strip()
            entries.append(current)
        current = None
        body_lines = []
        in_body = False

    for line in messages_markdown.splitlines():
        stripped = line.strip()
        if (stripped.startswith("===") and stripped.endswith("===")) or stripped == "---":
            flush()
            if stripped != "---":
                current = {"section": stripped.strip("= ").strip()}
            continue
        if line.startswith("From:"):
            if current is not None and (current.get("message_ts") or body_lines):
                flush()
            if current is None:
                current = {}
            name, email, uid = _split_author_field(line.removeprefix("From:"))
            current["author"] = name
            current["author_email"] = email
            current["author_id"] = uid
            in_body = False
            continue
        if current is None:
            current = {}
        if line.startswith("Time:"):
            current["occurred_at"] = line.removeprefix("Time:").strip()
            in_body = False
        elif line.startswith(("Message TS:", "Message_ts:")):
            current["message_ts"] = line.split(":", 1)[1].strip()
            in_body = False
        elif line.startswith("Text:"):
            inline = line.removeprefix("Text:").strip()
            if inline:
                body_lines.append(inline)
            in_body = True
        elif stripped.startswith(_THREAD_META_PREFIXES):
            in_body = False
        elif line.startswith("> "):
            body_lines.append(line[2:])
            in_body = True
        elif line.startswith(">"):
            body_lines.append(line[1:])
            in_body = True
        elif in_body and stripped:
            body_lines.append(line)
    flush()

    resolved_users = dict(user_map or {})
    for entry in entries:
        if entry.get("author_id") and entry.get("author"):
            resolved_users.setdefault(entry["author_id"], entry["author"])
    for entry in entries:
        entry["text"] = clean_slack_mrkdwn(entry.get("text", ""), resolved_users)
    return entries


def parse_channel_messages(
    payload: dict[str, Any] | str,
    *,
    user_map: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Parse `slack_read_channel` MCP responses (markdown text or structured JSON list)."""
    if isinstance(payload, str):
        return parse_thread_messages(payload, user_map=user_map)
    raw_messages = payload.get("messages")
    if isinstance(raw_messages, str):
        return parse_thread_messages(raw_messages, user_map=user_map)
    if isinstance(raw_messages, list):
        resolved_users = dict(user_map or {})
        out: list[dict[str, str]] = []
        for item in raw_messages:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("user") or item.get("author_id") or "")
            author = str(
                item.get("author") or item.get("username") or resolved_users.get(uid) or uid
            )
            if uid and author:
                resolved_users.setdefault(uid, author)
            ts = str(item.get("ts") or item.get("message_ts") or "")
            raw_time = str(item.get("occurred_at") or "")
            out.append(
                {
                    "author": author,
                    "author_id": uid,
                    "message_ts": ts,
                    "occurred_at": parse_slack_time(raw_time, message_ts=ts),
                    "text": clean_slack_mrkdwn(str(item.get("text") or ""), resolved_users),
                }
            )
        return out
    text_md = str(payload.get("results") or payload.get("text") or "")
    return parse_thread_messages(text_md, user_map=user_map) if text_md else []


# ---------------------------------------------------------------------------
# Direct Slack MCP HTTP + standalone OAuth PKCE client
# ---------------------------------------------------------------------------


def _b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _extract_token_payload(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("ok") is False:
        raise RuntimeError(f"Slack OAuth error: {data.get('error', data)}")
    raw_authed = data.get("authed_user")
    authed_user: dict[str, Any] = raw_authed if isinstance(raw_authed, dict) else {}
    source = authed_user if ("access_token" not in data and authed_user) else data
    access_token = source.get("access_token")
    if not access_token:
        raise RuntimeError(f"Slack OAuth response missing access_token: {list(data.keys())}")
    expires_in = int(source.get("expires_in") or 43200)
    return {
        "access_token": str(access_token),
        "refresh_token": str(source.get("refresh_token") or ""),
        "expires_at": int(time.time()) + expires_in,
        "scope": str(source.get("scope") or data.get("scope") or ""),
        "user_id": str(authed_user.get("id") or source.get("id") or ""),
    }


def _atomic_write_secret(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)


@contextmanager
def _token_lock(token_path: Path) -> Iterator[None]:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = token_path.with_suffix(token_path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def discover_oauth_endpoints(
    mcp_url: str,
    *,
    transport: HttpTransport = urllib_transport,
) -> tuple[str, str]:
    """Discover authorization and token endpoints via RFC 8414 metadata."""
    parsed = urllib.parse.urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    try:
        resp = request_json(
            f"{origin}/.well-known/oauth-authorization-server",
            headers={"Accept": "application/json"},
            timeout=10.0,
            transport=transport,
        )
        meta = resp.json()
        auth_ep = str(meta.get("authorization_endpoint") or _DEFAULT_AUTH_ENDPOINT)
        token_ep = str(meta.get("token_endpoint") or _DEFAULT_TOKEN_ENDPOINT)
        return auth_ep, token_ep
    except Exception:
        return _DEFAULT_AUTH_ENDPOINT, _DEFAULT_TOKEN_ENDPOINT


def _mcp_resource_url(mcp_url: str) -> str:
    parsed = urllib.parse.urlparse(mcp_url)
    return f"{parsed.scheme}://{parsed.netloc}/"


def build_authorize_url(
    auth_endpoint: str,
    config: AppConfig,
    *,
    redirect_uri: str,
    code_challenge: str,
    state: str,
) -> str:
    """Build the OAuth 2.0 PKCE authorize URL expected by Slack MCP (`/oauth/v2_user/authorize`)."""
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": config.slack.oauth_client_id,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": " ".join(config.slack.scopes),
            "resource": _mcp_resource_url(config.slack.mcp_url),
        }
    )
    return f"{auth_endpoint}?{params}"


def authenticate_slack_oauth(
    config: AppConfig,
    *,
    open_browser: bool = True,
    on_url: Callable[[str], None] | None = None,
    timeout_seconds: int = 180,
    transport: HttpTransport = urllib_transport,
) -> dict[str, Any]:
    """Run an isolated OAuth 2.0 PKCE login and save tokens under Vigil's data dir."""
    auth_ep, token_ep = discover_oauth_endpoints(config.slack.mcp_url, transport=transport)
    verifier = _b64url_nopad(secrets.token_bytes(32))
    challenge = _b64url_nopad(hashlib.sha256(verifier.encode("ascii")).digest())
    state = _b64url_nopad(secrets.token_bytes(24))
    redirect_uri = f"http://localhost:{config.slack.callback_port}/callback"

    result_box: dict[str, str] = {}
    done_evt = threading.Event()

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            if "error" in qs:
                result_box["error"] = qs["error"][0]
            elif "code" in qs:
                result_box["code"] = qs["code"][0]
                result_box["state"] = (qs.get("state") or [""])[0]
            body = (
                "<html><body><h3>Vigil Slack auth received.</h3>"
                "<p>You can close this tab.</p></body></html>"
            )
            encoded = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            done_evt.set()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = http.server.HTTPServer(("127.0.0.1", config.slack.callback_port), _CallbackHandler)
    server.timeout = 0.5
    thread = threading.Thread(
        target=_serve_until_event, args=(server, done_evt, timeout_seconds), daemon=True
    )
    thread.start()

    auth_url = build_authorize_url(
        auth_ep,
        config,
        redirect_uri=redirect_uri,
        code_challenge=challenge,
        state=state,
    )
    if on_url:
        on_url(auth_url)
    else:
        print(f"Open this URL in your browser to authorize Slack MCP:\n{auth_url}", flush=True)
    if open_browser:
        webbrowser.open(auth_url)

    if not done_evt.wait(timeout=timeout_seconds):
        server.server_close()
        raise TimeoutError(f"Timed out after {timeout_seconds}s waiting for Slack OAuth callback")
    server.server_close()

    if "error" in result_box:
        raise RuntimeError(f"Slack OAuth authorization denied: {result_box['error']}")
    if result_box.get("state") != state:
        raise RuntimeError("Slack OAuth state mismatch")
    code = result_box.get("code")
    if not code:
        raise RuntimeError("Slack OAuth callback missing authorization code")

    resp = request_json(
        token_ep,
        method="POST",
        headers={"Accept": "application/json"},
        form_body={
            "grant_type": "authorization_code",
            "client_id": config.slack.oauth_client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "resource": _mcp_resource_url(config.slack.mcp_url),
        },
        retries=0,
        transport=transport,
    )
    token_data = _extract_token_payload(resp.json())
    token_data["client_id"] = config.slack.oauth_client_id
    token_data["token_endpoint"] = token_ep
    with _token_lock(config.slack_token_path):
        _atomic_write_secret(config.slack_token_path, token_data)
    return token_data


def _serve_until_event(
    server: http.server.HTTPServer,
    done_evt: threading.Event,
    timeout_seconds: int,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while not done_evt.is_set() and time.monotonic() < deadline:
        server.handle_request()


def _parse_mcp_body(raw_body: bytes, content_type: str) -> dict[str, Any]:
    text = raw_body.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type.lower():
        last_msg: dict[str, Any] = {}
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line.removeprefix("data:").strip()
            if not payload or payload == "[DONE]":
                continue
            obj = json.loads(payload)
            if isinstance(obj, dict):
                last_msg = obj
        if not last_msg:
            raise RuntimeError("Empty SSE response from MCP server")
        return last_msg
    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise RuntimeError(f"Unexpected MCP JSON response type: {type(loaded).__name__}")
    return loaded


class McpSlackTransport:
    """Direct Streamable HTTP client for `https://mcp.slack.com/mcp`."""

    def __init__(
        self,
        config: AppConfig,
        *,
        transport: HttpTransport = urllib_transport,
    ) -> None:
        self._config = config
        self._transport = transport
        self._session_id: str | None = None
        self._req_id = 0
        self._cached_user_id: str | None = config.slack.user_id

    def _load_or_refresh_token(self) -> str:
        path = self._config.slack_token_path
        if not path.exists():
            raise RuntimeError(f"Slack OAuth token missing at {path}. Run `vigil auth slack`.")
        with _token_lock(path):
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("user_id") and not self._cached_user_id:
                self._cached_user_id = str(data["user_id"])
            expires_at = int(data.get("expires_at") or 0)
            if expires_at > int(time.time()) + 60:
                return str(data["access_token"])

            refresh_token = str(data.get("refresh_token") or "")
            if not refresh_token:
                raise RuntimeError(
                    "Slack access token expired and no refresh_token present; "
                    "run `vigil auth slack`."
                )
            token_ep = str(data.get("token_endpoint") or _DEFAULT_TOKEN_ENDPOINT)
            client_id = str(data.get("client_id") or self._config.slack.oauth_client_id)
            resp = request_json(
                token_ep,
                method="POST",
                headers={"Accept": "application/json"},
                form_body={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": refresh_token,
                    "resource": _mcp_resource_url(self._config.slack.mcp_url),
                },
                retries=0,
                transport=self._transport,
            )
            refreshed = _extract_token_payload(resp.json())
            if not refreshed["refresh_token"]:
                refreshed["refresh_token"] = refresh_token
            if not refreshed["user_id"] and data.get("user_id"):
                refreshed["user_id"] = str(data["user_id"])
            refreshed["client_id"] = client_id
            refreshed["token_endpoint"] = token_ep
            _atomic_write_secret(path, refreshed)
            if refreshed.get("user_id"):
                self._cached_user_id = str(refreshed["user_id"])
            return str(refreshed["access_token"])

    def _post_rpc(self, token: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "vigil/0.1",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        resp = request_json(
            self._config.slack.mcp_url,
            method="POST",
            headers=headers,
            json_body=payload,
            timeout=30.0,
            transport=self._transport,
        )
        sid = resp.header("mcp-session-id")
        if sid:
            self._session_id = sid
        if resp.status == 202 or not resp.body.strip():
            return None
        return _parse_mcp_body(resp.body, resp.header("content-type") or "application/json")

    def _ensure_initialized(self, token: str) -> None:
        if self._session_id is not None:
            return
        self._req_id += 1
        init_resp = self._post_rpc(
            token,
            {
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "vigil", "version": "0.1.0"},
                },
            },
        )
        if init_resp and "error" in init_resp:
            raise RuntimeError(f"MCP initialize failed: {init_resp['error']}")
        self._post_rpc(token, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    def user_id(self) -> str | None:
        if self._cached_user_id:
            return self._cached_user_id
        path = self._config.slack_token_path
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            uid = data.get("user_id")
            if uid:
                self._cached_user_id = str(uid)
        return self._cached_user_id

    def check(self) -> tuple[bool, str, str]:
        try:
            token = self._load_or_refresh_token()
            self._session_id = None
            self._ensure_initialized(token)
            self._req_id += 1
            resp = self._post_rpc(
                token,
                {"jsonrpc": "2.0", "id": self._req_id, "method": "tools/list"},
            )
            tools = ((resp or {}).get("result") or {}).get("tools") or []
            uid = self.user_id() or ""
            return True, uid, f"Connected to {self._config.slack.mcp_url} ({len(tools)} tools)"
        except Exception as err:
            return False, "", str(err)

    def call_tools(self, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        if not calls:
            return []
        token = self._load_or_refresh_token()
        self._ensure_initialized(token)
        outputs: list[dict[str, Any]] = []
        for tool_name, arguments in calls:
            self._req_id += 1
            rpc_resp = self._post_rpc(
                token,
                {
                    "jsonrpc": "2.0",
                    "id": self._req_id,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
            )
            if not rpc_resp:
                outputs.append({})
                continue
            if "error" in rpc_resp:
                raise RuntimeError(f"Slack MCP {tool_name} failed: {rpc_resp['error']}")
            result = rpc_resp.get("result") or {}
            if result.get("isError"):
                raise RuntimeError(f"Slack MCP {tool_name} returned error: {result}")
            text_chunks = [
                str(block.get("text") or "")
                for block in (result.get("content") or [])
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            outputs.append(_extract_mcp_json_payload("\n".join(text_chunks)))
        return outputs


# ---------------------------------------------------------------------------
# Fallback: claude -p + local mock /v1/messages SSE server (0 LLM tokens)
# ---------------------------------------------------------------------------


def ensure_slack_mcp_config(config: AppConfig) -> Path:
    """Materialize minimal Slack-only MCP config JSON for `--strict-mcp-config`."""
    path = config.slack_mcp_config_path
    if config.slack.claude_mcp_config is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "mcpServers": {
                "slack": {
                    "type": "http",
                    "url": config.slack.mcp_url,
                    "oauth": {
                        "clientId": config.slack.oauth_client_id,
                        "callbackPort": config.slack.callback_port,
                    },
                }
            }
        }
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _sse_frame(event: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


def build_mock_tool_use_sse(tool_calls: list[tuple[str, str, dict[str, Any]]]) -> bytes:
    """Build Anthropic SSE stream emitting `tool_use` blocks without calling an LLM."""
    chunks: list[bytes] = [
        _sse_frame(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_vigil_mock",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            },
        )
    ]
    for idx, (call_id, tool_name, arguments) in enumerate(tool_calls):
        chunks.append(
            _sse_frame(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {
                        "type": "tool_use",
                        "id": call_id,
                        "name": tool_name,
                        "input": {},
                    },
                },
            )
        )
        chunks.append(
            _sse_frame(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(arguments),
                    },
                },
            )
        )
        chunks.append(
            _sse_frame("content_block_stop", {"type": "content_block_stop", "index": idx})
        )

    chunks.append(
        _sse_frame(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            },
        )
    )
    chunks.append(_sse_frame("message_stop", {"type": "message_stop"}))
    return b"".join(chunks)


def build_mock_text_sse(text: str = "ok") -> bytes:
    """Build terminal Anthropic SSE `end_turn` stream."""
    return b"".join(
        [
            _sse_frame(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_vigil_done",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-sonnet-4-5",
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    },
                },
            ),
            _sse_frame(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            _sse_frame(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                },
            ),
            _sse_frame("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_frame(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 1},
                },
            ),
            _sse_frame("message_stop", {"type": "message_stop"}),
        ]
    )


def _resolve_registered_tool_name(tools: list[dict[str, Any]], base_name: str) -> str:
    suffix = f"__{base_name}"
    for tool in tools:
        name = str(tool.get("name") or "")
        if name == base_name or name.endswith(suffix):
            return name
    raise RuntimeError(f"Slack MCP tool {base_name!r} not exposed by Claude Code")


def resolve_slack_plugin_dir(config: AppConfig) -> Path | None:
    """Locate the installed Claude Code Slack plugin dir so claude-mock reuses its OAuth login."""
    if config.slack.claude_plugin_dir is not None:
        return config.slack.claude_plugin_dir
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    installed_path = claude_dir / "plugins" / "installed_plugins.json"
    if installed_path.exists():
        try:
            data = json.loads(installed_path.read_text(encoding="utf-8"))
            for key, entries in (data.get("plugins") or {}).items():
                if not str(key).startswith("slack@") or not isinstance(entries, list):
                    continue
                for entry in entries:
                    install = Path(str(entry.get("installPath") or ""))
                    if (install / ".mcp.json").exists():
                        return install
        except Exception:
            pass
    return None


def _build_claude_mock_cmd(
    config: AppConfig,
    *,
    plugin_dir: Path | None,
    mcp_cfg: Path,
) -> list[str]:
    cmd = [
        config.slack.claude_bin,
        "-p",
        "--model",
        "claude-sonnet-4-5",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--tools",
        "",
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--permission-prompts",
        "none",
        "--setting-sources",
        "",
    ]
    if plugin_dir is not None:
        cmd.extend(["--plugin-dir", str(plugin_dir)])
    else:
        cmd.extend(["--strict-mcp-config", "--mcp-config", str(mcp_cfg)])
    cmd.extend(["--", "poll"])
    return cmd


class ClaudeMockTransport:
    """Drives `claude -p` against a local mock `/v1/messages` server to reuse Claude's Slack MCP."""

    def __init__(self, config: AppConfig) -> None:
        self._config = config

    def user_id(self) -> str | None:
        return self._config.slack.user_id

    def check(self) -> tuple[bool, str, str]:
        proc = subprocess.run(
            [self._config.slack.claude_bin, "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return False, "", f"Claude CLI unavailable: {proc.stderr.strip()}"
        plugin_dir = resolve_slack_plugin_dir(self._config)
        if plugin_dir is not None:
            target = f"plugin={plugin_dir}"
        else:
            target = f"mcp={ensure_slack_mcp_config(self._config)}"
        return (
            True,
            self._config.slack.user_id or "",
            f"Claude mock transport ready ({proc.stdout.strip()}, {target})",
        )

    def call_tools(self, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        if not calls:
            return []
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                return self._call_tools_once(calls)
            except RuntimeError as err:
                last_err = err
                if attempt == 0 and "not exposed by Claude Code" in str(err):
                    time.sleep(1.5)
                    continue
                raise
        assert last_err is not None
        raise last_err

    def _call_tools_once(self, calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        plugin_dir = resolve_slack_plugin_dir(self._config)
        mcp_cfg = ensure_slack_mcp_config(self._config)
        captured: dict[str, str] = {}
        turn_lock = threading.Lock()
        turn_count = {"n": 0}
        ordered_ids: list[str] = []
        mock_errors: list[Exception] = []

        class _MockHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                if self.path.startswith("/v1/messages/count_tokens"):
                    body = json.dumps({"input_tokens": 1}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if not self.path.startswith("/v1/messages"):
                    self.send_response(404)
                    self.end_headers()
                    return

                req_json = json.loads(raw.decode("utf-8"))
                with turn_lock:
                    turn_count["n"] += 1
                    current_turn = turn_count["n"]

                if current_turn == 1:
                    tools = list(req_json.get("tools") or [])
                    resolved_calls: list[tuple[str, str, dict[str, Any]]] = []
                    try:
                        for idx, (short_name, args) in enumerate(calls):
                            call_id = f"toolu_mock_{idx}"
                            ordered_ids.append(call_id)
                            full_name = _resolve_registered_tool_name(tools, short_name)
                            resolved_calls.append((call_id, full_name, args))
                        sse = build_mock_tool_use_sse(resolved_calls)
                    except Exception as err:
                        mock_errors.append(err)
                        sse = build_mock_text_sse("error")
                else:
                    for msg in req_json.get("messages") or []:
                        if msg.get("role") != "user":
                            continue
                        content = msg.get("content")
                        if not isinstance(content, list):
                            continue
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_result":
                                cid = str(block.get("tool_use_id") or "")
                                val = block.get("content")
                                if isinstance(val, list):
                                    text = "\n".join(
                                        str(x.get("text") or "")
                                        for x in val
                                        if isinstance(x, dict) and x.get("type") == "text"
                                    )
                                else:
                                    text = str(val or "")
                                captured[cid] = text
                    sse = build_mock_text_sse("ok")

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        port = int(server.server_address[1])
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        env = dict(os.environ)
        env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}"
        env["ANTHROPIC_API_KEY"] = "vigil-mock"
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        env.pop("ANTHROPIC_AUTH_TOKEN", None)

        cmd = _build_claude_mock_cmd(self._config, plugin_dir=plugin_dir, mcp_cfg=mcp_cfg)
        try:
            proc = subprocess.run(
                cmd,
                input="",
                capture_output=True,
                text=True,
                env=env,
                timeout=90,
                check=False,
            )
            if mock_errors:
                raise mock_errors[0]
            if proc.returncode != 0 and not captured:
                detail = proc.stderr.strip() or proc.stdout.strip()
                raise RuntimeError(f"claude-mock exited {proc.returncode}: {detail[:300]}")
            stream_err = _extract_claude_stream_error(proc.stdout)
            if stream_err and not captured:
                raise RuntimeError(f"claude-mock failed: {stream_err}")
        finally:
            server.shutdown()
            server.server_close()

        return [_extract_mcp_json_payload(captured.get(cid, "")) for cid in ordered_ids]


def _extract_claude_stream_error(stdout: str) -> str | None:
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "result" and event.get("is_error"):
            errs = event.get("errors") or []
            return str(event.get("result") or "; ".join(str(e) for e in errs) or "unknown error")
    return None


# ---------------------------------------------------------------------------
# Poller orchestration
# ---------------------------------------------------------------------------


class SlackPoller:
    """Polls Slack mentions and DMs via `mcp` or `claude-mock` transport."""

    name = "slack"
    label = "Slack"
    description = "Mentions, direct messages, and thread context via Slack MCP."
    auth_flow = AuthFlow(kind="slack_oauth", label="Connect Slack workspace")

    def __init__(
        self,
        *,
        transport_override: SlackTransport | None = None,
        http_transport: HttpTransport = urllib_transport,
    ) -> None:
        self._transport_override = transport_override
        self._http_transport = http_transport

    def settings_schema(self) -> tuple[SettingDef, ...]:
        return (
            SettingDef(
                key="include_to_me",
                label="Include direct messages (to:me)",
                kind="toggle",
            ),
            SettingDef(
                key="hydrate_threads",
                label="Fetch thread replies",
                kind="toggle",
                description="Include full thread history for new mentions and DMs.",
            ),
            SettingDef(
                key="ignore_self",
                label="Ignore your own messages",
                kind="toggle",
            ),
            *debounce_settings_schema(),
            SettingDef(
                key="backend",
                label="Connection mode",
                kind="select",
                options=(
                    SettingOption("mcp", "Direct OAuth (Slack MCP)"),
                    SettingOption("claude-mock", "Reuse Claude Code Slack plugin"),
                ),
                advanced=True,
            ),
            SettingDef(
                key="lookback_hours",
                label="Initial lookback (hours)",
                kind="number",
                min_value=1,
                max_value=720,
                advanced=True,
            ),
            SettingDef(
                key="user_id",
                label="Slack user ID override",
                kind="text",
                placeholder="Auto-detected from OAuth",
                advanced=True,
            ),
            SettingDef(
                key="mcp_url",
                label="MCP endpoint URL",
                kind="text",
                advanced=True,
                show_when={"backend": "mcp"},
            ),
            SettingDef(
                key="oauth_client_id",
                label="OAuth client ID",
                kind="text",
                advanced=True,
                show_when={"backend": "mcp"},
            ),
            SettingDef(
                key="callback_port",
                label="OAuth callback port",
                kind="number",
                min_value=1024,
                max_value=65535,
                advanced=True,
                show_when={"backend": "mcp"},
            ),
            SettingDef(
                key="claude_bin",
                label="Claude CLI binary",
                kind="text",
                advanced=True,
                show_when={"backend": "claude-mock"},
            ),
            SettingDef(
                key="claude_plugin_dir",
                label="Claude plugin directory",
                kind="text",
                placeholder="Auto-detected",
                advanced=True,
                show_when={"backend": "claude-mock"},
            ),
            SettingDef(
                key="claude_mcp_config",
                label="Claude MCP config path",
                kind="text",
                placeholder="Auto-generated",
                advanced=True,
                show_when={"backend": "claude-mock"},
            ),
        )

    def fields(self) -> tuple[SourceFieldDef, ...]:
        return (
            SourceFieldDef(
                "channel_name", "Channel", "{{ event.payload.channel_name }}", "#engineering"
            ),
            SourceFieldDef("channel_id", "Channel ID", "{{ event.payload.channel_id }}", "C012345"),
            SourceFieldDef(
                "text",
                "Message text",
                "{{ event.payload.text }}",
                "Hey, did the staging deploy include the auth fix?",
            ),
            SourceFieldDef(
                "participants", "Participants", "{{ event.payload.participants }}", "Maya, Alex"
            ),
            SourceFieldDef("thread_ts", "Thread ID", "{{ event.payload.thread_ts }}", "1730000.1"),
            SourceFieldDef(
                "history",
                "Previous messages",
                "{{ previous_messages }}",
                "Recent thread or channel messages before this message.",
            ),
        )

    def default_message_template(self) -> str:
        return "{{ event.payload.text or event.title }}"

    def sample_event(self) -> dict[str, Any]:
        return {
            "source": "slack",
            "event_type": "slack_mention",
            "title": "[#engineering] Maya: Did staging get the auth fix?",
            "author": "Maya",
            "url": "https://workspace.slack.com/archives/C012345/p1730000100000000",
            "conversation_key": "slack:C012345:1730000000.000100",
            "payload": {
                "channel_id": "C012345",
                "channel_name": "#engineering",
                "participants": "Maya, Alex",
                "text": "Hey @you, did staging get the auth token refresh fix before QA?",
                "thread_messages": [],
                "history": [
                    canonical_message(
                        msg_id="1730000000.000100",
                        author="Alex",
                        occurred_at="2026-12-10T14:55:00Z",
                        text="Deploying staging build #482 now.",
                    )
                ],
                "messages": [
                    canonical_message(
                        msg_id="1730000100.000000",
                        author="Maya",
                        occurred_at="2026-12-10T14:58:00Z",
                        text="Hey @you, did staging get the auth token refresh fix before QA?",
                    )
                ],
            },
        }

    def format_event(self, event: StoredEvent) -> list[str]:
        p = event.payload
        lines: list[str] = [
            f"Channel: {p.get('channel_name', '')} ({p.get('channel_id', '')})",
        ]
        if p.get("participants"):
            lines.append(f"Participants: {p.get('participants', '')}")
        history = p.get("history")
        if isinstance(history, list) and history:
            lines.extend(format_history_lines(history, heading="Previous Messages:", limit=10))
        else:
            thread = p.get("thread_messages") or []
            if isinstance(thread, list) and thread:
                lines.append("Thread Context:")
                for msg in thread[-10:]:
                    if isinstance(msg, dict):
                        lines.append(
                            f"- {msg.get('author', '')} ({msg.get('occurred_at', '')}): "
                            f"{truncate_text(str(msg.get('text', '')), 500)}"
                        )
        msgs = p.get("messages")
        if not (isinstance(msgs, list) and len(msgs) > 1):
            lines.extend(["Message:", truncate_text(str(p.get("text") or ""), 3000)])
        attachments = p.get("attachments")
        if isinstance(attachments, list) and attachments:
            lines.append("Attachments: " + "; ".join(str(a) for a in attachments[:5]))
        return lines

    def validate_enabled(self, config: AppConfig) -> None:
        del config

    def _build_transport(self, config: AppConfig) -> SlackTransport:
        if self._transport_override is not None:
            return self._transport_override
        if config.slack.backend == "claude-mock":
            return ClaudeMockTransport(config)
        return McpSlackTransport(config, transport=self._http_transport)

    def doctor(self, config: AppConfig) -> CheckResult:
        """Verify Slack transport readiness."""
        transport = self._build_transport(config)
        ok, identity, detail = transport.check()
        return CheckResult(source=self.name, ok=ok, identity=identity, detail=detail)

    def _build_user_map(
        self,
        *,
        participants: str = "",
        extra_entries: list[dict[str, Any]] | None = None,
        author_id: str = "",
        author: str = "",
    ) -> dict[str, str]:
        users: dict[str, str] = {}
        for name, uid in _parse_participants(participants):
            users[uid] = name
        if author_id and author:
            users.setdefault(author_id, author)
        for entry in extra_entries or []:
            eid = str(entry.get("author_id") or "")
            ename = str(entry.get("author") or "")
            if eid and ename:
                users.setdefault(eid, ename)
        return users

    def _build_canonical_history(
        self,
        *,
        current_ts: str,
        user_map: dict[str, str],
        context_before: tuple[dict[str, str], ...] = (),
        channel_entries: list[dict[str, str]] | None = None,
        thread_entries: list[dict[str, str]] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        merged: list[dict[str, Any]] = []
        seen_ids: set[str] = {current_ts} if current_ts else set()
        seen_sigs: set[tuple[str, str, str]] = set()
        current_ts_num = _ts_float(current_ts)

        def _add(entry: dict[str, str], kind: str, *, allow_after: bool = False) -> None:
            ts = str(entry.get("message_ts") or "")
            if ts and ts in seen_ids:
                return
            if not allow_after and current_ts_num is not None:
                entry_num = _ts_float(ts)
                if entry_num is not None and entry_num > current_ts_num:
                    return
            text = clean_slack_mrkdwn(str(entry.get("text") or ""), user_map)
            if not text:
                return
            author = str(entry.get("author") or entry.get("author_id") or "")
            occurred = str(entry.get("occurred_at") or "")
            sig = (author, occurred, text)
            if sig in seen_sigs:
                return
            if ts:
                seen_ids.add(ts)
            seen_sigs.add(sig)
            merged.append(
                canonical_message(
                    msg_id=ts,
                    author=author,
                    author_id=str(entry.get("author_id") or ""),
                    occurred_at=occurred,
                    text=text,
                    kind=kind,
                )
            )

        for entry in channel_entries or []:
            _add(entry, "channel_message")
        for entry in context_before:
            _add(entry, "context")
        for entry in thread_entries or []:
            _add(entry, "thread_reply", allow_after=True)

        merged.sort(
            key=lambda m: (
                _ts_float(str(m.get("id") or "")) or 0.0,
                str(m.get("occurred_at") or ""),
            )
        )
        return merged[-limit:]

    def hydrate_event(self, event: StoredEvent, config: AppConfig) -> dict[str, Any] | None:
        """Re-read recent thread/channel messages for an existing Slack event."""
        p = dict(event.payload)
        channel_id = str(p.get("channel_id") or "")
        message_ts = str(p.get("message_ts") or "")
        thread_ts = str(p.get("thread_ts") or "")
        if not channel_id or not message_ts:
            return None

        transport = self._build_transport(config)
        thread_entries: list[dict[str, str]] = list(p.get("thread_messages") or [])
        channel_entries: list[dict[str, str]] = []
        limit = max(0, config.slack.context_messages)

        if thread_ts or config.slack.hydrate_threads:
            target_ts = thread_ts or message_ts
            try:
                resps = transport.call_tools(
                    [("slack_read_thread", {"channel_id": channel_id, "message_ts": target_ts})]
                )
                if resps:
                    md = str(resps[0].get("messages") or resps[0].get("text") or "")
                    if md:
                        thread_entries = parse_thread_messages(md)
            except Exception:
                pass

        if not thread_ts and limit > 0:
            try:
                resps = transport.call_tools(
                    [
                        (
                            "slack_read_channel",
                            {"channel_id": channel_id, "limit": min(50, limit + 10)},
                        )
                    ]
                )
                if resps:
                    channel_entries = parse_channel_messages(resps[0])
            except Exception:
                pass

        user_map = self._build_user_map(
            participants=str(p.get("participants") or ""),
            extra_entries=[*thread_entries, *channel_entries],
            author_id=str(p.get("author_id") or ""),
            author=event.author,
        )
        # Append any new follow-up messages arriving after the initial event messages.
        existing_msgs = [dict(m) for m in (p.get("messages") or []) if isinstance(m, dict)]
        known_ts = {str(m.get("id") or "") for m in existing_msgs if m.get("id")}
        known_ts.add(message_ts)
        base_num = _ts_float(message_ts) or 0.0
        follow_ups = thread_entries if thread_ts else channel_entries
        uid = config.slack.user_id or transport.user_id()
        for entry in follow_ups:
            ets = str(entry.get("message_ts") or "")
            if not ets or ets in known_ts:
                continue
            enum = _ts_float(ets) or 0.0
            if enum <= base_num:
                continue
            if config.slack.ignore_self and uid and entry.get("author_id") == uid:
                continue
            cleaned = clean_slack_mrkdwn(str(entry.get("text") or ""), user_map)
            if not cleaned:
                continue
            known_ts.add(ets)
            existing_msgs.append(
                canonical_message(
                    msg_id=ets,
                    author=str(entry.get("author") or entry.get("author_id") or ""),
                    author_id=str(entry.get("author_id") or ""),
                    occurred_at=str(entry.get("occurred_at") or ""),
                    text=cleaned,
                    kind="message",
                )
            )

        p["thread_messages"] = thread_entries
        raw_history = self._build_canonical_history(
            current_ts=message_ts,
            user_map=user_map,
            channel_entries=channel_entries,
            thread_entries=thread_entries,
            limit=max(limit, 10),
        )
        p["history"] = [h for h in raw_history if not h.get("id") or str(h["id"]) not in known_ts]
        if existing_msgs:
            existing_msgs.sort(
                key=lambda m: (
                    _ts_float(str(m.get("id") or "")) or 0.0,
                    str(m.get("occurred_at") or ""),
                )
            )
            p["messages"] = existing_msgs
            p["text"] = "\n\n".join(
                str(m.get("text") or "") for m in existing_msgs if m.get("text")
            )
        return p

    def poll(
        self,
        store: Store,
        config: AppConfig,
        *,
        since: datetime | None = None,
        dry_run: bool = False,
    ) -> PollResult:
        """Search Slack for mentions / DMs since cursor, hydrate unseen context, and store."""
        result = PollResult(source=self.name)
        transport = self._build_transport(config)

        cursor_row = store.get_cursor(self.name)
        cursor_iso = cursor_row[0] if cursor_row else None
        cursor_meta = cursor_row[1] if cursor_row else {}
        since_dt = resolve_since(since, cursor_iso, lookback_hours=config.slack.lookback_hours)
        # Slack `after:` date filter is exclusive; widen by 1 day and filter by exact timestamp.
        after_date = (since_dt - timedelta(days=1)).date().isoformat()
        uid = config.slack.user_id or transport.user_id() or cursor_meta.get("user_id")
        if not uid:
            try:
                from_me = transport.call_tools(
                    [
                        (
                            "slack_search_public_and_private",
                            {
                                "keywords": [],
                                "filters": "from:me",
                                "sort": "timestamp",
                                "sort_dir": "desc",
                                "response_format": "detailed",
                                "limit": 1,
                            },
                        )
                    ]
                )
                if from_me:
                    md = str(from_me[0].get("results") or from_me[0].get("text") or "")
                    msgs = parse_search_results(md)
                    if msgs and msgs[0].author_id:
                        uid = msgs[0].author_id
            except Exception:
                uid = None

        search_calls: list[tuple[str, dict[str, Any]]] = []
        if uid:
            search_calls.append(
                (
                    "slack_search_public_and_private",
                    {
                        "keywords": [f"<@{uid}>"],
                        "filters": f"after:{after_date}",
                        "sort": "timestamp",
                        "sort_dir": "desc",
                        "response_format": "detailed",
                        "limit": 20,
                    },
                )
            )
        if config.slack.include_to_me or not uid:
            search_calls.append(
                (
                    "slack_search_public_and_private",
                    {
                        "keywords": [],
                        "filters": f"to:me after:{after_date}",
                        "sort": "timestamp",
                        "sort_dir": "desc",
                        "response_format": "detailed",
                        "limit": 20,
                    },
                )
            )

        try:
            search_responses = transport.call_tools(search_calls)
        except (HttpError, RuntimeError, TimeoutError, OSError) as err:
            result.error = str(err)
            return result

        candidates_by_key: dict[tuple[str, str], SlackMessage] = {}
        follow_up_pages: list[tuple[str, dict[str, Any]]] = []

        def _collect_search_response(
            resp: dict[str, Any], orig_args: dict[str, Any] | None = None
        ) -> None:
            markdown = str(resp.get("results") or resp.get("text") or "")
            parsed_msgs = parse_search_results(markdown)
            for msg in parsed_msgs:
                result.fetched_raw += 1
                msg_dt = parse_iso(msg.occurred_at)
                if msg_dt < since_dt:
                    continue
                if config.slack.ignore_self and uid and msg.author_id == uid:
                    continue
                candidates_by_key.setdefault((msg.channel_id, msg.message_ts), msg)
            next_cursor = resp.get("next_cursor") or (
                (resp.get("pagination") or {}).get("next_cursor")
                if isinstance(resp.get("pagination"), dict)
                else None
            )
            if (
                orig_args is not None
                and next_cursor
                and parsed_msgs
                and parse_iso(parsed_msgs[-1].occurred_at) >= since_dt
            ):
                follow_up_pages.append(
                    (
                        "slack_search_public_and_private",
                        {**orig_args, "cursor": str(next_cursor)},
                    )
                )

        for (_name, orig_args), resp in zip(search_calls, search_responses, strict=False):
            _collect_search_response(resp, orig_args)

        # Follow up to 2 additional search pages when Slack returns a pagination cursor.
        for _ in range(2):
            if not follow_up_pages:
                break
            batch = list(follow_up_pages)
            follow_up_pages.clear()
            try:
                page_resps = transport.call_tools(batch)
            except Exception as err:
                result.warnings.append(f"Slack pagination partial/failed: {err}")
                break
            for (_name, orig_args), resp in zip(batch, page_resps, strict=False):
                _collect_search_response(resp, orig_args)

        # Hydrate threads & prior channel history only for events not already stored.
        unseen_msgs = [
            msg
            for (ch, ts), msg in candidates_by_key.items()
            if not store.has_event(self.name, f"msg:{ch}:{ts}")
        ]

        threads_by_key: dict[tuple[str, str], list[dict[str, str]]] = {}
        if config.slack.hydrate_threads and unseen_msgs:
            thread_targets: list[tuple[str, str]] = []
            seen_threads: set[tuple[str, str]] = set()
            for msg in unseen_msgs:
                target_ts = msg.thread_ts or msg.message_ts
                key = (msg.channel_id, target_ts)
                if key not in seen_threads:
                    seen_threads.add(key)
                    thread_targets.append(key)

            thread_calls = [
                ("slack_read_thread", {"channel_id": ch, "message_ts": ts})
                for ch, ts in thread_targets
            ]
            try:
                thread_responses = transport.call_tools(thread_calls)
                for key, resp in zip(thread_targets, thread_responses, strict=False):
                    thread_md = str(resp.get("messages") or resp.get("text") or "")
                    if thread_md:
                        threads_by_key[key] = parse_thread_messages(thread_md)
            except Exception as err:
                result.warnings.append(f"Slack thread hydration partial/failed: {err}")

        channels_by_key: dict[tuple[str, str], list[dict[str, str]]] = {}
        context_limit = max(0, config.slack.context_messages)
        if context_limit > 0 and unseen_msgs:
            channel_targets: list[tuple[str, str]] = []
            seen_ch_targets: set[tuple[str, str]] = set()
            for msg in unseen_msgs:
                if msg.thread_ts and msg.thread_ts != msg.message_ts:
                    continue
                key = (msg.channel_id, msg.message_ts)
                if key not in seen_ch_targets:
                    seen_ch_targets.add(key)
                    channel_targets.append(key)
            if channel_targets:
                ch_calls = [
                    (
                        "slack_read_channel",
                        {
                            "channel_id": ch,
                            "latest": ts,
                            "limit": min(50, context_limit + 5),
                        },
                    )
                    for ch, ts in channel_targets
                ]
                try:
                    ch_responses = transport.call_tools(ch_calls)
                    for key, resp in zip(channel_targets, ch_responses, strict=False):
                        entries = parse_channel_messages(resp)
                        if entries:
                            channels_by_key[key] = entries
                except Exception:
                    # Channel history hydration is best-effort; Context before/thread still apply.
                    pass

        events: list[PollEvent] = []
        max_occurred = cursor_iso or format_iso_utc(since_dt)
        for (ch, ts), msg in sorted(candidates_by_key.items(), key=lambda kv: kv[1].occurred_at):
            if msg.occurred_at > max_occurred:
                max_occurred = msg.occurred_at
            target_ts = msg.thread_ts or msg.message_ts
            thread_entries = threads_by_key.get((ch, target_ts), [])
            channel_entries = channels_by_key.get((ch, ts), [])
            user_map = self._build_user_map(
                participants=msg.participants,
                extra_entries=[
                    *thread_entries,
                    *channel_entries,
                    *msg.context_before,
                    *msg.context_after,
                ],
                author_id=msg.author_id,
                author=msg.author,
            )
            clean_text = clean_slack_mrkdwn(msg.text, user_map)
            display_channel = _format_dm_channel_name(
                msg.channel_name, ch, msg.participants, self_uid=uid
            )
            is_dm = ch.startswith("D") or (
                ch.startswith("G")
                and not msg.channel_name.startswith("#")
                and bool(msg.participants)
            )
            event_type = "slack_dm" if is_dm else "slack_mention"
            if msg.thread_ts:
                conv_key = f"slack:{ch}:{msg.thread_ts}"
            elif is_dm:
                conv_key = f"slack:{ch}"
            else:
                conv_key = f"slack:{ch}:author:{msg.author_id or 'unknown'}"

            history = self._build_canonical_history(
                current_ts=ts,
                user_map=user_map,
                context_before=msg.context_before,
                channel_entries=channel_entries,
                thread_entries=thread_entries,
                limit=context_limit,
            )
            author_display = msg.author or msg.author_id
            preview = clean_text.splitlines()[0][:80] if clean_text else display_channel
            events.append(
                PollEvent(
                    source=self.name,
                    external_id=f"msg:{ch}:{ts}",
                    event_type=event_type,
                    title=f"[{display_channel}] {author_display}: {preview}",
                    author=author_display,
                    url=msg.permalink,
                    occurred_at=msg.occurred_at,
                    conversation_key=conv_key,
                    payload={
                        "channel_id": ch,
                        "channel_name": display_channel,
                        "participants": msg.participants,
                        "author_id": msg.author_id,
                        "author_email": msg.author_email,
                        "message_ts": ts,
                        "thread_ts": msg.thread_ts,
                        "text": clean_text,
                        "attachments": list(msg.attachments),
                        "thread_messages": thread_entries,
                        "history": history,
                        "messages": [
                            canonical_message(
                                msg_id=ts,
                                author=author_display,
                                author_id=msg.author_id,
                                occurred_at=msg.occurred_at,
                                text=clean_text,
                                kind="message",
                            )
                        ],
                    },
                )
            )

        result.events = events
        result.cursor = max_occurred
        if not dry_run:
            debounce_secs, max_wait_secs = config.source_debounce(self.name)
            inserted, skipped = store.record_events(
                events,
                debounce_seconds=debounce_secs,
                max_wait_seconds=max_wait_secs,
            )
            result.inserted = inserted
            result.skipped = skipped
            meta: dict[str, Any] = {"backend": config.slack.backend}
            if uid:
                meta["user_id"] = str(uid)
            store.set_cursor(self.name, max_occurred, meta)
        return result


def _ts_float(value: str) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None
