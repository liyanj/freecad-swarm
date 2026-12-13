"""Build four parts on independent MCP sessions, then assemble their outputs."""

import argparse
import asyncio
import json
import os

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def execute(endpoint, request):
    async with (
        httpx.AsyncClient(
            headers={"Authorization": f"Bearer {os.environ['FREECAD_SWARM_TOKEN']}"}, trust_env=False,
        ) as client,
        streamable_http_client(endpoint, http_client=client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        response = await session.call_tool("execute_python", {"request": request})
    data = response.structuredContent
    if response.isError or data is None or data.get("status") != "success":
        detail = data if data is not None else response.content
        raise RuntimeError(f"{request['task_id']} failed: {detail}")
    return data


async def main(endpoint):
    parts = {
        "plate": ((60, 40, 5), (0, 0, 0)),
        "left": ((8, 8, 6), (8, 8, 5)),
        "right": ((8, 8, 8), (44, 24, 5)),
        "cap": ((10, 10, 3), (7, 7, 11)),
    }
    runs = await asyncio.gather(*(execute(endpoint, {
        "task_id": name, "document_var": "doc", "object_var": "body", "code": f"""
doc = App.newDocument({name!r})
body = doc.addObject('PartDesign::Body', 'Body')
box = body.newObject('PartDesign::AdditiveBox', 'Box')
box.Length, box.Width, box.Height = {dimensions!r}
""",
    }) for name, (dimensions, _) in parts.items()))
    positions = {name: position for name, (_, position) in parts.items()}
    result = await execute(endpoint, {
        "task_id": "demo_assembly", "exports": ["step", "stl"],
        "document_var": "doc", "object_var": "assembly", "artifacts": ["checks.json"],
        "inputs": {run["task_id"]: {"run_id": run["run_id"]} for run in runs}, "code": f"""
import json
import math
from itertools import combinations

doc = App.newDocument('DemoAssembly')
assembly = doc.addObject('App::Part', 'Assembly')
components = []
for name, position in {positions!r}.items():
    source = App.openDocument(str(inputs[name]))
    component = doc.copyObject(source.Body, True)
    App.closeDocument(source.Name)
    component.Label = name
    assembly.addObject(component)
    component.Placement.Base = App.Vector(*position)
    components.append(component)
doc.recompute()
shapes = [component.Shape for component in components]
assert all(shape.isValid() for shape in shapes)
bounds = Part.makeCompound(shapes).BoundBox
size = (bounds.XLength, bounds.YLength, bounds.ZLength)
assert all(math.isclose(actual, expected, abs_tol=1e-6)
           for actual, expected in zip(size, (60, 40, 14))), size
overlaps = [first.common(second).Volume for first, second in combinations(shapes, 2)]
assert max(overlaps) <= 1e-6, overlaps
(output_dir / 'checks.json').write_text(json.dumps({{'size_mm': size, 'overlaps_mm3': overlaps}}), encoding='utf-8')
""",
    })
    print(json.dumps({"builds": [
        {key: run[key] for key in ("task_id", "run_id", "queue_s", "execution_s")}
        for run in runs
    ], "assembly": {key: result[key] for key in ("fcstd_path", "exported_files", "artifact_files")}}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765/mcp")
    asyncio.run(main(parser.parse_args().endpoint))
