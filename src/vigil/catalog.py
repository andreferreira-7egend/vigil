"""Dynamic harness and decision-provider model discovery with TTL caching."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from conclave import HARNESSES

from vigil.config import AppConfig, DecisionModel, resolve_secret
from vigil.http_client import HttpTransport, request_json, urllib_transport

_CACHE_TTL_SECONDS = 300.0
_AGY_EFFORT_SUFFIX_RE = re.compile(r"-(?:none|low|medium|high|xhigh|max)$", re.IGNORECASE)

_cache_lock = threading.Lock()
_catalog_cache: dict[str, tuple[float, dict[str, Any]]] = {}


@dataclass
class ModelOption:
    id: str
    label: str
    efforts: list[str] = field(default_factory=list)
    effort_baked: bool = False


def clear_catalog_cache() -> None:
    """Clear the in-memory harness discovery cache (primarily for tests)."""
    with _cache_lock:
        _catalog_cache.clear()


def installed_harnesses() -> dict[str, bool]:
    """Return install availability on PATH for all harnesses supported by `conclave`."""
    return {name: bool(shutil.which(name)) for name in sorted(HARNESSES)}


def require_harness(name: str) -> str:
    """Resolve executable path for `name` or raise `ValueError`."""
    if name not in HARNESSES:
        raise ValueError(f"Unknown harness {name!r}")
    path = shutil.which(name)
    if not path:
        raise ValueError(f"{name} is not installed or is missing from the server's PATH")
    return path


def _codex_models() -> list[ModelOption]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    data = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
    return [
        ModelOption(
            m["slug"],
            m.get("display_name") or m["slug"],
            [
                level["effort"]
                for level in m.get("supported_reasoning_levels", [])
                if level.get("effort")
            ],
        )
        for m in data["models"]
        if m.get("slug") and m.get("visibility", "list") == "list"
    ]


def _claude_models() -> list[ModelOption]:
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    files = (home / "cache" / "model-catalog").glob("*.json")
    for path in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True):
        data = json.loads(path.read_text(encoding="utf-8"))
        config = data.get("catalog", {}).get("config", {})
        if not config.get("models"):
            continue
        return [
            ModelOption(
                m["id"],
                m.get("name") or m["id"],
                [v for v in m.get("runtime", {}).get("effort_levels", []) if isinstance(v, str)],
            )
            for m in config["models"]
            if m.get("id")
        ]
    return []


def _list_command(exe: str, argument: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [exe, argument],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=12,
        check=True,
        env={**os.environ, "NO_COLOR": "1"},
    )


def _agy_efforts(exe: str) -> list[str]:
    try:
        proc = _list_command(exe, "--help")
        match = re.search(r"--effort[^\n]*?\(([a-zA-Z0-9_|-]+)\)", proc.stdout + proc.stderr)
        return match[1].split("|") if match else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _command_models(
    name: str, exe: str, *, agy_efforts: list[str] | None = None
) -> list[ModelOption]:
    proc = _list_command(exe, "models")
    seen: set[str] = set()
    options: list[ModelOption] = []
    for raw in proc.stdout.splitlines():
        key, _, display = raw.strip().partition("\t")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:#@+-]{0,255}", key):
            continue
        if key in seen or (name == "opencode" and "/" not in key):
            continue
        seen.add(key)
        baked = name == "agy" and bool(_AGY_EFFORT_SUFFIX_RE.search(key))
        per_model_efforts = [] if baked else list(agy_efforts or [])
        options.append(
            ModelOption(
                key,
                display.strip() or key,
                efforts=per_model_efforts,
                effort_baked=baked,
            )
        )
    return options


def harness_catalog(name: str, *, refresh: bool = False) -> dict[str, Any]:
    """Discover available models and reasoning efforts for a harness (cached with TTL)."""
    exe = require_harness(name)
    now = time.monotonic()
    if not refresh:
        with _cache_lock:
            cached = _catalog_cache.get(name)
            if cached is not None and cached[0] > now:
                return copy.deepcopy(cached[1])

    sources = {"claude": "Claude Code model catalog", "codex": "Codex model cache"}
    provider = sources.get(name, f"{name} models")
    detail = ""
    entries: list[ModelOption] = []
    efforts: list[str] = []
    try:
        if name == "codex":
            entries = _codex_models()
        elif name == "claude":
            entries = _claude_models()
        elif name == "agy":
            efforts = _agy_efforts(exe)
            entries = _command_models(name, exe, agy_efforts=efforts)
        elif name == "opencode":
            entries = _command_models(name, exe)
    except subprocess.TimeoutExpired:
        detail = "Discovery timed out. Refresh or enter a model ID."
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        subprocess.CalledProcessError,
    ):
        detail = f"Could not read the {provider}. Refresh or enter a model ID."
    if not entries and not detail:
        detail = "No models listed. Use the harness default or enter a model ID."

    payload: dict[str, Any] = {
        "source": provider,
        "models": [asdict(option) for option in entries],
        "efforts": efforts,
        "detail": detail,
    }
    if entries or not detail:
        with _cache_lock:
            _catalog_cache[name] = (time.monotonic() + _CACHE_TTL_SECONDS, copy.deepcopy(payload))
    return payload


def provider_catalog(
    cfg: AppConfig, profile: DecisionModel, transport: HttpTransport = urllib_transport
) -> list[str]:
    """Query a Gemini or OpenAI-compatible provider for available model IDs."""
    gemini = profile.provider == "gemini"
    headers = {"Accept": "application/json"}
    if profile.api_key_name:
        credential = resolve_secret(cfg, profile.api_key_name)
        if gemini:
            headers["x-goog-api-key"] = credential
        else:
            headers["Authorization"] = f"Bearer {credential}"
    endpoint = profile.base_url.rstrip("/") + ("/v1beta/models" if gemini else "/models")
    url = endpoint
    result: set[str] = set()
    seen: set[str] = set()
    while url not in seen and len(seen) < 10:
        seen.add(url)
        body = request_json(url, headers=headers, timeout=10, retries=0, transport=transport).json()
        models = body.get("models" if gemini else "data") if isinstance(body, dict) else None
        if not isinstance(models, list):
            raise ValueError("This provider does not expose a model list")
        for model in models:
            if not isinstance(model, dict):
                continue
            key = model.get("name" if gemini else "id")
            if not isinstance(key, str) or not key.strip():
                continue
            if gemini:
                if "decision" not in key.lower():
                    continue
                key = key.removeprefix("models/")
            result.add(key)
        token = body.get("nextPageToken")
        if not gemini or not token:
            break
        url = endpoint + "?" + urlencode({"pageToken": token})
    return sorted(result)
