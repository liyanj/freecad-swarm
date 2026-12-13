"""Verify single-token authorization and job lifecycle across MCP clients."""

import argparse
import asyncio
import os
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
from math import isclose
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


@asynccontextmanager
async def connect(url, token):
    async with (
        httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False) as client,
        streamable_http_client(url, http_client=client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        initialized = await session.initialize()
        assert initialized.instructions and "cad/" in initialized.instructions, initialized
        yield session


async def call(session, name, **arguments):
    response = await session.call_tool(name, arguments)
    assert not response.isError and response.structuredContent is not None, response
    return response.structuredContent


async def wait_for_run(session, run_id, status, *, expect_delivery=False):
    async with asyncio.timeout(10):
        while True:
            response = await session.call_tool("get_run", {"run_id": run_id})
            assert not response.isError and response.structuredContent is not None, response
            run = response.structuredContent["result"]
            if run and run["status"] == status:
                assert len(response.content) == (2 if expect_delivery else 1), response
                if expect_delivery:
                    assert "cad/" in response.content[1].text, response
                return run
            assert run and run["status"] in {"queued", "running"}, run
            assert len(response.content) == 1, response
            await asyncio.sleep(0.03)


async def check_auth(origin, token):
    async with httpx.AsyncClient(trust_env=False) as client, asyncio.timeout(10):
        while True:
            try:
                response = await client.post(f"{origin}/mcp")
            except httpx.ConnectError:
                await asyncio.sleep(0.03)
            else:
                assert response.status_code == 401 and response.headers["WWW-Authenticate"] == "Bearer"
                break
        for headers in (
            {"Authorization": f"Bearer {token_hex(32)}"},
            {"Authorization": f"Basic {token}"},
            [("Authorization", f"Bearer {token}"), ("Authorization", f"Bearer {token}")],
        ):
            response = await client.post(f"{origin}/mcp", headers=headers)
            assert response.status_code == 401 and response.headers["WWW-Authenticate"] == "Bearer", response
        response = await client.post(f"{origin}/mcp/scripts", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 404, response
        response = await client.post(f"{origin}/mcp", json={}, headers={
            "Authorization": f"Bearer {token}", "Host": "untrusted.invalid",
        })
        assert response.status_code == 421, response


async def check_read_only(origin, token):
    await check_auth(origin, token)
    async with connect(f"{origin}/mcp", token) as session:
        assert {tool.name for tool in (await session.list_tools()).tools} == {"get_run"}
        denied = await session.call_tool("execute_python", {"request": {"task_id": "denied", "code": "pass"}})
        assert denied.isError, denied


async def check(origin, token):
    await check_auth(origin, token)
    async with (
        connect(f"{origin}/mcp", token) as scripts,
        connect(f"{origin}/mcp", token) as peer,
    ):
        assert {tool.name for tool in (await scripts.list_tools()).tools} == {
            "execute_python", "submit_python", "get_run", "cancel_run", "read_run_log",
        }
        blocker = """
import os
from time import sleep
assert 'FREECAD_SWARM_TOKEN' not in os.environ
print('READY_TO_CANCEL', flush=True)
while True:
    sleep(0.1)
"""
        running = [await call(client, "submit_python", request={"task_id": f"running_{index}", "code": blocker})
                   for index, client in enumerate((scripts, peer))]
        assert all(run["status"] == "queued" for run in running), running
        active_ids = [run["run_id"] for run in running]
        async with asyncio.timeout(10):
            for run_id in active_ids:
                while True:
                    page = await call(scripts, "read_run_log", run_id=run_id, limit=4096)
                    if "READY_TO_CANCEL" in page["text"]:
                        break
                    await asyncio.sleep(0.03)
        waiting_ids = []
        for index in range(2):
            queued = await call(peer, "submit_python", request={"task_id": f"waiting_{index}", "code": "pass"})
            waiting_ids.append(queued["run_id"])
            assert (await call(scripts, "get_run", run_id=queued["run_id"]))["result"]["status"] == "queued"
        busy = await call(peer, "execute_python", request={"task_id": "busy", "code": "pass"})
        assert busy["status"] == "busy", busy
        for cancelled_id in (*waiting_ids, *active_ids):
            assert (await call(scripts, "cancel_run", run_id=cancelled_id))["result"] is True
            await wait_for_run(scripts, cancelled_id, "cancelled")

        model = await call(peer, "execute_python", request={
            "task_id": "block", "document_var": "doc", "code": """
doc = App.newDocument('Block')
body = doc.addObject('PartDesign::Body', 'Body')
box = body.newObject('PartDesign::AdditiveBox', 'Box')
box.Length, box.Width, box.Height = 10, 5, 3
""",
        })
        assert model["status"] == "success", model
        job = await call(scripts, "submit_python", request={
            "task_id": "inspect_block", "inputs": {"block": {"run_id": model["run_id"]}},
            "artifacts": ["volume.txt"],
            "code": """
doc = App.openDocument(str(inputs['block']))
assert doc.Body.Shape.isValid()
(output_dir / 'volume.txt').write_text(str(doc.Body.Shape.Volume))
""",
        })
        completed = await wait_for_run(peer, job["run_id"], "success", expect_delivery=True)
        artifact, = map(Path, completed["artifact_files"])
        assert isclose(float(artifact.read_text()), 150), completed
        first = await call(scripts, "read_run_log", run_id=active_ids[0], limit=5)
        second = await call(scripts, "read_run_log", run_id=active_ids[0], offset=first["next_offset"], limit=4096)
        assert not first["eof"] and second["eof"] and "READY_TO_CANCEL" in first["text"] + second["text"]


@asynccontextmanager
async def serve(*, allow_execute_python):
    with TemporaryDirectory(prefix="freecad-swarm-http-test-") as temp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        token = token_hex(32)
        env = dict(os.environ, FREECAD_SWARM_TOKEN=token)
        command = [sys.executable, "-m", "freecad_swarm", "--workspace", temp, "--workers", "2", "--max-queue", "2"]
        if not allow_execute_python:
            command.extend(["--freecad", str(Path(temp) / "missing-freecad")])
        command.extend(["serve", "--transport", "streamable-http", "--port", str(port)])
        if allow_execute_python:
            command.append("--allow-execute-python")
        with (Path(temp) / "server.log").open("w+") as log:
            server = await asyncio.create_subprocess_exec(*command, env=env, stdout=log, stderr=log)
            try:
                yield origin, token, env
            finally:
                if server.returncode is None:
                    server.terminate()
                    try:
                        await asyncio.wait_for(server.wait(), 10)
                    except TimeoutError:
                        server.kill()
                        await asyncio.wait_for(server.wait(), 5)


async def main(args):
    async with serve(allow_execute_python=False) as (origin, token, _):
        await check_read_only(origin, token)
    async with serve(allow_execute_python=True) as (origin, token, env):
        await asyncio.wait_for(check(origin, token), 30)
        for enabled, filename in ((args.with_assembly, "parallel_assembly.py"), (args.with_fem, "cantilever.py")):
            if enabled:
                example = Path(__file__).resolve().parents[1] / "examples" / filename
                await asyncio.to_thread(
                    subprocess.run, [sys.executable, str(example), "--endpoint", f"{origin}/mcp"],
                    env=env, timeout=120, check=True,
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-assembly", action="store_true")
    parser.add_argument("--with-fem", action="store_true")
    asyncio.run(main(parser.parse_args()))
    print("Shared HTTP authorization, job lifecycle, logs, and input binding checks passed")
