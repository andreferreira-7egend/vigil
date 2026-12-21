"""XDG workspace paths, TOML configuration, and managed `.env` secrets."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import tomlkit

SlackBackend = Literal["mcp", "claude-mock"]

_SECRET_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_MODEL_KEY_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


def default_config_path() -> Path:
    """Return the user config file path under XDG_CONFIG_HOME."""
    override = os.environ.get("VIGIL_CONFIG")
    if override:
        return Path(override).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "vigil" / "config.toml"


def default_data_dir() -> Path:
    """Return the data directory path under XDG_DATA_HOME."""
    override = os.environ.get("VIGIL_DATA_DIR")
    if override:
        return Path(override).expanduser()
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "vigil"


def write_private(path: Path, text: str) -> None:
    """Atomically write `text` to `path` with owner-only permissions (`0600`)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


@dataclass(slots=True)
class GitHubConfig:
    """GitHub poller settings."""

    enabled: bool = False
    reasons: tuple[str, ...] = ("review_requested", "mention", "comment", "author", "assign")
    subject_types: tuple[str, ...] = ("PullRequest", "Issue")
    include_review_search: bool = True
    lookback_hours: int = 168
    ignore_self: bool = True
    max_pages: int = 5
    use_gh_cli: bool = False
    debounce_seconds: int = 0
    max_wait_seconds: int = 300
    context_messages: int = 10


@dataclass(slots=True)
class AdoConfig:
    """Azure DevOps poller settings."""

    enabled: bool = False
    org: str = ""
    projects: tuple[str, ...] = ()
    lookback_hours: int = 168
    overlap_minutes: int = 5
    token_env_vars: tuple[str, ...] = ("ADO_PAT",)
    use_az_cli: bool = False
    ignore_self: bool = True
    max_items_per_poll: int = 200
    debounce_seconds: int = 0
    max_wait_seconds: int = 300
    context_messages: int = 10


@dataclass(slots=True)
class SlackConfig:
    """Slack poller settings."""

    enabled: bool = False
    backend: SlackBackend = "mcp"
    mcp_url: str = "https://mcp.slack.com/mcp"
    oauth_client_id: str = "1601185624273.8899143856786"
    callback_port: int = 3118
    scopes: tuple[str, ...] = (
        "channels:history",
        "groups:history",
        "im:history",
        "mpim:history",
        "channels:read",
        "groups:read",
        "im:read",
        "mpim:read",
        "users:read",
        "users:read.email",
        "search:read.public",
        "search:read.private",
        "search:read.mpim",
        "search:read.im",
    )
    user_id: str | None = None
    lookback_hours: int = 168
    include_to_me: bool = True
    hydrate_threads: bool = True
    ignore_self: bool = True
    debounce_seconds: int = 0
    max_wait_seconds: int = 300
    context_messages: int = 10
    claude_bin: str = "claude"
    claude_plugin_dir: Path | None = None
    claude_mcp_config: Path | None = None


@dataclass(slots=True)
class VigilConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8788
    require_token: bool = False
    debounce_seconds: int = 0
    max_wait_seconds: int = 300

    def address(self) -> tuple[str, int]:
        try:
            ipaddress.ip_address(self.host)
        except ValueError as exc:
            raise ValueError("Enter a local IP for Vigil messages") from exc
        if not 1 <= self.port <= 65535:
            raise ValueError("Message port must be between 1 and 65535")
        return self.host, self.port


@dataclass(slots=True)
class ServerConfig:
    """Local dashboard HTTP server, background poller, and source triggers."""

    host: str = "127.0.0.1"
    port: int = 8787
    poll_interval_seconds: int = 60
    auto_poll: bool = False
    max_parallel_runs: int = 3
    triggers: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class DecisionModel:
    """Configured classification/scoring model endpoint and rate limits."""

    label: str
    provider: Literal["gemini", "openai"]
    model: str
    base_url: str
    api_key_name: str = ""
    rpm: int = 0
    daily: int = 0
    timeout_seconds: float = 30.0
    max_input_chars: int = 12000


def validate_secret_name(name: str) -> None:
    """Validate an environment variable key name."""
    if not _SECRET_NAME_RE.fullmatch(name):
        raise ValueError("Enter an environment variable name such as GEMINI_API_KEY")


def parse_models(raw: Any) -> dict[str, DecisionModel]:
    """Validate `[models.<slug>]` definitions."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Models must be a table")
    models: dict[str, DecisionModel] = {}
    for key, data in raw.items():
        if not _MODEL_KEY_RE.fullmatch(str(key)) or not isinstance(data, dict):
            raise ValueError(f"Invalid model profile {key!r}")
        provider = str(data.get("provider") or "gemini").strip().lower()
        if provider not in ("gemini", "openai"):
            raise ValueError(f"Select a provider ('gemini' or 'openai') for {key}")
        profile = DecisionModel(
            label=str(data.get("label") or key).strip(),
            provider=provider,  # type: ignore[arg-type]
            model=str(data.get("model") or "").strip(),
            base_url=str(data.get("base_url") or "").strip().rstrip("/"),
            api_key_name=str(data.get("api_key_name") or "").strip(),
            rpm=int(data.get("rpm", 0)),
            daily=int(data.get("daily", 0)),
            timeout_seconds=float(data.get("timeout_seconds", 30.0)),
            max_input_chars=int(data.get("max_input_chars", 12000)),
        )
        if not profile.model:
            raise ValueError(f"Select a model ID for {key}")
        url = urlsplit(profile.base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Use an HTTP(S) base URL without credentials or query parameters")
        if profile.api_key_name or profile.provider == "gemini":
            validate_secret_name(profile.api_key_name)
        if (
            profile.rpm < 0
            or profile.daily < 0
            or not 0 < profile.timeout_seconds <= 3600
            or profile.max_input_chars < 1
        ):
            raise ValueError(f"Invalid limits for model {key}")
        models[str(key)] = profile
    return models


@dataclass(slots=True)
class AppConfig:
    """Single-workspace configuration and local file locations."""

    config_path: Path = field(default_factory=default_config_path)
    data_dir: Path = field(default_factory=default_data_dir)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    ado: AdoConfig = field(default_factory=AdoConfig)
    slack: SlackConfig = field(default_factory=SlackConfig)
    vigil: VigilConfig = field(default_factory=VigilConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    models: dict[str, DecisionModel] = field(default_factory=dict)

    @property
    def managed_env(self) -> Path:
        return self.config_path.parent / "secrets" / ".env"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def slack_token_path(self) -> Path:
        return self.data_dir / "slack-token.json"

    @property
    def slack_mcp_config_path(self) -> Path:
        return self.slack.claude_mcp_config or (self.data_dir / "slack-mcp.json")

    def source_enabled(self, name: str) -> bool:
        """Return whether the named source plugin is enabled."""
        if name == "github":
            return self.github.enabled
        if name == "ado":
            return self.ado.enabled
        if name == "slack":
            return self.slack.enabled
        if name == "vigil":
            return self.vigil.enabled
        return False

    def source_debounce(self, name: str) -> tuple[int, int]:
        """Return `(debounce_seconds, max_wait_seconds)` configured for `name`."""
        if name == "github":
            return self.github.debounce_seconds, self.github.max_wait_seconds
        if name == "ado":
            return self.ado.debounce_seconds, self.ado.max_wait_seconds
        if name == "slack":
            return self.slack.debounce_seconds, self.slack.max_wait_seconds
        if name == "vigil":
            return self.vigil.debounce_seconds, self.vigil.max_wait_seconds
        return 0, 0


def _as_tuple(raw: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None:
        return default
    if isinstance(raw, list | tuple):
        return tuple(str(x) for x in raw if str(x).strip())
    raise ValueError(f"Expected list of strings, got {type(raw).__name__}")


def _empty_workspace_toml(data_dir: Path | None) -> str:
    doc: dict[str, Any] = {}
    if data_dir is not None:
        doc["data_dir"] = str(data_dir)
    doc.update(
        {
            "server": {"auto_poll": False, "poll_interval_seconds": 60, "max_parallel_runs": 3},
            "github": {"enabled": False},
            "ado": {"enabled": False, "org": "", "token_env_vars": ["ADO_PAT"]},
            "slack": {"enabled": False},
            "vigil": {"enabled": False},
            "models": {},
        }
    )
    return tomlkit.dumps(doc)


def open_workspace(config_path: Path | None = None) -> AppConfig:
    """Open or initialize the workspace `config.toml` and data directory."""
    resolved = (config_path or default_config_path()).expanduser()
    if not resolved.exists():
        isolated_data = resolved.parent / "data" if config_path is not None else None
        data_dir = isolated_data or default_data_dir()
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(resolved, _empty_workspace_toml(isolated_data))
    return load_config(resolved)


def load_config(config_path: Path | None = None) -> AppConfig:
    """Load configuration from TOML if present, falling back to empty workspace defaults."""
    resolved = (config_path or default_config_path()).expanduser()
    raw_toml = resolved.read_text(encoding="utf-8") if resolved.exists() else ""
    return parse_config_toml(raw_toml, resolved)


def parse_config_toml(raw_toml: str, resolved_path: Path | None = None) -> AppConfig:
    """Parse and validate TOML text into `AppConfig`."""
    resolved = (resolved_path or default_config_path()).expanduser()
    data: dict[str, Any] = tomllib.loads(raw_toml) if raw_toml.strip() else {}
    return _build_app_config(data, resolved)


def _build_app_config(data: dict[str, Any], resolved: Path) -> AppConfig:
    gh_raw = data.get("github") or {}
    ado_raw = data.get("ado") or {}
    slack_raw = data.get("slack") or {}
    server_raw = data.get("server") or {}
    vigil_raw = data.get("vigil", {})
    if not isinstance(vigil_raw, dict):
        raise ValueError("vigil must be a table")
    for key in ("enabled", "require_token"):
        if key in vigil_raw and not isinstance(vigil_raw[key], bool):
            raise ValueError(f"vigil.{key} must be true or false")
    vigil_def = VigilConfig()

    backend = str(slack_raw.get("backend", "mcp"))
    if backend not in ("mcp", "claude-mock"):
        raise ValueError(f"Unsupported slack.backend: {backend!r}")

    plugin_dir_raw = slack_raw.get("claude_plugin_dir")
    plugin_dir = Path(str(plugin_dir_raw)).expanduser() if plugin_dir_raw else None
    mcp_cfg_raw = slack_raw.get("claude_mcp_config")
    mcp_cfg = Path(str(mcp_cfg_raw)).expanduser() if mcp_cfg_raw else None

    gh_def = GitHubConfig()
    ado_def = AdoConfig()
    slack_def = SlackConfig()

    raw_triggers = server_raw.get("triggers") or {}
    if not isinstance(raw_triggers, dict):
        raise ValueError("server.triggers must be a table of source = workflow_slug")

    data_dir_val = (
        Path(str(data["data_dir"])).expanduser() if data.get("data_dir") else default_data_dir()
    )

    return AppConfig(
        config_path=resolved,
        data_dir=data_dir_val,
        github=GitHubConfig(
            enabled=bool(gh_raw.get("enabled", False)),
            reasons=_as_tuple(gh_raw.get("reasons"), gh_def.reasons),
            subject_types=_as_tuple(gh_raw.get("subject_types"), gh_def.subject_types),
            include_review_search=bool(gh_raw.get("include_review_search", True)),
            lookback_hours=max(1, int(gh_raw.get("lookback_hours", 168))),
            ignore_self=bool(gh_raw.get("ignore_self", True)),
            max_pages=max(1, int(gh_raw.get("max_pages", 5))),
            use_gh_cli=bool(gh_raw.get("use_gh_cli", False)),
            debounce_seconds=max(0, min(3600, int(gh_raw.get("debounce_seconds", 0)))),
            max_wait_seconds=max(0, min(86400, int(gh_raw.get("max_wait_seconds", 300)))),
            context_messages=max(0, min(50, int(gh_raw.get("context_messages", 10)))),
        ),
        ado=AdoConfig(
            enabled=bool(ado_raw.get("enabled", False)),
            org=str(ado_raw.get("org", "")).strip(),
            projects=_as_tuple(ado_raw.get("projects"), ()),
            lookback_hours=max(1, int(ado_raw.get("lookback_hours", 168))),
            overlap_minutes=max(0, int(ado_raw.get("overlap_minutes", 5))),
            token_env_vars=_as_tuple(ado_raw.get("token_env_vars"), ado_def.token_env_vars),
            use_az_cli=bool(ado_raw.get("use_az_cli", False)),
            ignore_self=bool(ado_raw.get("ignore_self", True)),
            max_items_per_poll=max(1, int(ado_raw.get("max_items_per_poll", 200))),
            debounce_seconds=max(0, min(3600, int(ado_raw.get("debounce_seconds", 0)))),
            max_wait_seconds=max(0, min(86400, int(ado_raw.get("max_wait_seconds", 300)))),
            context_messages=max(0, min(50, int(ado_raw.get("context_messages", 10)))),
        ),
        slack=SlackConfig(
            enabled=bool(slack_raw.get("enabled", False)),
            backend=backend,  # type: ignore[arg-type]
            mcp_url=str(slack_raw.get("mcp_url", slack_def.mcp_url)).strip(),
            oauth_client_id=str(
                slack_raw.get("oauth_client_id", slack_def.oauth_client_id)
            ).strip(),
            callback_port=int(slack_raw.get("callback_port", 3118)),
            scopes=_as_tuple(slack_raw.get("scopes"), slack_def.scopes),
            user_id=str(slack_raw["user_id"]).strip() if slack_raw.get("user_id") else None,
            lookback_hours=max(1, int(slack_raw.get("lookback_hours", 168))),
            include_to_me=bool(slack_raw.get("include_to_me", True)),
            hydrate_threads=bool(slack_raw.get("hydrate_threads", True)),
            ignore_self=bool(slack_raw.get("ignore_self", True)),
            debounce_seconds=max(0, min(3600, int(slack_raw.get("debounce_seconds", 0)))),
            max_wait_seconds=max(0, min(86400, int(slack_raw.get("max_wait_seconds", 300)))),
            context_messages=max(0, min(50, int(slack_raw.get("context_messages", 10)))),
            claude_bin=str(slack_raw.get("claude_bin", "claude")).strip() or "claude",
            claude_plugin_dir=plugin_dir,
            claude_mcp_config=mcp_cfg,
        ),
        vigil=VigilConfig(
            enabled=bool(vigil_raw.get("enabled", False)),
            host=str(vigil_raw.get("host", vigil_def.host)).strip(),
            port=int(vigil_raw.get("port", vigil_def.port)),
            require_token=bool(vigil_raw.get("require_token", False)),
            debounce_seconds=max(0, min(3600, int(vigil_raw.get("debounce_seconds", 0)))),
            max_wait_seconds=max(0, min(86400, int(vigil_raw.get("max_wait_seconds", 300)))),
        ),
        server=ServerConfig(
            host=str(server_raw.get("host", "127.0.0.1")).strip() or "127.0.0.1",
            port=int(server_raw.get("port", 8787)),
            poll_interval_seconds=max(5, int(server_raw.get("poll_interval_seconds", 60))),
            auto_poll=bool(server_raw.get("auto_poll", False)),
            max_parallel_runs=max(1, min(32, int(server_raw.get("max_parallel_runs", 3)))),
            triggers={str(k): str(v) for k, v in raw_triggers.items()},
        ),
        models=parse_models(data.get("models")),
    )


def patch_toml_sections(existing_toml: str, updates: dict[str, dict[str, Any]]) -> str:
    """Apply structured section patches to TOML while preserving unrelated keys/comments."""
    doc = tomlkit.parse(existing_toml)
    for section, fields in updates.items():
        if not isinstance(fields, dict):
            raise ValueError(f"Invalid settings for {section}")
        parent: Any = doc
        *parts, key = section.split(".")
        for name in parts:
            if name not in parent:
                parent[name] = tomlkit.table()
            parent = parent[name]
        if key not in parent or section in {"models", "server.triggers"}:
            parent[key] = fields
        else:
            parent[key].update(fields)
    return tomlkit.dumps(doc)


def app_config_summary(config: AppConfig) -> dict[str, Any]:
    """Serialize sanitized config state for the dashboard API."""
    return {
        "config_path": str(config.config_path),
        "data_dir": str(config.data_dir),
        "sources": {
            "github": asdict(config.github),
            "vigil": asdict(config.vigil),
            "ado": asdict(config.ado),
            "slack": {
                **asdict(config.slack),
                "claude_plugin_dir": str(config.slack.claude_plugin_dir or ""),
                "claude_mcp_config": str(config.slack.claude_mcp_config or ""),
                "authenticated": config.slack_token_path.is_file(),
            },
        },
        "server": asdict(config.server),
        "models": {k: asdict(v) for k, v in config.models.items()},
    }


def parse_dotenv(path: Path) -> dict[str, str]:
    """Parse a `.env` file strictly without consulting `os.environ`."""
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] == '"':
            try:
                decoded = json.loads(val)
                val = str(decoded)
            except json.JSONDecodeError:
                val = val[1:-1]
        elif len(val) >= 2 and val[0] == val[-1] and val[0] == "'":
            val = val[1:-1]
        elif "#" in val:
            val = val.split("#", 1)[0].strip()
        values[key] = val
    return values


def managed_secrets(config: AppConfig) -> dict[str, str]:
    """Read all workspace-managed secrets from `secrets/.env`."""
    return parse_dotenv(config.managed_env) if config.managed_env.is_file() else {}


def resolve_secret(config: AppConfig, key_name: str) -> str:
    """Resolve `key_name` strictly from workspace `secrets/.env` (never `os.environ`)."""
    secret = managed_secrets(config).get(key_name, "").strip()
    if not secret:
        raise RuntimeError(f"Save {key_name} in Environment first")
    return secret


def save_secret(config: AppConfig, name: str, value: str | None) -> None:
    """Save or delete a single-line secret in `secrets/.env` with `0600` permissions."""
    validate_secret_name(name)
    current = managed_secrets(config)
    if value is None:
        current.pop(name, None)
    elif not value.strip() or len(value) > 8192 or "\n" in value or "\r" in value or "\0" in value:
        raise ValueError("Enter a non-empty, single-line secret")
    else:
        current[name] = value.strip()
    lines = "".join(f"{key}={json.dumps(item)}\n" for key, item in sorted(current.items()))
    write_private(config.managed_env, lines)


def secret_status(config: AppConfig) -> dict[str, str]:
    """Return status (`saved` or `missing`) for managed and referenced secrets."""
    managed = managed_secrets(config)
    states: dict[str, str] = dict.fromkeys(managed, "saved")
    for spec in config.models.values():
        key = spec.api_key_name
        if key and key not in states:
            states[key] = "missing"
    if (
        config.github.enabled
        and not config.github.use_gh_cli
        and "GITHUB_TOKEN" not in states
        and "GH_TOKEN" not in states
    ):
        states["GITHUB_TOKEN"] = "missing"
    if (
        config.ado.enabled
        and not config.ado.use_az_cli
        and config.ado.token_env_vars
        and not any(var in states for var in config.ado.token_env_vars)
    ):
        states[config.ado.token_env_vars[0]] = "missing"
    if config.vigil.require_token:
        states.setdefault("VIGIL_TOKEN", "missing")
    return states
