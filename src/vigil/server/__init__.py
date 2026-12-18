"""Local HTTP + SSE dashboard application server."""

from __future__ import annotations

import threading
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from conclave import HARNESSES

from vigil.catalog import installed_harnesses
from vigil.config import app_config_summary, load_config, open_workspace, secret_status
from vigil.runner import BackgroundPoller, EventBus, StepExecutor, WorkflowEngine
from vigil.server.handlers import DashboardRequestHandler, SlackLogin, build_counts
from vigil.sources import source_schemas
from vigil.store import Store


class _DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class DashboardApp:
    """Shared coordinator backing HTTP API handlers, SSE stream, and background workers."""

    def __init__(
        self,
        *,
        config_path: Path | None = None,
        host: str | None = None,
        port: int | None = None,
        poll_interval_seconds: int | None = None,
        auto_poll: bool = True,
        default_cwd: Path | None = None,
        step_executor: StepExecutor | None = None,
        start_poller: bool = True,
    ) -> None:
        cfg = open_workspace(config_path)
        self.config_path = cfg.config_path
        self.settings_lock = threading.Lock()
        self.slack_login = SlackLogin()
        self.db_path = cfg.db_path
        self.host = host or cfg.server.host
        self.port = cfg.server.port if port is None else port
        interval = (
            cfg.server.poll_interval_seconds
            if poll_interval_seconds is None
            else poll_interval_seconds
        )

        self.event_bus = EventBus()
        self.engine = WorkflowEngine(
            db_path=self.db_path,
            config_path=self.config_path,
            event_bus=self.event_bus,
            default_cwd=default_cwd,
            step_executor=step_executor,
        )
        self.background_poller = BackgroundPoller(
            config_path=self.config_path,
            event_bus=self.event_bus,
            interval_seconds=interval,
            auto_poll_enabled=auto_poll and cfg.server.auto_poll,
            engine=self.engine,
        )
        self.engine.set_on_slot_free(self.background_poller.notify_slot_free)
        self._start_poller = start_poller
        self._httpd: ThreadingHTTPServer | None = None
        self._shutdown_lock = threading.Lock()

    def bind(self) -> tuple[str, int]:
        handler_cls = partial(DashboardRequestHandler, app=self)
        self._httpd = _DashboardHTTPServer((self.host, self.port), handler_cls)
        try:
            self.engine.recover_on_startup()
            if self._start_poller:
                self.background_poller.start()
        except Exception:
            self._httpd.server_close()
            self._httpd = None
            raise
        actual_host, actual_port = self._httpd.server_address[:2]
        return str(actual_host), int(actual_port)

    def serve_forever(self) -> None:
        if self._httpd is None:
            self.bind()
        httpd = self._httpd
        assert httpd is not None
        try:
            httpd.serve_forever(poll_interval=0.5)
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        with self._shutdown_lock:
            httpd = self._httpd
            self._httpd = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        self.background_poller.stop()
        self.engine.shutdown()

    def state_payload(self) -> dict[str, Any]:
        cfg = load_config(self.config_path)
        with Store(self.db_path) as store:
            totals = store.status_totals()
            workflows = [w.to_dict() for w in store.list_workflows()]
            active_count = store.count_active_runs()
        counts = build_counts(totals, active_runs=active_count)
        return {
            "poller": self.background_poller.snapshot(),
            "settings": app_config_summary(cfg),
            "source_schemas": source_schemas(),
            "secrets": secret_status(cfg),
            "env_path": str(cfg.managed_env),
            "installed": installed_harnesses(),
            "counts": counts,
            "harnesses": sorted(HARNESSES),
            "config_path": str(cfg.config_path),
            "workflows": workflows,
        }


__all__ = ["DashboardApp", "DashboardRequestHandler", "SlackLogin"]
