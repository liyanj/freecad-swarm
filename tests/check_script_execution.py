"""Exercise opt-in script execution through MCP and a real FreeCADCmd."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from freecad_swarm.engine import find_freecad
from freecad_swarm.workspace import Workspace

REVOLUTION = """assert not App.GuiUp
doc = App.newDocument('Bushing')
body = doc.addObject('PartDesign::Body', 'Body')
sketch = body.newObject('Sketcher::SketchObject', 'Profile')
points = [App.Vector(x, y, 0) for x, y in [(2, 0), (5, 0), (5, 12), (2, 12)]]
for first, second in zip(points, points[1:] + points[:1]):
    sketch.addGeometry(Part.LineSegment(first, second), False)
revolution = body.newObject('PartDesign::Revolution', 'Revolution')
revolution.Profile = sketch
revolution.ReferenceAxis = (sketch, ['V_Axis'])
revolution.Angle = 360
sketch.Visibility = False
print('REVOLUTION_CREATED', flush=True)
"""


def command(root, executable):
    return ["-m", "freecad_swarm", "--workspace", str(root / "runs"), "--freecad", str(executable), "serve"]


@asynccontextmanager
async def connect(root, executable, *options):
    params = StdioServerParameters(command=sys.executable, args=command(root, executable) + list(options))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        initialized = await session.initialize()
        assert initialized.instructions and "cad/" in initialized.instructions, initialized
        yield session


async def call(session, tool, *, expect_delivery=False, **request):
    response = await session.call_tool(tool, {"request": request})
    assert not response.isError and response.structuredContent is not None, response
    assert len(response.content) == (2 if expect_delivery else 1), response
    assert json.loads(response.content[0].text) == response.structuredContent, response
    if expect_delivery:
        reminder = response.content[1].text
        assert "cad/" in reminder and "overwrite" in reminder and "not delivered" in reminder, response
    return response.structuredContent


async def check_execution(root, executable):
    async with connect(root, root / "missing-freecad") as session:
        assert {tool.name for tool in (await session.list_tools()).tools} == {"get_run"}
        unknown = await session.call_tool("get_run", {"run_id": "0" * 32})
        assert not unknown.isError and unknown.structuredContent == {"result": None}, unknown
        assert not unknown.content, unknown
    async with connect(root, executable, "--allow-execute-python") as session:
        assert {tool.name for tool in (await session.list_tools()).tools} == {
            "execute_python", "submit_python", "get_run", "cancel_run", "read_run_log",
        }
        marker = root / "started"
        acknowledgement = root / "overlap"
        hang = f"""from pathlib import Path
from time import sleep
Path({str(marker)!r}).touch()
while not Path({str(acknowledgement)!r}).exists():
    sleep(0.02)
print('PARALLEL_WORKER_CONFIRMED', flush=True)
while True:
    sleep(0.1)
"""
        async with asyncio.TaskGroup() as group:
            hanging = group.create_task(call(session, "execute_python", task_id="hang", code=hang, timeout_s=5))
            async with asyncio.timeout(3):
                while not marker.exists():
                    await asyncio.sleep(0.02)
            model = await call(
                session, "execute_python", task_id="revolution", expect_delivery=True,
                code=REVOLUTION + f"\nfrom pathlib import Path\nPath({str(acknowledgement)!r}).touch()\n",
                document_var="doc", object_var="body",
            )
        timed_out = hanging.result()
        assert timed_out["status"] == "timeout" and not timed_out["fcstd_path"], timed_out
        assert any("PARALLEL_WORKER_CONFIRMED" in Path(log).read_text() for log in timed_out["logs"]), timed_out
        assert model["status"] == "success" and model["model_object"] == "Body", model
        assert any(node["type_id"] == "PartDesign::Revolution" for node in model["feature_tree"]), model
        assert not model["exported_files"] and Path(model["fcstd_path"]).is_file(), model

        assembly = await call(session, "execute_python", task_id="assembly", document_var="doc", expect_delivery=True,
                              inputs={"part": {"run_id": model["run_id"]}}, code="""
source = App.openDocument(str(inputs['part']))
doc = App.newDocument('Assembly')
group = doc.addObject('App::Part', 'Assembly')
for offset in (0, 20):
    instance = doc.copyObject(source.Body, True)
    group.addObject(instance)
    instance.Placement.Base = App.Vector(offset, 0, 0)
App.closeDocument(source.Name)
doc.recompute()
first, second = (member.Shape for member in group.Group)
assert abs(Part.makeCompound([first, second]).BoundBox.XLength - 30) < 1e-6
assert first.common(second).Volume <= 1e-6
""")
        assert assembly["status"] == "success" and Path(assembly["fcstd_path"]).is_file(), assembly
        reopened = await call(session, "execute_python", task_id="inspect_assembly",
                              inputs={"assembly": {"run_id": assembly["run_id"]}}, code="""
doc = App.openDocument(str(inputs['assembly']))
doc.recompute()
assert len(doc.Assembly.Group) == 2
assert all(body.Shape.isValid() for body in doc.Assembly.Group)
""")
        assert reopened["status"] == "success", reopened

        mesh = await call(session, "execute_python", task_id="mesh", artifacts=["box.stl"], expect_delivery=True, code="""
import MeshPart
mesh = MeshPart.meshFromShape(Shape=Part.makeBox(5, 4, 3), LinearDeflection=0.1)
assert mesh.CountFacets > 0
mesh.write(str(output_dir / 'box.stl'))
""")
        assert mesh["status"] == "success" and mesh["fcstd_path"] is None, mesh
        artifact, = map(Path, mesh["artifact_files"])
        assert artifact.name == "box.stl" and artifact.stat().st_size > 0, mesh

        for code, files, expected in (
            ("raise RuntimeError('script failed')", [], "script failed"),
            ("pass", ["missing.dat"], "missing.dat"),
        ):
            failed = await call(session, "execute_python", task_id="failure", code=code, artifacts=files)
            assert failed["status"] == "execution_error" and expected in failed["problem"]["message"], failed
            assert not (root / "runs" / failed["run_id"] / "output").exists(), failed

        result = await session.call_tool("get_run", {"run_id": model["run_id"]})
        assert not result.isError and result.structuredContent == {"result": model}, result
        assert len(result.content) == 2 and json.loads(result.content[0].text) == model, result
        assert "cad/" in result.content[1].text, result
        return model["fcstd_path"]


def check_recompute(root, executable, model):
    probe = Workspace.create(root / "probe")
    script = f"""import math
import FreeCAD as App
document = App.openDocument({model!r})
revolution = document.Revolution
shape = document.Body.Shape
assert shape.isValid() and math.isclose(shape.Volume, math.pi * 252, rel_tol=1e-7)
revolution.Angle = 180
document.recompute()
shape = document.Body.Shape
assert shape.isValid() and math.isclose(shape.Volume, math.pi * 126, rel_tol=1e-7)
print('REVOLUTION_EDIT_OK')
"""
    result = subprocess.run(
        [str(executable), "-c", "-u", str(probe.root / "cfg/user.cfg"), "-s", str(probe.root / "cfg/system.cfg")],
        input=f"exec({script!r})\n", cwd=probe.root, env=probe.environment(),
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert "REVOLUTION_EDIT_OK" in result.stdout.splitlines(), result.stdout + result.stderr


if __name__ == "__main__":
    with TemporaryDirectory(prefix="freecad-swarm-script-test-") as temp:
        root = Path(temp)
        freecad = find_freecad()
        rejected = subprocess.run(
            [sys.executable, *command(root, freecad), "--transport", "streamable-http", "--allow-execute-python"],
            env={key: value for key, value in os.environ.items() if key != "FREECAD_SWARM_TOKEN"},
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert rejected.returncode == 2 and "FREECAD_SWARM_TOKEN" in rejected.stderr, rejected
        model_path = asyncio.run(asyncio.wait_for(check_execution(root, freecad), 30))
        check_recompute(root, freecad, model_path)
    print("Script execution, parallel timeout isolation, artifact delivery, and recompute checks passed")
