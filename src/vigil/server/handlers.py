"""HTTP and SSE request handlers for the local Vigil dashboard."""

from __future__ import annotations

import json
import mimetypes
import queue
import re
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any

from conclave import HARNESSES

from vigil.activity import step_transcript
from vigil.catalog import harness_catalog, installed_harnesses, provider_catalog
from vigil.config import (
    AppConfig,
    app_config_summary,
    load_config,
    parse_config_toml,
    parse_models,
    patch_toml_sections,
    save_secret,
    secret_status,
    write_private,
)
from vigil.decisions import call_decision_model
from vigil.server.preview import preview_workflow
from vigil.shell import installed_shells
from vigil.sources import POLLERS, format_event_context
from vigil.sources.slack import authenticate_slack_oauth
from vigil.store import EVENT_STATUSES, USER_EVENT_STATUSES, Store
from vigil.workflow_spec import (
    normalize_decisions,
    normalize_outputs,
    normalize_routes,
    normalize_runner,
    normalize_steps,
    resolve_route_target,
    validate_template_syntax,
)

if TYPE_CHECKING:
    from vigil.server import DashboardApp

_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_VALID_EXIT_EVENT_STATUSES = frozenset({"done", "review", "ignored", "pending"})
_ZERO_COUNTS = {
    "pending": 0,
    "in_progress": 0,
    "review": 0,
    "done": 0,
    "ignored": 0,
    "failed": 0,
}


def build_counts(totals: dict[str, int], *, active_runs: int | None = None) -> dict[str, int]:
    """Compute inbox and per-status event counts consistently for sidebar and views."""
    counts: dict[str, int] = {**_ZERO_COUNTS, **totals}
    counts["inbox"] = (
        counts["pending"] + counts["in_progress"] + counts["review"] + counts["failed"]
    )
    if active_runs is not None:
        counts["active_runs"] = active_runs
    return counts


def bucket_to_statuses(bucket: str) -> tuple[str, ...] | None:
    if bucket == "inbox":
        return ("pending", "in_progress", "review", "failed")
    if bucket == "all":
        return None
    if bucket in EVENT_STATUSES:
        return (bucket,)
    return ("pending", "in_progress", "review", "failed")


class SlackLogin:
    """Thread-safe state machine driving background Slack OAuth PKCE login."""

    def __init__(self) -> None:
        self._state: dict[str, str] = {"status": "idle"}
        self._lock = threading.Lock()

    @property
    def state(self) -> dict[str, str]:
        with self._lock:
            return dict(self._state)

    def start(self, config: AppConfig) -> dict[str, str]:
        with self._lock:
            if self._state["status"] not in ("starting", "waiting"):
                self._state = {"status": "starting"}
                threading.Thread(target=self._login, args=(config,), daemon=True).start()
            return dict(self._state)

    def _login(self, config: AppConfig) -> None:
        def ready(url: str) -> None:
            with self._lock:
                self._state = {"status": "waiting", "url": url}

        try:
            authenticate_slack_oauth(config, open_browser=False, on_url=ready)
            with self._lock:
                self._state = {"status": "connected"}
        except Exception as exc:
            with self._lock:
                self._state = {"status": "error", "error": str(exc)}


def _run_doctor_checks(cfg: AppConfig) -> dict[str, Any]:
    enabled = [name for name in POLLERS if cfg.source_enabled(name)]
    checks: list[dict[str, Any]] = []
    if enabled:
        with ThreadPoolExecutor(max_workers=len(enabled)) as pool:
            futures = [pool.submit(POLLERS[name].doctor, cfg) for name in enabled]
            checks = [f.result().to_dict() for f in futures]
    return {"checks": checks, "harnesses": installed_harnesses()}


class DashboardRequestHandler(BaseHTTPRequestHandler):
    """Localhost-locked HTTP + SSE handler for the React dashboard."""

    protocol_version = "HTTP/1.1"

    def __init__(self, *args: Any, app: DashboardApp, **kwargs: Any) -> None:
        self.app = app
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if (
            not re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", host)
            or (origin and origin not in {f"http://{host}", f"https://{host}"})
            or (
                self.headers.get("Sec-Fetch-Site") == "cross-site"
                and urllib.parse.urlparse(self.path).path not in ("/", "/index.html")
            )
        ):
            self.send_error(HTTPStatus.FORBIDDEN)
            return False
        return True

    def _send_asset(self, asset_bytes: bytes, mime: str = "text/html; charset=utf-8") -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(asset_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(asset_bytes)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 4_194_304 or self.headers.get_content_type() != "application/json":
            self.close_connection = True
            raise ValueError("Expected a JSON body up to 4 MB")
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        compact = qs.get("compact") == ["1"]

        try:
            offset = max(0, int((qs.get("offset") or ["0"])[0]))
            if path in ("/", "/index.html"):
                html_bytes = resources.files("vigil").joinpath("dashboard.html").read_bytes()
                self._send_asset(html_bytes)
                return

            if re.fullmatch(r"/static/[a-zA-Z0-9_-]+\.(?:js|css|woff2|svg)", path):
                file = resources.files("vigil").joinpath(path[1:])
                if not file.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self._send_asset(
                    file.read_bytes(), mimetypes.guess_type(path)[0] or "application/octet-stream"
                )
                return

            if path == "/api/slack/login":
                self._send_json(HTTPStatus.OK, self.app.slack_login.state)
                return

            if m := re.fullmatch(r"/api/runs/(\d+)/steps/(\d+)/transcript", path):
                with Store(self.app.db_path) as store:
                    run = store.get_run(int(m[1]))
                if run is None or int(m[2]) >= len(run.steps):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Step not found"})
                    return
                self._send_json(HTTPStatus.OK, step_transcript(run.steps[int(m[2])]))
                return

            if m := re.fullmatch(r"/api/sources/([a-zA-Z0-9_-]+)/fields", path):
                source = m[1]
                poller = POLLERS.get(source)
                if poller is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown source {source!r}"})
                    return
                with Store(self.app.db_path) as store:
                    discovered = store.sample_payload_keys(source)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "source": source,
                        "fields": [f.to_dict() for f in poller.fields()],
                        "discovered_keys": discovered,
                    },
                )
                return

            if path == "/api/stream":
                self._handle_sse(compact=compact)
                return

            if path == "/api/counts":
                with Store(self.app.db_path) as store:
                    counts = build_counts(
                        store.status_totals(), active_runs=store.count_active_runs()
                    )
                self._send_json(HTTPStatus.OK, counts)
                return

            if path == "/api/state":
                self._send_json(HTTPStatus.OK, self.app.state_payload())
                return

            if path == "/api/events":
                bucket = (qs.get("bucket") or ["inbox"])[0]
                source = (qs.get("source") or [""])[0] or None
                query = (qs.get("q") or [""])[0]
                limit = min(500, max(1, int((qs.get("limit") or ["150"])[0])))
                with Store(self.app.db_path) as store:
                    items = store.list_events_for_dashboard(
                        statuses=bucket_to_statuses(bucket),
                        source=source,
                        query=query,
                        limit=limit,
                        compact=compact,
                        offset=offset,
                    )
                    totals = store.status_totals()
                self._send_json(HTTPStatus.OK, {"items": items, "counts": build_counts(totals)})
                return

            if m := re.fullmatch(r"/api/events/(\d+)", path):
                event_id = int(m.group(1))
                with Store(self.app.db_path) as store:
                    ev = store.get_event(event_id)
                    if ev is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Event not found"})
                        return
                    runs = store.list_runs(event_id=event_id, limit=25)
                    prior_events = (
                        store.list_conversation_history(
                            ev.source,
                            ev.conversation_key,
                            before_event_id=ev.id,
                            limit=6,
                        )
                        if ev.conversation_key
                        else []
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "event": ev.to_dict(),
                        "formatted_context": format_event_context(
                            ev, max_chars=24000, prior_events=prior_events
                        ),
                        "runs": [r.to_dict() for r in runs],
                        "prior_events": prior_events,
                    },
                )
                return

            if path == "/api/workflows":
                with Store(self.app.db_path) as store:
                    workflows = [w.to_dict() for w in store.list_workflows()]
                self._send_json(HTTPStatus.OK, {"workflows": workflows})
                return

            if path == "/api/runs":
                status_param = (qs.get("status") or ["all"])[0]
                limit = min(200, max(1, int((qs.get("limit") or ["60"])[0])))
                statuses: tuple[str, ...] | None = None
                if status_param == "active":
                    statuses = ("running", "waiting_review")
                elif status_param != "all":
                    statuses = tuple(s.strip() for s in status_param.split(",") if s.strip())
                with Store(self.app.db_path) as store:
                    runs_list = store.list_runs_with_events(
                        statuses=statuses, limit=limit, compact=compact, offset=offset
                    )
                self._send_json(HTTPStatus.OK, {"runs": runs_list})
                return

            if path == "/api/config":
                cfg = load_config(self.app.config_path)
                raw_toml = (
                    cfg.config_path.read_text(encoding="utf-8") if cfg.config_path.exists() else ""
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "exists": cfg.config_path.exists(),
                        "summary": app_config_summary(cfg),
                        "raw_toml": raw_toml,
                    },
                )
                return

            if m := re.fullmatch(r"/api/runs/(\d+)", path):
                run_id = int(m.group(1))
                with Store(self.app.db_path) as store:
                    run = store.get_run(run_id)
                if run is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Run not found"})
                    return
                self._send_json(HTTPStatus.OK, {"run": run.to_dict()})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except ValueError as err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(err)})
        except Exception as err:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(err)})

    def _update_config(self, body: dict[str, Any]) -> None:
        target = self.app.config_path
        validate_only = bool(body.get("validate_only"))
        if "raw_toml" in body:
            next_raw = str(body["raw_toml"])
        elif isinstance(body.get("updates"), dict):
            existing = target.read_text(encoding="utf-8") if target.exists() else ""
            next_raw = patch_toml_sections(existing, body["updates"])
        else:
            raise ValueError("Provide raw_toml or updates")

        parsed = parse_config_toml(next_raw, target)
        for name, poller in POLLERS.items():
            if parsed.source_enabled(name):
                poller.validate_enabled(parsed)
        if parsed.db_path != self.app.db_path:
            raise ValueError("Changing the data directory requires a restart")

        with Store(self.app.db_path) as store:
            workflows = [w.to_dict() for w in store.list_workflows()]
        slugs = {w["slug"] for w in workflows}
        for source, trigger in parsed.server.triggers.items():
            if source not in POLLERS or (trigger and trigger not in slugs):
                raise ValueError(f"Unknown trigger {source} → {trigger}")
        for wf in workflows:
            for step in wf["steps"]:
                profile = str((step.get("settings") or {}).get("profile") or "").strip()
                if step.get("runner") == "decision" and profile and profile not in parsed.models:
                    raise ValueError(
                        f"{wf['label']} uses model {profile}. "
                        "Change that step before removing the model."
                    )

        if not validate_only:
            with self.app.messages.configure(parsed):
                write_private(target, next_raw)
            self.app.background_poller.set_interval(parsed.server.poll_interval_seconds)
            self.app.event_bus.publish("workflows_updated", {})
        self._send_json(
            HTTPStatus.OK,
            {
                "valid": True,
                "saved": not validate_only,
                "summary": app_config_summary(parsed),
                "raw_toml": next_raw,
            },
        )

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            body = self._read_json_body()

            if path == "/api/catalog/harness":
                self._send_json(
                    HTTPStatus.OK,
                    harness_catalog(
                        str(body.get("harness") or ""),
                        refresh=bool(body.get("refresh", False)),
                    ),
                )
                return

            if path == "/api/catalog/provider":
                cfg = load_config(self.app.config_path)
                entry = parse_models({"draft": {**body, "model": "catalog"}})["draft"]
                self._send_json(HTTPStatus.OK, {"models": provider_catalog(cfg, entry)})
                return

            if path == "/api/poll":
                self._send_json(HTTPStatus.OK, self.app.background_poller.trigger_now())
                return

            if path == "/api/doctor":
                cfg = load_config(self.app.config_path)
                source = body.get("source")
                if source in POLLERS:
                    if isinstance(body.get("draft"), dict):
                        existing = (
                            cfg.config_path.read_text(encoding="utf-8")
                            if cfg.config_path.exists()
                            else ""
                        )
                        raw = patch_toml_sections(existing, {source: body["draft"]})
                        cfg = parse_config_toml(raw, cfg.config_path)
                    POLLERS[source].validate_enabled(cfg)
                    self._send_json(HTTPStatus.OK, POLLERS[source].doctor(cfg).to_dict())
                elif body.get("profile"):
                    result = call_decision_model(
                        config=cfg,
                        profile=str(body["profile"]),
                        input_text="Hello",
                        questions={
                            "greeting": {
                                "type": "noul",
                                "instructions": "Is this a greeting?",
                                "criteria": {
                                    "true_description": "Greeting",
                                    "false_description": "Other",
                                },
                            }
                        },
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "answers": result["answers"]})
                else:
                    self._send_json(HTTPStatus.OK, _run_doctor_checks(cfg))
                return

            if path == "/api/slack/login":
                self._send_json(
                    HTTPStatus.OK, self.app.slack_login.start(load_config(self.app.config_path))
                )
                return

            if path == "/api/secrets":
                with self.app.settings_lock:
                    cfg = load_config(self.app.config_path)
                    save_secret(
                        cfg,
                        str(body.get("name") or ""),
                        None if body.get("remove") else str(body.get("value") or ""),
                    )
                    self.app.event_bus.publish("workflows_updated", {})
                    self._send_json(HTTPStatus.OK, {"secrets": secret_status(cfg)})
                return

            if path == "/api/config":
                with self.app.settings_lock:
                    self._update_config(body)
                return

            if path == "/api/workflows/preview":
                with Store(self.app.db_path) as store:
                    known_slugs = {w.slug for w in store.list_workflows()}
                self._send_json(
                    HTTPStatus.OK,
                    preview_workflow(
                        body=body,
                        db_path=self.app.db_path,
                        valid_workflow_slugs=known_slugs,
                    ),
                )
                return

            if path == "/api/poller/toggle":
                enabled = bool(body.get("enabled", True))
                with self.app.settings_lock:
                    target = self.app.config_path
                    existing = target.read_text(encoding="utf-8") if target.exists() else ""
                    write_private(
                        target,
                        patch_toml_sections(existing, {"server": {"auto_poll": enabled}}),
                    )
                    snap = self.app.background_poller.set_auto_enabled(enabled)
                self._send_json(HTTPStatus.OK, {"poller": snap})
                return

            if path == "/api/workflows":
                slug = str(body.get("slug") or "").strip()
                if not _SLUG_RE.fullmatch(slug):
                    raise ValueError(
                        "Workflow slug must start with alphanumeric and use only "
                        "letters, numbers, - or _"
                    )
                label = str(body.get("label") or slug).strip()
                description = str(body.get("description") or "").strip()
                cwd = str(body.get("cwd") or "").strip() or None
                max_turns = max(1, int(body.get("max_turns", 12)))
                steps = normalize_steps(body.get("steps"))
                warnings: list[str] = []
                installed = installed_harnesses()

                with Store(self.app.db_path) as store:
                    cfg = load_config(self.app.config_path)
                    slugs = {w.slug for w in store.list_workflows()} | {slug}
                    if len({s["name"].lower() for s in steps}) != len(steps):
                        raise ValueError("Each step needs a distinct name")
                    for step in steps:
                        if step["runner"] == "agent" and not installed.get(step["harness"], False):
                            warnings.append(
                                f"{step['name']}: harness {step['harness']!r} "
                                "is not installed on PATH"
                            )
                        if step["runner"] == "shell":
                            shell = step["settings"]["shell"]
                            if shell not in installed_shells():
                                warnings.append(f"{step['name']}: {shell} is not installed on PATH")
                        if step["runner"] == "send":
                            key = step["settings"]["token_name"]
                            if key and secret_status(cfg).get(key) != "saved":
                                warnings.append(f"{step['name']}: save {key} in Environment")
                        if step["runner"] in ("shell", "agent"):
                            folder = step["cwd"] or cwd
                            if folder and not Path(folder).expanduser().is_dir():
                                warnings.append(
                                    f"{step['name']}: working directory {folder!r} "
                                    "does not exist yet"
                                )
                            if (
                                step["runner"] == "agent"
                                and step["harness"] == "opencode"
                                and step["effort"]
                                and not step["model"]
                            ):
                                raise ValueError(
                                    "Choose an OpenCode model before setting a variant"
                                )
                        if step["runner"] == "decision":
                            profile = str((step.get("settings") or {}).get("profile") or "").strip()
                            if not profile or profile not in cfg.models:
                                raise ValueError(
                                    f"{step['name']}: choose an existing decision model"
                                )
                        for route in step["routes"]:
                            if route["action"] == "goto":
                                resolve_route_target(route["target"], steps)
                            if route["action"] == "workflow" and route["target"] not in slugs:
                                raise ValueError(f"Unknown workflow {route['target']!r}")
                    saved = store.upsert_workflow(
                        slug, label, description, cwd, steps, max_turns=max_turns
                    )
                    all_workflows = [w.to_dict() for w in store.list_workflows()]
                self.app.event_bus.publish("workflows_updated", {"workflows": all_workflows})
                self._send_json(
                    HTTPStatus.OK,
                    {"saved": saved.to_dict(), "workflows": all_workflows, "warnings": warnings},
                )
                return

            if path == "/api/events/batch":
                raw_ids = body.get("event_ids")
                if not isinstance(raw_ids, list) or not raw_ids:
                    raise ValueError("event_ids must be a non-empty list of IDs")
                ids = list(dict.fromkeys(int(x) for x in raw_ids))
                action = str(body.get("action") or "status").strip()

                if action == "status":
                    status = str(body.get("status") or "").strip()
                    if status not in USER_EVENT_STATUSES:
                        allowed = ", ".join(sorted(USER_EVENT_STATUSES))
                        raise ValueError(
                            f"Status {status!r} cannot be set manually (choose one of: {allowed})"
                        )
                    for eid in ids:
                        self.app.engine.cancel_active_runs_for_event(eid)
                    with Store(self.app.db_path) as store:
                        updated_ids = store.set_events_status_batch(ids, status)
                    if status == "pending":
                        self.app.background_poller.notify_slot_free()
                    self.app.event_bus.publish(
                        "events_updated", {"event_ids": updated_ids, "status": status}
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "action": "status",
                            "status": status,
                            "updated_ids": updated_ids,
                        },
                    )
                    return

                if action == "dispatch_now":
                    with Store(self.app.db_path) as store:
                        released = store.release_events_now(ids)
                    self.app.background_poller.notify_slot_free()
                    self.app.event_bus.publish("events_updated", {"event_ids": ids})
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "action": "dispatch_now", "released": released},
                    )
                    return

                if action == "run":
                    slug = str(body.get("workflow_slug") or "").strip()
                    if not slug:
                        raise ValueError("workflow_slug is required")
                    with Store(self.app.db_path) as store:
                        if store.get_workflow(slug) is None:
                            raise ValueError(f"Unknown workflow {slug!r}")
                        store.release_events_now(ids)
                    started: list[dict[str, int]] = []
                    errors: list[dict[str, Any]] = []
                    for eid in ids:
                        try:
                            run = self.app.engine.start_workflow_by_slug(
                                event_id=eid, workflow_slug=slug
                            )
                            started.append({"event_id": eid, "run_id": run.id})
                        except Exception as exc:
                            errors.append({"event_id": eid, "error": str(exc)})
                    self.app.event_bus.publish("events_updated", {"event_ids": ids})
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "action": "run",
                            "workflow_slug": slug,
                            "started": started,
                            "errors": errors,
                        },
                    )
                    return

                raise ValueError(f"Unsupported batch action {action!r}")

            if m := re.fullmatch(r"/api/events/(\d+)/dispatch", path):
                event_id = int(m.group(1))
                with Store(self.app.db_path) as store:
                    if store.get_event(event_id) is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Event not found"})
                        return
                    released = store.release_events_now([event_id])
                self.app.background_poller.notify_slot_free()
                self.app.event_bus.publish("events_updated", {"event_id": event_id})
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "event_id": event_id, "released": released},
                )
                return

            if m := re.fullmatch(r"/api/events/(\d+)/status", path):
                event_id = int(m.group(1))
                status = str(body.get("status") or "").strip()
                if status not in USER_EVENT_STATUSES:
                    allowed = ", ".join(sorted(USER_EVENT_STATUSES))
                    raise ValueError(
                        f"Status {status!r} cannot be set manually (choose one of: {allowed})"
                    )
                self.app.engine.cancel_active_runs_for_event(event_id)
                with Store(self.app.db_path) as store:
                    ok = store.set_event_status(event_id, status)
                if not ok:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Event not found"})
                    return
                if status == "pending":
                    self.app.background_poller.notify_slot_free()
                self.app.event_bus.publish("events_updated", {"event_id": event_id})
                self._send_json(HTTPStatus.OK, {"ok": True, "event_id": event_id, "status": status})
                return

            if m := re.fullmatch(r"/api/events/(\d+)/runs", path):
                event_id = int(m.group(1))
                slug = str(body.get("workflow_slug") or "custom").strip() or "custom"
                label = str(body.get("workflow_label") or "").strip()
                steps_input = body.get("steps")
                if steps_input is None:
                    run = self.app.engine.start_workflow_by_slug(
                        event_id=event_id, workflow_slug=slug
                    )
                else:
                    label = label or slug
                    max_turns = max(1, int(body.get("max_turns", 12)))
                    steps = normalize_steps(steps_input)
                    run = self.app.engine.start_run(
                        event_id=event_id,
                        workflow_slug=slug,
                        workflow_label=label,
                        steps=steps,
                        max_turns=max_turns,
                    )
                self._send_json(HTTPStatus.CREATED, {"run": run.to_dict()})
                return

            if m := re.fullmatch(r"/api/runs/(\d+)/continue", path):
                run_id = int(m.group(1))
                steering = str(body.get("steering") or "")
                run = self.app.engine.continue_run(run_id, steering=steering)
                self._send_json(HTTPStatus.OK, {"run": run.to_dict()})
                return

            if m := re.fullmatch(r"/api/runs/(\d+)/pause", path):
                run_id = int(m.group(1))
                run = self.app.engine.pause_after_current(run_id)
                self._send_json(HTTPStatus.OK, {"run": run.to_dict()})
                return

            if m := re.fullmatch(r"/api/runs/(\d+)/goto", path):
                run_id = int(m.group(1))
                if "step_index" not in body:
                    raise ValueError("step_index is required")
                step_index = int(body["step_index"])
                feedback = str(body.get("feedback") or "")
                resume_session = bool(body.get("resume_session", True))
                overrides = body.get("step_overrides")
                if overrides is not None and not isinstance(overrides, dict):
                    raise ValueError("step_overrides must be an object")
                if overrides:
                    if "runner" in overrides:
                        overrides["runner"] = normalize_runner(overrides["runner"])
                    if (
                        overrides.get("harness")
                        and overrides.get("runner", "agent") == "agent"
                        and overrides["harness"] not in HARNESSES
                    ):
                        raise ValueError(f"Unknown harness {overrides['harness']!r}")
                    if "prompt" in overrides:
                        validate_template_syntax(str(overrides["prompt"] or ""))
                    if "outputs" in overrides:
                        overrides["outputs"] = normalize_outputs(overrides["outputs"])
                    if "decisions" in overrides:
                        overrides["decisions"] = normalize_decisions(overrides["decisions"])
                    if "routes" in overrides:
                        overrides["routes"] = normalize_routes(overrides["routes"])
                run = self.app.engine.goto_step(
                    run_id,
                    step_index=step_index,
                    feedback=feedback,
                    resume_session=resume_session,
                    step_overrides=overrides,
                )
                self._send_json(HTTPStatus.OK, {"run": run.to_dict()})
                return

            if m := re.fullmatch(r"/api/runs/(\d+)/exit", path):
                run_id = int(m.group(1))
                keep_output = bool(body.get("keep_output", True))
                ev_status_raw = body.get("event_status")
                ev_status = str(ev_status_raw).strip() if ev_status_raw else None
                if ev_status is not None and ev_status not in _VALID_EXIT_EVENT_STATUSES:
                    raise ValueError(f"Invalid event_status {ev_status!r}")
                run = self.app.engine.exit_early(
                    run_id,
                    keep_output=keep_output,
                    event_status=ev_status,
                )
                self._send_json(HTTPStatus.OK, {"run": run.to_dict()})
                return

            if m := re.fullmatch(r"/api/runs/(\d+)/vars", path):
                run_id = int(m.group(1))
                step_index = int(body.get("step_index", 0))
                raw_vars = body.get("variables")
                if not isinstance(raw_vars, dict):
                    raise ValueError("variables must be an object")
                cleaned = {str(k): str(v) for k, v in raw_vars.items()}
                run = self.app.engine.set_step_vars_manual(
                    run_id, step_index=step_index, variables=cleaned
                )
                self._send_json(HTTPStatus.OK, {"run": run.to_dict()})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except LookupError as err:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(err)})
        except (ValueError, RuntimeError) as err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(err)})
        except Exception as err:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(err)})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            if m := re.fullmatch(r"/api/workflows/([a-zA-Z0-9_-]+)", path):
                slug = m.group(1)
                with Store(self.app.db_path) as store:
                    cfg = load_config(self.app.config_path)
                    existing = store.list_workflows()
                    in_use = slug in cfg.server.triggers.values() or any(
                        r.get("action") == "workflow" and r.get("target") == slug
                        for w in existing
                        if w.slug != slug
                        for step in w.steps
                        for r in step.get("routes", [])
                    )
                    if in_use:
                        self._send_json(
                            HTTPStatus.CONFLICT,
                            {"error": "Remove triggers or routes pointing to this workflow first"},
                        )
                        return
                    deleted = store.delete_workflow(slug)
                    workflows = [w.to_dict() for w in store.list_workflows()]
                self.app.event_bus.publish("workflows_updated", {"workflows": workflows})
                self._send_json(HTTPStatus.OK, {"deleted": deleted, "workflows": workflows})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except Exception as err:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(err)})

    def _handle_sse(self, *, compact: bool) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        sub = self.app.event_bus.subscribe()
        try:
            self._write_sse("poll_status", self.app.background_poller.snapshot())
            while True:
                try:
                    ev_name, payload = sub.get(timeout=15.0)
                    if compact and ev_name == "run_updated":
                        payload = {"run_id": payload["run"]["id"]}
                    elif compact and ev_name == "workflows_updated":
                        payload = {}
                    self._write_sse(ev_name, payload)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.app.event_bus.unsubscribe(sub)

    def _write_sse(self, event_name: str, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False)
        frame = f"event: {event_name}\ndata: {encoded}\n\n".encode()
        self.wfile.write(frame)
        self.wfile.flush()
