import asyncio
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from .models import (
    LogPage,
    RunID,
    RunResult,
    ScriptRequest,
)
from .service import Swarm

MCP_PATH = "/mcp"
DELIVERY_GUIDANCE = (
    "For final deliverables (not intermediate jobs or status-only requests), copy the requested files from "
    "fcstd_path, exported_files, and artifact_files using the client's filesystem tools. Default to cad/ "
    "under the agent's current project directory unless the user specifies another destination or opts out. "
    "Copy only from the same machine or a known shared filesystem. Do not move Swarm originals, "
    "copy logs, or overwrite existing files. Verify the copies and report the delivered project paths. "
    "If a requested copy cannot be made, report that the artifact was generated but not delivered."
)


def _run_reply(run: RunResult | None, *, wrap_result: bool = False) -> CallToolResult:
    data = run.model_dump(mode="json") if run is not None else None
    content = [TextContent(type="text", text=run.model_dump_json(indent=2))] if run is not None else []
    if run is not None and run.status == "success" and (run.fcstd_path or run.exported_files or run.artifact_files):
        content.append(TextContent(type="text", text=DELIVERY_GUIDANCE))
    return CallToolResult(content=content, structuredContent={"result": data} if wrap_result else data)


def create_server(
    swarm: Swarm, port: int = 8765, *, allow_execute_python: bool = False,
) -> FastMCP:
    server = FastMCP(
        "freecad-swarm",
        instructions=(
            "For FreeCAD modeling, assembly, meshing, or analysis, write native headless FreeCAD Python and "
            "send it to execute_python or submit_python. Run independent jobs in parallel and bind upstream "
            "results by run_id through inputs. For editable parts, create native features, set document_var, "
            "and use the fcstd_path from a successful job. Do not substitute an imported STEP or a static "
            "shape for an editable model."
            if allow_execute_python else
            "This server only reads run status. Start it with --allow-execute-python to enable trusted FreeCAD scripts."
        ) + " " + DELIVERY_GUIDANCE,
        host="127.0.0.1",
        port=port,
        stateless_http=True,
        json_response=True,
        streamable_http_path=MCP_PATH,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"],
            allowed_origins=[f"http://127.0.0.1:{port}", f"http://localhost:{port}"],
        ),
    )

    if allow_execute_python:
        @server.tool()
        async def execute_python(request: ScriptRequest) -> Annotated[CallToolResult, RunResult]:
            """Run trusted Python in a fresh headless FreeCAD process. App, Part and output_dir are provided.

            Set document_var to save the named document and object_var to validate a shape and optionally export it.
            Bind upstream models or artifacts by run_id; their staged paths are available in inputs.
            Declare custom output filenames in artifacts. The result includes log paths, not their contents.
            """
            return _run_reply(await swarm.execute_script(request))

        @server.tool()
        async def submit_python(request: ScriptRequest) -> RunResult:
            """Queue a long-running script and return its run ID immediately. Poll get_run for progress."""
            return swarm.submit_script(request)

        @server.tool()
        async def cancel_run(run_id: RunID) -> bool:
            """Request cancellation of a queued or running background script before publication."""
            return swarm.cancel_run(run_id)

    @server.tool()
    async def get_run(run_id: RunID) -> Annotated[CallToolResult, RunResult | None]:
        """Read a queued, running or completed run; returns null if it is not available."""
        return _run_reply(await swarm.run_status(run_id), wrap_result=True)

    if allow_execute_python:
        @server.tool()
        async def read_run_log(
            run_id: RunID, stream: Literal["stdout", "stderr"] = "stdout",
            offset: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0,
            limit: Annotated[int, Field(ge=1, le=16384)] = 4096,
        ) -> LogPage:
            """Read a bounded page of a run's logs. Continue with next_offset; eof means caught up for now."""
            return await asyncio.to_thread(swarm.read_log, run_id, stream, offset, limit)

    return server
