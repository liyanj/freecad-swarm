import asyncio
import os
import shutil
import signal
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .workspace import Workspace

LOG_LIMIT = 1024 * 1024
PAYLOAD = Path(__file__).with_name("worker.py")


def find_freecad(explicit: str | None = None) -> Path:
    override = explicit or os.environ.get("FREECAD_CMD_PATH")
    if override:
        path = Path(override).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise FileNotFoundError(f"FreeCAD command is not executable: {path}")
        return path.resolve()

    candidates = [Path(found) for name in ("freecadcmd", "FreeCADCmd") if (found := shutil.which(name))]
    candidates.append(Path("/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd"))
    if os.name == "nt":
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            if base := os.environ.get(key):
                candidates.extend(sorted(Path(base).glob("FreeCAD*/bin/FreeCADCmd.exe"), reverse=True))
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    raise FileNotFoundError("FreeCADCmd not found. Install FreeCAD or set FREECAD_CMD_PATH.")


@dataclass(frozen=True)
class ProcessResult:
    exit_code: int | None
    timed_out: bool = False


class EngineRunner(Protocol):
    async def run(self, space: Workspace, timeout_s: float) -> ProcessResult: ...


async def _capture(reader: asyncio.StreamReader, path: Path) -> None:
    remaining = LOG_LIMIT
    truncated = False
    with path.open("wb", buffering=0) as output:
        while chunk := await reader.read(64 * 1024):
            if remaining:
                output.write(chunk[:remaining])
            truncated |= len(chunk) > remaining
            remaining = max(0, remaining - len(chunk))
        if truncated:
            output.write(b"\n[log truncated by freecad-swarm]\n")


def _terminate(process: asyncio.subprocess.Process, close_job: Callable[[], None] | None = None) -> None:
    if close_job is not None:
        close_job()
        return
    if os.name != "nt":
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()


async def _feed(stdin: asyncio.StreamWriter, source: bytes) -> None:
    try:
        stdin.write(source)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        stdin.close()


class FreeCADCmdRunner:
    def __init__(self, executable: Path):
        self.executable = executable

    async def run(self, space: Workspace, timeout_s: float) -> ProcessResult:
        command = [
            str(self.executable), "-c", "-u", str(space.root / "cfg" / "user.cfg"),
            "-s", str(space.root / "cfg" / "system.cfg"),
        ]
        source = f"from runpy import run_path; _ = run_path({str(PAYLOAD)!r}, run_name='__main__')\n"
        launch = asyncio.create_task(asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=space.root, env=space.environment(),
            start_new_session=os.name != "nt",
        ))
        try:
            process = await asyncio.shield(launch)
        except asyncio.CancelledError:
            process = await launch
            _terminate(process)
            await asyncio.wait_for(process.communicate(), 5)
            raise

        stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
        assert stdin is not None and stdout is not None and stderr is not None
        close_job = None
        try:
            if os.name == "nt":
                from .windows_job import attach

                # Attach the process before letting it read the worker entry point.
                close_job = attach(process.pid)
        except OSError:
            _terminate(process)
            await asyncio.wait_for(process.communicate(), 5)
            raise

        drains = asyncio.gather(
            _feed(stdin, source.encode("ascii", errors="backslashreplace")),
            _capture(stdout, space.root / "logs" / "stdout.log"),
            _capture(stderr, space.root / "logs" / "stderr.log"),
            process.wait(),
        )
        timed_out = False
        try:
            await asyncio.wait_for(asyncio.shield(drains), timeout_s)
        except TimeoutError:
            timed_out = True
        finally:
            _terminate(process, close_job)
            if not drains.done():
                try:
                    await asyncio.wait_for(asyncio.shield(drains), 5)
                except TimeoutError:
                    drains.cancel()
                    await asyncio.gather(drains, return_exceptions=True)
        return ProcessResult(process.returncode, timed_out)
