"""Workflow step validation, Jinja2 sandboxed templating, handoff contracts, and routing."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from jinja2 import ChainableUndefined, meta
from jinja2.sandbox import SandboxedEnvironment

from vigil.config import VigilConfig, validate_secret_name
from vigil.shell import SHELLS, shellquote

_VAR_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_STEP_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_SLUG_STRIP_RE = re.compile(r"[^a-zA-Z0-9_-]+")

_VALID_VAR_TYPES = frozenset({"enum", "text"})
_VALID_DECISION_TYPES = frozenset({"noul", "choice", "score"})
_VALID_RUNNERS = frozenset({"condition", "decision", "agent", "wait", "shell", "send"})
_RUNNER_ALIASES = {"conclave": "agent", "gemini_decision": "decision"}
_VALID_ACTIONS = frozenset({"next", "pause", "goto", "workflow", "exit"})
_ACTION_ALIASES = {"pipeline": "workflow"}
_VALID_EXIT_STATUSES = frozenset({"done", "review", "ignored", "pending"})

_RESERVED_CTX_KEYS = frozenset(
    {
        "conversation",
        "event",
        "event_context",
        "event_message",
        "max_turns",
        "prev_output",
        "previous_messages",
        "result_file",
        "step",
        "step_outputs",
        "steps",
        "steering",
        "total_turns",
        "vars",
    }
)

_JINJA_ENV = SandboxedEnvironment(
    undefined=ChainableUndefined,
    autoescape=False,
    trim_blocks=True,
    lstrip_blocks=True,
)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if isinstance(value, ChainableUndefined):
            return default
        s = str(value).strip()
        return float(s) if s else default
    except (TypeError, ValueError):
        return default


def _safe_lower(value: Any) -> str:
    if isinstance(value, ChainableUndefined) or value is None:
        return ""
    return str(value).lower()


_JINJA_ENV.filters["float"] = _safe_float
_JINJA_ENV.filters["lower"] = _safe_lower
_JINJA_ENV.filters["shellquote"] = shellquote


def validate_template_syntax(template_source: str) -> None:
    """Eagerly parse a Jinja2 template so syntax errors fail at save time."""
    if not template_source.strip():
        return
    try:
        _JINJA_ENV.parse(template_source)
    except Exception as exc:
        raise ValueError(f"Invalid Jinja2 template syntax: {exc}") from exc


def validate_condition_syntax(expr: str) -> None:
    """Eagerly compile a Jinja2 route condition expression."""
    cleaned = expr.strip()
    if not cleaned or cleaned.lower() == "always":
        return
    try:
        _JINJA_ENV.compile_expression(cleaned)
    except Exception as exc:
        raise ValueError(f"Invalid Jinja2 condition {cleaned!r}: {exc}") from exc


def normalize_runner(raw: Any) -> str:
    runner = str(raw or "agent").strip().lower()
    runner = _RUNNER_ALIASES.get(runner, runner)
    if runner not in _VALID_RUNNERS:
        raise ValueError(f"Step runner must be one of {sorted(_VALID_RUNNERS)}, got {runner!r}")
    return runner


def make_step_id(raw_id: Any, name: str, index: int, used: set[str]) -> str:
    """Return a stable, unique step ID for routing and `step.<id>` template lookups."""
    candidate = str(raw_id or "").strip()
    if candidate and _STEP_ID_RE.fullmatch(candidate) and candidate not in used:
        used.add(candidate)
        return candidate
    base = _SLUG_STRIP_RE.sub("_", name.strip().lower()).strip("_-")
    if not base or not base[0].isalnum():
        base = f"step_{index + 1}"
    base = base[:48]
    chosen = base
    suffix = 2
    while chosen in used:
        chosen = f"{base}_{suffix}"
        suffix += 1
    used.add(chosen)
    return chosen


def normalize_outputs(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize step `outputs` schema from dict or list format."""
    if not raw:
        return {}
    entries: list[tuple[str, Any]]
    if isinstance(raw, dict):
        entries = [(str(k), v) for k, v in raw.items()]
    elif isinstance(raw, list):
        entries = []
        for idx, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ValueError(f"outputs[{idx}] must be an object")
            entries.append((str(item.get("name") or ""), item))
    else:
        raise ValueError("outputs must be a table or list of variable definitions")

    normalized: dict[str, dict[str, Any]] = {}
    for raw_name, spec in entries:
        name = raw_name.strip()
        if not _VAR_NAME_RE.fullmatch(name):
            raise ValueError(
                f"Invalid output variable name {name!r} (expected identifier like 'verdict')"
            )
        if name in normalized:
            raise ValueError(f"Duplicate output {name!r}")
        if not isinstance(spec, dict):
            raise ValueError(f"outputs.{name} must be an object")
        raw_values = spec.get("values") or []
        inferred_type = "enum" if raw_values else "text"
        var_type = str(spec.get("type") or inferred_type).strip().lower()
        if var_type not in _VALID_VAR_TYPES:
            raise ValueError(f"outputs.{name}.type must be 'enum' or 'text', got {var_type!r}")
        values: list[str] = []
        if var_type == "enum":
            if not isinstance(raw_values, list | tuple) or not raw_values:
                raise ValueError(f"outputs.{name} (type='enum') requires non-empty 'values'")
            seen: set[str] = set()
            for v in raw_values:
                s = str(v).strip()
                if s and s not in seen:
                    values.append(s)
                    seen.add(s)
            if not values:
                raise ValueError(f"outputs.{name}.values cannot contain only empty values")
        default_val = "" if spec.get("default") is None else str(spec.get("default"))
        if var_type == "enum" and default_val and default_val not in values:
            raise ValueError(f"outputs.{name}.default {default_val!r} must be one of {values}")
        normalized[name] = {
            "name": name,
            "type": var_type,
            "values": values,
            "description": str(spec.get("description") or "").strip(),
            "required": bool(spec.get("required", True)),
            "default": default_val,
        }
    return normalized


def normalize_routes(raw: Any) -> list[dict[str, Any]]:
    """Normalize ordered conditional step routes (`next`, `pause`, `goto`, `workflow`, `exit`)."""
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError("routes must be a list of route rules")

    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"routes[{idx}] must be an object")
        action = str(item.get("action") or "next").strip().lower()
        action = _ACTION_ALIASES.get(action, action)
        if action not in _VALID_ACTIONS:
            raise ValueError(f"routes[{idx}].action must be one of {sorted(_VALID_ACTIONS)}")

        when = str(item.get("when") or "").strip()
        if not when and item.get("var"):
            var_name = str(item["var"]).strip()
            op = str(item.get("op") or "==").strip()
            val = item.get("value", "")
            if op in ("in", "not in"):
                vals = val if isinstance(val, list) else [x.strip() for x in str(val).split(",")]
                quoted = ", ".join(json.dumps(str(v)) for v in vals if str(v).strip())
                when = f"{var_name} {op} [{quoted}]"
            elif op in ("==", "!="):
                when = f"{var_name} {op} {json.dumps(str(val))}"
            else:
                raise ValueError(f"Unsupported route operator {op!r}")

        validate_condition_syntax(when)

        target = str(item.get("target") or "").strip()
        if action in ("goto", "workflow") and not target:
            raise ValueError(f"routes[{idx}] with action={action!r} requires 'target'")

        feedback_tpl = str(item.get("feedback") or "")
        validate_template_syntax(feedback_tpl)
        output_tpl = str(item.get("output") or "")
        validate_template_syntax(output_tpl)

        ev_status_raw = item.get("event_status")
        ev_status = str(ev_status_raw).strip() if ev_status_raw else None
        if ev_status == "promoted":
            ev_status = "pending"
        if ev_status is not None and ev_status not in _VALID_EXIT_STATUSES:
            raise ValueError(
                f"routes[{idx}].event_status must be one of {sorted(_VALID_EXIT_STATUSES)}"
            )

        normalized.append(
            {
                "when": when,
                "action": action,
                "target": target,
                "resume_session": bool(item.get("resume_session", True)),
                "feedback": feedback_tpl,
                "keep_output": bool(item.get("keep_output", True)),
                "output": output_tpl,
                "event_status": ev_status,
            }
        )
    return normalized


def normalize_settings(runner: str, raw: Any) -> dict[str, Any]:
    """Validate runner-specific settings."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("Step settings must be an object")
    for key in ("background", "allow_failure"):
        if key in raw and not isinstance(raw[key], bool):
            raise ValueError(f"{key} must be true or false")
    if runner == "shell":
        shell = str(raw.get("shell", "sh")).strip()
        if shell not in SHELLS:
            raise ValueError("Choose a supported shell")
        timeout = int(raw.get("timeout_seconds", 60))
        if not 1 <= timeout <= 86400:
            raise ValueError("Shell timeout must be between 1 and 86400 seconds")
        stdin = str(raw.get("stdin") or "")
        validate_template_syntax(stdin)
        return {
            "shell": shell,
            "stdin": stdin,
            "timeout_seconds": timeout,
            "allow_failure": bool(raw.get("allow_failure", False)),
        }
    if runner == "send":
        host = str(raw.get("host") or "").strip()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if len(host) > 253 or not all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in host.split(".")
            ):
                raise ValueError("Enter the receiving Vigil’s IP or hostname") from None
        port = int(raw.get("port", VigilConfig().port))
        if not 1 <= port <= 65535:
            raise ValueError("Message port must be between 1 and 65535")
        token_name = str(raw.get("token_name") or "").strip()
        if token_name:
            validate_secret_name(token_name)
        sender = str(raw.get("sender") or "").strip()
        if len(sender) > 100 or any(c in sender for c in "\n\r\0"):
            raise ValueError("Use a single-line sender name up to 100 characters")
        thread = str(raw.get("thread") or "")
        validate_template_syntax(thread)
        return {
            "host": host,
            "port": port,
            "token_name": token_name,
            "sender": sender,
            "thread": thread,
        }
    if runner == "condition":
        fields = raw.get("fields", {})
        if not isinstance(fields, dict):
            raise ValueError("Mappings must be named templates")
        cleaned_fields: dict[str, Any] = {}
        for key, mapping in fields.items():
            if not _VAR_NAME_RE.fullmatch(str(key)):
                raise ValueError(f"Invalid mapping {key!r}")
            templates = mapping.values() if isinstance(mapping, dict) else [mapping]
            for template in templates:
                if not isinstance(template, str):
                    raise ValueError(f"Invalid template for {key!r}")
                validate_template_syntax(template)
            cleaned_fields[str(key)] = (
                {str(k): str(v) for k, v in mapping.items()}
                if isinstance(mapping, dict)
                else str(mapping)
            )
        return {"fields": cleaned_fields}
    if runner == "wait":
        join = raw.get("join")
        if join is not None:
            if (
                not isinstance(join, list)
                or not join
                or not all(isinstance(t, str) and t for t in join)
                or ("*" in join and join != ["*"])
            ):
                raise ValueError("Choose background steps to wait for")
            if raw.get("seconds") or raw.get("refresh_context"):
                raise ValueError("Choose either background steps or a timer for this Wait")
            return {
                "join": list(dict.fromkeys(join)),
                "allow_failure": bool(raw.get("allow_failure")),
            }
        seconds = int(raw.get("seconds", 0))
        if not 0 <= seconds <= 86400:
            raise ValueError("Wait time must be between 0 and 86400 seconds")
        return {
            "seconds": seconds,
            "refresh_context": bool(raw.get("refresh_context", False)),
        }
    if runner == "decision":
        return {"profile": str(raw.get("profile") or "").strip()}
    return {}


def map_fields(settings: dict[str, Any], ctx: dict[str, Any]) -> dict[str, str]:
    """Evaluate per-source or shared Jinja templates in a Condition step."""
    source = ctx["event"]["source"]
    values: dict[str, str] = {}
    for key, mapping in settings.get("fields", {}).items():
        if isinstance(mapping, dict):
            template = mapping.get(source) or mapping.get("*", "")
        else:
            template = mapping
        values[key] = render_jinja_template(template, ctx)
    return values


def normalize_decisions(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize Decision step questions (`noul`, `choice`, `score`)."""
    if not raw:
        return {}
    entries: list[tuple[str, Any]]
    if isinstance(raw, dict):
        entries = [(str(k), v) for k, v in raw.items()]
    elif isinstance(raw, list):
        entries = [(str(item.get("name") or ""), item) for item in raw if isinstance(item, dict)]
    else:
        raise ValueError("decisions must be a table or list of question definitions")

    normalized: dict[str, dict[str, Any]] = {}
    for raw_name, q in entries:
        name = raw_name.strip()
        if not _VAR_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid decision question name {name!r}")
        if name in normalized:
            raise ValueError(f"Duplicate decision {name!r}")
        if not isinstance(q, dict):
            raise ValueError(f"decisions.{name} must be an object")
        qtype = str(q.get("type") or "noul").strip().lower()
        if qtype not in _VALID_DECISION_TYPES:
            raise ValueError(
                f"decisions.{name}.type must be one of {sorted(_VALID_DECISION_TYPES)}"
            )
        instructions = str(q.get("instructions") or "").strip()
        if not instructions:
            raise ValueError(f"decisions.{name}.instructions cannot be empty")

        if qtype == "noul":
            raw_crit = q.get("criteria")
            crit_map: dict[str, Any] = raw_crit if isinstance(raw_crit, dict) else {}
            true_desc = str(
                q.get("true_description") or crit_map.get("true_description") or ""
            ).strip()
            false_desc = str(
                q.get("false_description") or crit_map.get("false_description") or ""
            ).strip()
            threshold = float(q.get("threshold", 0.5))
            if not 0 <= threshold <= 1:
                raise ValueError(f"Threshold for {name} must be between 0 and 1")
            normalized[name] = {
                "name": name,
                "type": "noul",
                "instructions": instructions,
                "true_description": true_desc or "The answer is yes / true.",
                "false_description": false_desc or "The answer is no / false.",
                "threshold": threshold,
            }
        elif qtype == "choice":
            raw_crit = q.get("criteria")
            choices: dict[str, str] = {}
            if isinstance(raw_crit, dict):
                choices = {
                    str(k).strip(): str(v).strip() for k, v in raw_crit.items() if str(k).strip()
                }
            elif isinstance(raw_crit, list):
                for item in raw_crit:
                    s = str(item).strip()
                    if s:
                        choices[s] = s
            if not choices:
                raise ValueError(f"decisions.{name} (choice) requires non-empty criteria map")
            normalized[name] = {
                "name": name,
                "type": "choice",
                "instructions": instructions,
                "criteria": choices,
            }
        else:
            raw_levels = q.get("criteria")
            if not isinstance(raw_levels, list) or len(raw_levels) < 2:
                raise ValueError(f"decisions.{name} (score) requires at least 2 criteria levels")
            levels = [str(lv).strip() for lv in raw_levels if str(lv).strip()]
            if len(levels) < 2:
                raise ValueError(f"decisions.{name} (score) criteria levels cannot be empty")
            normalized[name] = {
                "name": name,
                "type": "score",
                "instructions": instructions,
                "criteria": levels,
            }
    return normalized


def normalize_steps(raw_steps: Any, *, check_links: bool = True) -> list[dict[str, Any]]:
    """Validate and canonicalize a list of workflow step definitions."""
    from conclave import HARNESSES

    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("Workflow must contain at least one step")
    normalized: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            raise ValueError(f"Step {idx + 1} must be an object")
        runner = normalize_runner(item.get("runner"))
        name = str(item.get("name") or f"Step {idx + 1}").strip() or f"Step {idx + 1}"
        step_id = make_step_id(item.get("id") or item.get("step_id"), name, idx, used_ids)

        harness = str(item.get("harness") or "").strip()
        if runner == "agent":
            if not harness:
                raise ValueError(f"{name}: choose an agent harness")
            if harness not in HARNESSES:
                known = ", ".join(sorted(HARNESSES))
                raise ValueError(f"{name}: unknown harness {harness!r} (expected: {known})")
        else:
            harness = harness or "claude"

        extra_raw = item.get("extra")
        if extra_raw is None:
            extra_list: list[str] = []
        elif isinstance(extra_raw, list):
            extra_list = [str(x) for x in extra_raw if str(x).strip()]
        else:
            raise ValueError(f"{name}: extra must be a list of strings")

        model = str(item.get("model") or "").strip() or None
        effort = str(item.get("effort") or "").strip() or None
        cwd = str(item.get("cwd") or "").strip() or None
        prompt_val = str(item.get("prompt") or item.get("prompt_template") or "")
        if runner == "shell" and not prompt_val.strip():
            raise ValueError(f"{name}: enter a shell command")
        if runner == "send" and not prompt_val.strip():
            has_previous = any(not s["settings"].get("background") for s in normalized)
            prompt_val = "{{ prev_output }}" if has_previous else "{{ event_message }}"
        validate_template_syntax(prompt_val)
        outputs = normalize_outputs(item.get("outputs"))
        decisions = normalize_decisions(item.get("decisions"))
        if runner == "decision" and not decisions:
            raise ValueError(f"{name}: add at least one decision question")

        raw_settings = item.get("settings")
        settings = normalize_settings(runner, raw_settings)
        if raw_settings and raw_settings.get("background"):
            if runner in {"wait", "condition"} or item.get("routes") or item.get("pause_after"):
                raise ValueError(f"{name}: route or pause at a Wait step after background work")
            settings["background"] = True
        if check_links and settings.get("join"):
            prior = {s["id"] for s in normalized if s["settings"].get("background")}
            if not prior or set(settings["join"]) - prior - {"*"}:
                raise ValueError(f"{name}: choose earlier background steps to wait for")

        normalized.append(
            {
                "id": step_id,
                "name": name,
                "runner": runner,
                "settings": settings,
                "harness": harness,
                "model": model,
                "effort": effort,
                "cwd": cwd,
                "instructions": str(item.get("instructions") or ""),
                "prompt": prompt_val,
                "pause_after": bool(item.get("pause_after", False)),
                "extra": extra_list,
                "outputs": outputs,
                "decisions": decisions,
                "routes": normalize_routes(item.get("routes")),
                "max_repair_turns": max(0, int(item.get("max_repair_turns", 3))),
            }
        )
    return normalized


def build_decision_questions_payload(decisions_spec: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Convert normalized `decisions_spec` into decision API `questions` payload."""
    questions: dict[str, Any] = {}
    for name, q in decisions_spec.items():
        qtype = q["type"]
        if qtype == "noul":
            questions[name] = {
                "type": "noul",
                "instructions": q["instructions"],
                "criteria": {
                    "true_description": q["true_description"],
                    "false_description": q["false_description"],
                },
            }
        elif qtype == "choice":
            questions[name] = {
                "type": "choice",
                "instructions": q["instructions"],
                "criteria": dict(q["criteria"]),
            }
        else:
            questions[name] = {
                "type": "score",
                "instructions": q["instructions"],
                "criteria": list(q["criteria"]),
            }
    return questions


def extract_decision_vars(
    decisions_spec: dict[str, dict[str, Any]],
    answers: dict[str, Any],
) -> tuple[dict[str, str], str]:
    """Flatten decision `answers` into workflow string `vars` and a concise prose summary."""
    vars_out: dict[str, str] = {}
    parts: list[str] = []
    for name, q in decisions_spec.items():
        ans = answers.get(name) or {}
        qtype = q["type"]
        if qtype == "noul":
            prob = max(0.0, min(1.0, float(ans.get("noul", 0.0))))
            threshold = float(q.get("threshold", 0.5))
            bool_str = "true" if prob >= threshold else "false"
            vars_out[name] = bool_str
            vars_out[f"{name}_prob"] = f"{prob:.4f}"
            parts.append(f"{name}={bool_str} (p={prob:.2f})")
        elif qtype == "choice":
            choice = str(ans.get("choice") or "")
            conf = max(0.0, min(1.0, float(ans.get("confidence", 0.0))))
            vars_out[name] = choice
            vars_out[f"{name}_conf"] = f"{conf:.4f}"
            parts.append(f"{name}={choice} ({conf:.2f})")
        else:
            raw_score = float(ans.get("score", 0.0))
            max_level = max(1, len(q.get("criteria") or []) - 1)
            norm = max(0.0, min(1.0, raw_score / max_level))
            vars_out[name] = f"{raw_score:.4f}"
            vars_out[f"{name}_norm"] = f"{norm:.4f}"
            parts.append(f"{name}={raw_score:.2f}/{max_level}")
    summary = "; ".join(parts)
    vars_out.setdefault("decision_summary", summary)
    return vars_out, summary


def build_template_context(
    *,
    event_data: dict[str, Any],
    event_context: str,
    prev_output: str,
    step_outputs: str,
    steps_data: Sequence[dict[str, Any]],
    run_vars: dict[str, str],
    steering: str = "",
    result_file: str = "",
    total_turns: int = 0,
    max_turns: int = 12,
    conversation_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an untrusted-safe Jinja2 context across event, steps, history, and accumulated vars."""
    steps_list = [dict(s) for s in steps_data]
    step_map: dict[Any, dict[str, Any]] = {}
    for idx, entry in enumerate(steps_list, start=1):
        step_map[idx] = entry
        step_map[str(idx)] = entry
        sid = str(entry.get("id") or "").strip()
        if sid:
            step_map[sid] = entry

    payload = event_data.get("payload") or {}
    raw_messages = event_data.get("messages")
    if not isinstance(raw_messages, list):
        raw_messages = payload.get("messages") if isinstance(payload, dict) else []
    messages = (
        [m for m in raw_messages if isinstance(m, dict)] if isinstance(raw_messages, list) else []
    )

    raw_history = event_data.get("history")
    if not isinstance(raw_history, list):
        raw_history = payload.get("history") if isinstance(payload, dict) else []
    history = (
        [h for h in raw_history if isinstance(h, dict)] if isinstance(raw_history, list) else []
    )

    conv_key = str(event_data.get("conversation_key") or "")
    conv_obj = (
        dict(conversation_data)
        if isinstance(conversation_data, dict)
        else {"key": conv_key, "prior_events": [], "prior_runs": []}
    )
    conv_obj.setdefault("key", conv_key)
    conv_obj.setdefault("prior_events", [])
    conv_obj.setdefault("prior_runs", [])

    ctx: dict[str, Any] = {
        "event": {
            "id": event_data.get("id"),
            "external_id": str(event_data.get("external_id") or ""),
            "conversation_key": conv_key,
            "title": str(event_data.get("title") or ""),
            "url": str(event_data.get("url") or ""),
            "source": str(event_data.get("source") or ""),
            "author": str(event_data.get("author") or ""),
            "type": str(event_data.get("event_type") or ""),
            "occurred_at": str(event_data.get("occurred_at") or ""),
            "payload": payload,
            "messages": messages,
            "history": history,
            "context": event_context,
        },
        "event_context": event_context,
        "previous_messages": history,
        "conversation": conv_obj,
        "prev_output": prev_output,
        "step_outputs": step_outputs,
        "steps": steps_list,
        "step": step_map,
        "vars": dict(run_vars),
        "steering": steering,
        "result_file": result_file,
        "total_turns": total_turns,
        "max_turns": max_turns,
        "title": str(event_data.get("title") or ""),
        "url": str(event_data.get("url") or ""),
        "source": str(event_data.get("source") or ""),
        "author": str(event_data.get("author") or ""),
    }
    for k, v in run_vars.items():
        if k not in _RESERVED_CTX_KEYS and k not in ctx:
            ctx[k] = v
    return ctx


def template_undeclared_vars(template_source: str) -> set[str]:
    """Return top-level variable names referenced by `template_source`."""
    if not template_source.strip():
        return set()
    ast = _JINJA_ENV.parse(template_source)
    return set(meta.find_undeclared_variables(ast))


def render_jinja_template(template_source: str, context: dict[str, Any]) -> str:
    """Render `template_source` with Jinja2 `SandboxedEnvironment`. Untrusted text is data only."""
    if not template_source.strip():
        return ""
    compiled = _JINJA_ENV.from_string(template_source)
    return str(compiled.render(**context))


def evaluate_route_condition(expr: str, context: dict[str, Any]) -> bool:
    """Evaluate a Jinja2 condition expression against `context` inside `SandboxedEnvironment`."""
    cleaned = expr.strip()
    if not cleaned or cleaned.lower() == "always":
        return True
    compiled = _JINJA_ENV.compile_expression(cleaned)
    return bool(compiled(**context))


def match_route(
    routes: list[dict[str, Any]],
    context: dict[str, Any],
) -> dict[str, Any] | None:
    """Return the first route rule whose Jinja2 `when` expression matches `context`."""
    for rule in routes:
        when = str(rule.get("when") or "").strip()
        if not when or when.lower() == "always":
            return rule
        if evaluate_route_condition(when, context):
            return rule
    return None


def resolve_route_target(target: str | int, steps: Sequence[Any]) -> int:
    """Resolve a step ID, 1-based step number, or step name into a 0-based `step_index`."""
    raw = str(target).strip()
    lowered = raw.lower()

    # 1. Exact stable step ID match
    for idx, step in enumerate(steps):
        sid = (
            step.get("id") or step.get("step_id")
            if isinstance(step, dict)
            else getattr(step, "step_id", "")
        )
        if sid and str(sid).strip().lower() == lowered:
            return idx

    # 2. 1-based step number
    if raw.isdigit():
        idx = int(raw) - 1
        if 0 <= idx < len(steps):
            return idx
        raise ValueError(f"Step number {raw} out of range (1..{len(steps)})")

    # 3. Step name match
    for idx, step in enumerate(steps):
        name = step["name"] if isinstance(step, dict) else getattr(step, "name", "")
        if str(name).strip().lower() == lowered:
            return idx

    raise ValueError(f"Unknown target step {target!r}")


def render_handoff_contract(
    result_file: Path,
    outputs_spec: dict[str, dict[str, Any]],
) -> str:
    """Build the `<handoff_contract>` prompt instructions for expected step variables."""
    if not outputs_spec:
        return ""
    lines: list[str] = [
        "<handoff_contract>",
        "Before finishing this turn, you MUST write a single valid JSON object to:",
        str(result_file),
        "",
        "Expected JSON keys:",
    ]
    for name, spec in outputs_spec.items():
        req = "required" if spec.get("required", True) else "optional"
        desc = f" — {spec['description']}" if spec.get("description") else ""
        if spec["type"] == "enum":
            vals = json.dumps(spec["values"])
            lines.append(f'- "{name}" ({req}): MUST be exactly one of {vals}{desc}')
        else:
            lines.append(f'- "{name}" ({req}): free text string{desc}')
    lines.append(
        "Write only valid JSON to that file (no markdown fences). "
        "Your normal prose response can summarize your work."
    )
    lines.append("</handoff_contract>")
    return "\n".join(lines)


def build_handoff_repair_prompt(
    result_file: Path,
    error: str,
    outputs_spec: dict[str, dict[str, Any]],
) -> str:
    """Build the autonomous follow-up turn prompt when `result_file` is missing or invalid."""
    contract = render_handoff_contract(result_file, outputs_spec)
    return (
        f"Your turn ended without a valid handoff JSON file at:\n{result_file}\n\n"
        f"Validation issue: {error}\n\n"
        f"Please write the valid JSON object to {result_file} now before ending this turn.\n\n"
        f"{contract}"
    )


def validate_handoff_file(
    path: Path,
    outputs_spec: dict[str, dict[str, Any]],
) -> tuple[dict[str, str] | None, str | None]:
    """Read and validate `path` against `outputs_spec`. Returns `(vars, error)`."""
    if not outputs_spec:
        return {}, None
    if not path.is_file():
        return None, f"file does not exist at {path}"
    raw_text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw_text:
        return None, f"file is empty at {path}"
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON in {path.name}: {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object in {path.name}, got {type(data).__name__}"

    return validate_output_values(data, outputs_spec)


def validate_output_values(
    data: dict[str, Any], outputs_spec: dict[str, dict[str, Any]]
) -> tuple[dict[str, str] | None, str | None]:
    """Validate structured step output values against `outputs_spec`."""
    extracted: dict[str, str] = {}
    for name, spec in outputs_spec.items():
        required = bool(spec.get("required", True))
        default_val = str(spec.get("default") or "")
        raw_val = data.get(name)

        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            if default_val:
                extracted[name] = default_val
                continue
            if not required:
                extracted[name] = ""
                continue
            return None, f"missing required variable {name!r}"

        if isinstance(raw_val, dict | list):
            return None, f"variable {name!r} must be a scalar/string, got {type(raw_val).__name__}"

        if isinstance(raw_val, bool):
            val = "true" if raw_val else "false"
        else:
            val = str(raw_val).strip()

        if spec["type"] == "enum":
            allowed = list(spec.get("values") or [])
            if val not in allowed:
                return None, (f"variable {name!r} value {val!r} is not in allowed values {allowed}")
        extracted[name] = val

    return extracted, None
