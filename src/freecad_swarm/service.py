import asyncio
import json
import logging
import math
import shutil
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from pydantic import TypeAdapter

from .engine import EngineRunner
from .models import LogPage, Problem, RunID, RunResult, ScriptRequest, WorkerResult
from .workspace import Workspace, write_json

logger = logging.getLogger(__name__)
RUN_ID = TypeAdapter(RunID)


class RequestError(Exception):
    pass


@dataclass
class BackgroundRun:
    result: RunResult
    queued_at: float
    task: asyncio.Task | None = None
    started: bool = False
    cancel_requested: bool = False
    publishing: bool = False


async def _file_step(function, *args):
    """Finish a filesystem step before cancellation can clean up its workspace."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(task)
        if not task.cancelled():
            task.exception()
        raise


class Swarm:
    def __init__(
        self, runner: EngineRunner | None, workspace: Path, *, workers: int = 2, max_queue: int = 16,
        timeout_s: float = 60, queue_timeout_s: float = 60,
    ):
        if workers < 1 or max_queue < 0:
            raise ValueError("workers must be positive and max_queue must be nonnegative")
        if any(not math.isfinite(limit) or limit <= 0 for limit in (timeout_s, queue_timeout_s)):
            raise ValueError("Timeout limits must be finite and positive")
        self.runner = runner
        self.workspace = workspace.resolve()
        self.timeout_s = timeout_s
        self.queue_timeout_s = queue_timeout_s
        self.slots = asyncio.Semaphore(workers)
        self.capacity = workers + max_queue
        self.in_flight = 0
        self.background: dict[str, BackgroundRun] = {}

    def _read_run(self, run_id: RunID) -> RunResult | None:
        root = self.workspace / RUN_ID.validate_python(run_id)
        for manifest in (root / "output" / "result.json", root / "result.json"):
            try:
                data = json.loads(manifest.read_bytes())
            except FileNotFoundError:
                continue
            if isinstance(data, dict):
                data.pop("operation", None)
                data.pop("checks", None)
                data.pop("linked_files", None)
            return RunResult.model_validate(data)
        return None

    def get_run(self, run_id: RunID) -> RunResult | None:
        return self._read_run(run_id)

    async def run_status(self, run_id: RunID) -> RunResult | None:
        active = self.background.get(run_id)
        if active:
            status = "running" if active.result.status not in {"queued", "running"} else active.result.status
            return active.result.model_copy(update={"status": status, "problem": None})
        return await asyncio.to_thread(self.get_run, run_id)

    def submit_script(self, request: ScriptRequest) -> RunResult:
        result = RunResult(task_id=request.task_id, status="queued")
        if self.runner is None or self.in_flight >= self.capacity:
            result.status = "busy" if self.runner else "execution_error"
            result.problem = Problem(message="Job queue is full; retry later" if self.runner else "No FreeCAD execution engine is configured")
            return result
        run_id = uuid4().hex
        result.run_id = run_id
        record = BackgroundRun(result, monotonic())
        self.background[run_id] = record
        self.in_flight += 1

        async def run():
            record.started = True
            try:
                await self._run(request, background=record)
            except asyncio.CancelledError:
                pass
            finally:
                self.background.pop(run_id, None)

        record.task = asyncio.create_task(run())
        return result.model_copy()

    def cancel_run(self, run_id: RunID) -> bool:
        record = self.background.get(run_id)
        if record is None or record.task is None or record.cancel_requested or record.publishing:
            return False
        record.cancel_requested = True
        if record.started:
            record.task.cancel()
        return True

    async def shutdown(self) -> None:
        pending = []
        for run_id, record in list(self.background.items()):
            self.cancel_run(run_id)
            if record.task is not None:
                pending.append(record.task)
        await asyncio.gather(*pending)

    def read_log(self, run_id: RunID, stream: Literal["stdout", "stderr"], offset: int, limit: int) -> LogPage:
        root = self.workspace / RUN_ID.validate_python(run_id)
        path = root / "logs" / f"{stream}.log"
        if path.is_symlink() or not path.is_file():
            return LogPage(text="", next_offset=offset, eof=True)
        with path.open("rb") as log:
            log.seek(offset)
            chunk = log.read(limit + 4)
        end = min(limit, len(chunk))
        while end < len(chunk) and chunk[end] & 0xC0 == 0x80:
            end += 1
        return LogPage(text=chunk[:end].decode("utf-8", errors="replace"), next_offset=offset + end, eof=end == len(chunk))

    async def execute_script(self, request: ScriptRequest) -> RunResult:
        return await self._run(request)

    def _prepare(self, request: ScriptRequest, space: Workspace) -> None:
        (space.root / "work" / "script-artifacts").mkdir()
        write_json(space.root / "input" / "job.json", {
            "request": request.model_dump(mode="json"),
            "inputs": self._bind_inputs(request, space),
        })

    def _bind_inputs(self, request: ScriptRequest, space: Workspace) -> dict[str, str]:
        resolved = {}
        for alias, binding in request.inputs.items():
            run = self._read_run(binding.run_id)
            source = self.workspace / binding.run_id / "output"
            destination = space.root / "input" / "bindings" / alias
            if not run or run.status != "success":
                raise RequestError(f"Input {alias}: no successful run {binding.run_id}")
            if binding.artifact is not None:
                primary = Path("artifacts") / binding.artifact
                if str(source / primary) not in run.artifact_files:
                    raise RequestError(f"Input {alias}: artifact {binding.artifact} was not published")
                copies = {primary: Path(binding.artifact)}
            else:
                if not run.fcstd_path:
                    raise RequestError(f"Input {alias}: run has no native model")
                primary = Path("model.FCStd")
                copies = {primary: primary}
            for original, staged in copies.items():
                self._require_output_file(source / original)
                target = destination / staged
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / original, target)
            resolved[alias] = str(destination / copies[primary])
        return resolved

    @staticmethod
    def _stage_success(space: Workspace, request: ScriptRequest, result: RunResult) -> None:
        model = space.staged / "model.FCStd"
        has_model = request.document_var is not None
        if has_model:
            if model.is_symlink() or not model.is_file():
                raise OSError("FreeCAD did not create a regular model.FCStd file")
            with ZipFile(model) as archive:
                if "Document.xml" not in archive.namelist():
                    raise BadZipFile("FCStd has no Document.xml")
        exports = [f"model.{fmt}" for fmt in sorted(set(request.exports))]
        for name in exports:
            Swarm._require_output_file(space.staged / name)
        allowed = set(exports)
        if has_model:
            allowed.add(model.name)
        for entry in space.staged.iterdir():
            if entry.name not in allowed:
                if not entry.is_symlink() and entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
        if request.artifacts:
            source = space.root / "work" / "script-artifacts"
            if source.is_symlink() or not source.is_dir():
                raise OSError("Script output_dir must be a regular directory")
            destination = space.staged / "artifacts"
            destination.mkdir()
            for name in request.artifacts:
                Swarm._require_output_file(source / name)
                (source / name).rename(destination / name)
            result.artifact_files = [str(space.output / "artifacts" / name) for name in request.artifacts]
        result.fcstd_path = str(space.output / model.name) if has_model else None
        result.exported_files = [str(space.output / name) for name in exports]
        space.save_result(result)

    @staticmethod
    def _require_output_file(path: Path) -> None:
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise OSError(f"Missing, empty, or non-regular output file: {path.name}")

    @staticmethod
    def _read_worker(space: Workspace) -> WorkerResult:
        try:
            return WorkerResult.model_validate_json((space.root / "work" / "worker-result.json").read_bytes())
        except FileNotFoundError as exc:
            raise OSError("FreeCAD exited without a worker result; inspect the logs") from exc

    @staticmethod
    def _save_failure(space: Workspace, result: RunResult) -> None:
        shutil.rmtree(space.staged, ignore_errors=True)
        space.save_result(result)

    async def _run(
        self, request: ScriptRequest,
        *, background: BackgroundRun | None = None,
    ) -> RunResult:
        result = background.result if background else RunResult(task_id=request.task_id, status="execution_error")
        if self.runner is None:
            result.problem = Problem(message="No FreeCAD execution engine is configured")
            return result
        queued_at = background.queued_at if background else monotonic()
        if background is None and self.in_flight >= self.capacity:
            result.status = "busy"
            result.problem = Problem(message="Job queue is full; retry later")
            return result
        if background is None:
            self.in_flight += 1
        acquired = False
        space = None
        started = queued_at
        try:
            if background:
                space = Workspace.create(self.workspace, result.run_id)
                if background.cancel_requested:
                    raise asyncio.CancelledError
            async with asyncio.timeout(self.queue_timeout_s):
                await self.slots.acquire()
            acquired = True
            started = monotonic()
            result.queue_s = started - queued_at
            if background:
                result.status = "running"
            space = space or Workspace.create(self.workspace)
            result.run_id = space.root.name
            result.logs = [str(space.root / "logs" / name) for name in ("stdout.log", "stderr.log")]
            await _file_step(self._prepare, request, space)
            budget = min(request.timeout_s or self.timeout_s, self.timeout_s)
            process = await self.runner.run(space, budget)
            result.exit_code = process.exit_code
            if process.timed_out:
                result.status = "timeout"
                result.problem = Problem(message=f"FreeCAD exceeded {budget:g} seconds")
            elif process.exit_code != 0:
                result.status = "crash"
                result.problem = Problem(message=f"FreeCAD exited with code {process.exit_code}")
            else:
                worker = await _file_step(self._read_worker, space)
                result.problem = worker.problem
                result.feature_tree = worker.feature_tree
                if worker.status == "success":
                    if request.object_var is not None and not worker.model_object:
                        raise OSError("Worker result has no model object")
                    success = result.model_copy(update={
                        "status": "success", "model_object": worker.model_object,
                        "execution_s": monotonic() - started,
                    })
                    success.logs = [path for path in result.logs if Path(path).is_file()]
                    if background:
                        background.publishing = True
                    await _file_step(self._stage_success, space, request, success)
                    space.staged.rename(space.output)
                    result = success
                else:
                    result.status = worker.status
        except TimeoutError:
            result.status = "queue_timeout" if not acquired else "execution_error"
            result.queue_s = monotonic() - queued_at if not acquired else result.queue_s
            result.problem = Problem(message="Job exceeded the queue deadline" if not acquired else "Worker cleanup timed out")
        except RequestError as exc:
            result.status = "invalid_request"
            result.problem = Problem(message=str(exc))
        except (BadZipFile, OSError, ValueError) as exc:
            result.status = "execution_error"
            result.problem = Problem(message=str(exc))
        except asyncio.CancelledError:
            result.status = "cancelled"
            result.problem = Problem(message="Job was cancelled")
            raise
        finally:
            if background:
                background.publishing = True
            try:
                if space:
                    if result.status != "success":
                        result.execution_s = monotonic() - started
                        result.logs = [path for path in result.logs if Path(path).is_file()]
                        try:
                            await _file_step(self._save_failure, space, result)
                        except OSError as exc:
                            detail = f"Could not save run manifest: {exc}"
                            logger.warning("run=%s %s", result.run_id, detail)
                            if result.problem:
                                result.problem.message += f"; {detail}"
                            else:
                                result.problem = Problem(message=detail)
                    logger.info(
                        "task=%s run=%s status=%s queue_s=%.3f execution_s=%.3f exit_code=%s",
                        result.task_id, result.run_id, result.status, result.queue_s, result.execution_s,
                        result.exit_code,
                    )
            finally:
                if acquired:
                    self.slots.release()
                self.in_flight -= 1
        return result
