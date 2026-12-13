import argparse
import asyncio
import json
import logging
import os
import re
import signal
import subprocess
import sys
from collections.abc import Coroutine
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import current_thread, main_thread
from typing import Any

from .engine import FreeCADCmdRunner, find_freecad
from .models import RunResult, ScriptRequest
from .service import Swarm
from .workspace import Workspace


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freecad-swarm", description="Run native Python scripts in isolated FreeCAD processes.",
    )
    parser.add_argument("--version", action="version", version=version("freecad-swarm"))
    parser.add_argument("--freecad", help="Path to FreeCADCmd (overrides FREECAD_CMD_PATH)")
    parser.add_argument("--workspace", type=Path, default=os.environ.get("FREECAD_SWARM_WORKSPACE", ".freecad-swarm/runs"))
    parser.add_argument("--workers", type=int, default=2, help="Maximum concurrent FreeCAD workers")
    parser.add_argument("--max-queue", type=int, default=16, help="Maximum number of waiting jobs")
    parser.add_argument("--timeout", type=float, default=60, help="Maximum per-job FreeCAD runtime in seconds")
    parser.add_argument("--queue-timeout", type=float, default=60, help="Maximum job queue wait in seconds")
    parser.add_argument("--verbose", action="store_true", help="Log job summaries to stderr")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="Locate and probe the configured FreeCAD command")
    run = commands.add_parser("run", help="Execute a trusted FreeCAD Python script")
    run.add_argument("script", help="Python file, or - for stdin")
    run.add_argument("--task-id", default="script", help="Label for this job")
    run.add_argument("--document-var", help="Script variable holding the document to save as FCStd")
    run.add_argument("--object-var", help="Script variable holding the object to validate or export")
    run.add_argument("--export", choices=["step", "stl"], action="append", default=[], dest="exports")
    run.add_argument("--artifact", action="append", default=[], dest="artifacts", help="Publish a file written in output_dir")
    result = commands.add_parser("result", help="Print a saved run manifest")
    result.add_argument("run_id")
    serve = commands.add_parser("serve", help="Start a local MCP server")
    serve.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    serve.add_argument("--port", type=int, default=8765, help="Loopback HTTP port")
    serve.add_argument(
        "--allow-execute-python", action="store_true",
        help="Enable trusted Python execution for connected MCP clients",
    )
    return parser


def _doctor(executable: Path) -> int:
    with TemporaryDirectory(prefix="freecad-swarm-doctor-") as temp:
        space = Workspace.create(Path(temp))
        probe = subprocess.run(
            [str(executable), "--version"], cwd=space.root, env=space.environment(),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, check=True,
        )
    output = (probe.stdout + probe.stderr).strip()
    if not re.search(r"\bFreeCAD\s+\d+\.\d+", output, re.IGNORECASE):
        raise ValueError(f"The executable did not report a FreeCAD version: {output}")
    print(json.dumps({"executable": str(executable), "version": output}, indent=2))
    return 0


class Terminated(Exception):
    pass


async def _run_until_terminated(job: Coroutine[Any, Any, RunResult]) -> RunResult:
    if current_thread() is not main_thread():
        return await job
    loop = asyncio.get_running_loop()
    task = loop.create_task(job)
    terminated = False

    def terminate(_signum, _frame):
        nonlocal terminated
        if not terminated:
            terminated = True
            loop.call_soon_threadsafe(task.cancel)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        return await task
    except asyncio.CancelledError:
        if terminated:
            raise Terminated from None
        raise
    finally:
        signal.signal(signal.SIGTERM, previous)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    try:
        needs_freecad = args.command in {"doctor", "run"} or (
            args.command == "serve" and args.allow_execute_python
        )
        executable = find_freecad(args.freecad) if needs_freecad else None
        if args.command == "doctor" and executable is not None:
            return _doctor(executable)
        swarm = Swarm(
            FreeCADCmdRunner(executable) if executable is not None else None,
            args.workspace.expanduser(), workers=args.workers, max_queue=args.max_queue,
            timeout_s=args.timeout, queue_timeout_s=args.queue_timeout,
        )
        if args.command == "serve":
            from .server import create_server

            if not 1 <= args.port <= 65535:
                raise ValueError("Port must be between 1 and 65535")
            if args.transport == "stdio":
                async def serve_stdio():
                    try:
                        await create_server(swarm, args.port, allow_execute_python=args.allow_execute_python).run_stdio_async()
                    finally:
                        await swarm.shutdown()

                asyncio.run(serve_stdio())
            else:
                import uvicorn

                from .http import create_http_app, load_token_digest

                app = create_http_app(
                    swarm, args.port, load_token_digest(), allow_execute_python=args.allow_execute_python,
                )
                server = uvicorn.Server(uvicorn.Config(
                    app, host="127.0.0.1", port=args.port, access_log=False,
                    log_level="info" if args.verbose else "warning",
                ))
                server.run()
                if not server.started:
                    return 2
            return 0
        if args.command == "result":
            result = swarm.get_run(args.run_id)
            if result is None:
                raise ValueError(f"Run not found: {args.run_id}")
        else:
            code = sys.stdin.read() if args.script == "-" else Path(args.script).read_text(encoding="utf-8-sig")
            request = ScriptRequest(
                task_id=args.task_id, code=code, document_var=args.document_var, object_var=args.object_var,
                exports=args.exports, artifacts=args.artifacts,
            )
            result = asyncio.run(_run_until_terminated(swarm.execute_script(request)))
        print(result.model_dump_json(indent=2))
        return 0 if result.status == "success" else 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"freecad-swarm: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Terminated:
        return 128 + signal.SIGTERM
