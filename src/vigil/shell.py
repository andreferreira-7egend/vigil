from __future__ import annotations

import os
import selectors
import shlex
import shutil
import signal
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from jinja2 import pass_context
from jinja2.runtime import Context

SHELLS = ("sh", "bash", "zsh", "fish", "dash", "ksh", "ash")
_OUTPUT_LIMIT = 65536


def installed_shells() -> dict[str, str]:
    return {name: path for name in SHELLS if (path := shutil.which(name))}


@pass_context
def shellquote(ctx: Context, value: Any) -> str:
    text = str(value)
    if ctx.get("_shell") == "fish":
        return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return shlex.quote(text)


def _capture(
    process: subprocess.Popen[bytes],
    stdin: str,
    timeout: int,
    cancel: threading.Event,
) -> dict[str, str]:
    deadline = time.monotonic() + timeout
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    pending = memoryview(stdin.encode())
    with selectors.DefaultSelector() as selector:
        assert process.stdout and process.stderr and process.stdin
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        if pending:
            selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
        else:
            process.stdin.close()
        while selector.get_map() or process.poll() is None:
            if cancel.is_set():
                raise InterruptedError("Shell command cancelled")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Shell command timed out after {timeout} seconds")
            for key, _ in selector.select(0.1):
                if key.data == "stdin":
                    try:
                        pending = pending[os.write(key.fd, pending[:4096]) :]
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        selector.unregister(key.fd)
                        process.stdin.close()
                else:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fd)
                        continue
                    buf = buffers[key.data]
                    buf.extend(chunk[: _OUTPUT_LIMIT + 1 - len(buf)])
    values = {"exit_code": str(process.returncode)}
    for stream, buf in buffers.items():
        values[stream] = buf[:_OUTPUT_LIMIT].decode(errors="replace").rstrip("\r\n")
        if len(buf) > _OUTPUT_LIMIT:
            values[stream] += "\n… [truncated]"
    return values


def run_shell(
    settings: dict[str, Any],
    command: str,
    stdin: str,
    cwd: Path,
    cancel: threading.Event,
) -> dict[str, str]:
    shell = settings["shell"]
    executable = installed_shells().get(shell)
    if not executable:
        raise ValueError(f"{shell} is not installed on the server’s PATH")
    if not cwd.is_dir():
        raise ValueError(f"Working directory not found: {cwd}")
    if not command.strip():
        raise ValueError("The rendered shell command is empty")
    if cancel.is_set():
        raise InterruptedError("Shell command cancelled")
    with subprocess.Popen(
        [executable, "-c", command],
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        try:
            return _capture(process, stdin, settings["timeout_seconds"], cancel)
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
