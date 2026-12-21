from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from vigil.store import Store, WorkflowStep

StepResult = tuple[str, dict[str, str], str | None]


class StepFailure(RuntimeError):
    def __init__(self, message: str, values: dict[str, str]) -> None:
        super().__init__(message)
        self.values = values


def outstanding_steps(
    steps: list[WorkflowStep],
    before: int,
    completing: int | None = None,
) -> dict[str, WorkflowStep]:
    outstanding: dict[str, WorkflowStep] = {}
    for step in steps[:before]:
        if step.background and step.status in {"running", "done", "failed"}:
            outstanding[step.step_id] = step
        if step.join and (step.status == "done" or step.step_index == completing):
            if "*" in step.join:
                outstanding.clear()
            else:
                for target in step.join:
                    outstanding.pop(target, None)
    return outstanding


def join_targets(steps: list[WorkflowStep], gate: WorkflowStep) -> list[WorkflowStep]:
    if "*" in gate.join:
        return list(outstanding_steps(steps, gate.step_index).values())
    return [
        s
        for s in steps[: gate.step_index]
        if s.step_id in gate.join and s.status in {"running", "done", "failed"}
    ]


def join_result(steps: list[WorkflowStep]) -> StepResult:
    failed = [s.name for s in steps if s.status == "failed"]
    output = "\n\n".join(f"## {s.name}\n{s.error or s.output_text}" for s in steps)
    if len(steps) == 1:
        output = steps[0].error or steps[0].output_text
    values = {"join_status": "failed" if failed else "done", "failed_steps": ", ".join(failed)}
    return output, values, None


class BackgroundSteps:
    def __init__(
        self, db_path: Path, run_id: int, cancel: threading.Event, publish: Callable[[int], None]
    ) -> None:
        self.db_path = db_path
        self.run_id = run_id
        self.cancel = cancel
        self.publish = publish
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix=f"vigil-{run_id}")
        self.tasks: dict[str, Future[None]] = {}

    def start(self, step: WorkflowStep, execute: Callable[[], StepResult]) -> None:
        self.tasks[step.step_id] = self.pool.submit(self._run, step, execute)

    def _run(self, step: WorkflowStep, execute: Callable[[], StepResult]) -> None:
        if self.cancel.is_set():
            return
        try:
            output, values, error = execute()
        except Exception as exc:
            values = exc.values if isinstance(exc, StepFailure) else {}
            output, error = values.get("stdout", ""), str(exc) or type(exc).__name__
        if self.cancel.is_set():
            return
        with Store(self.db_path) as store:
            store.finish_background_step(self.run_id, step.step_index, output, values, error)
        self.publish(self.run_id)

    def _collect(self, selected: list[str]) -> list[WorkflowStep]:
        for key in list(self.tasks):
            if "*" in selected or key in selected:
                self.tasks.pop(key).result()
        if self.cancel.is_set():
            raise InterruptedError("Run cancelled")
        with Store(self.db_path) as store:
            run = store.get_run(self.run_id)
        assert run is not None
        return run.steps

    def wait(self, gate: WorkflowStep) -> StepResult:
        targets = join_targets(self._collect(gate.join), gate)
        output, values, _ = join_result(targets)
        if values["failed_steps"] and not gate.settings.get("allow_failure"):
            raise StepFailure(f"Background steps failed: {values['failed_steps']}", values)
        return output, values, None

    def finish(self, step: WorkflowStep) -> StepResult:
        completed = self._collect(["*"])[step.step_index]
        if completed.error:
            raise StepFailure(completed.error, completed.vars)
        return completed.output_text, completed.vars, None

    def drain(self, gate: WorkflowStep) -> str:
        steps = self._collect(["*"])
        pending = outstanding_steps(steps, gate.step_index + 1, gate.step_index)
        failed = [s.name for s in pending.values() if s.status == "failed"]
        return f"Background steps failed: {', '.join(failed)}" if failed else ""

    def close(self) -> None:
        self.pool.shutdown(wait=True, cancel_futures=True)
