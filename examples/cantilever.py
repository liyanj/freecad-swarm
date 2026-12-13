"""Run a headless cantilever benchmark with FreeCAD, Gmsh and CalculiX."""

import argparse
import asyncio
import json
import os
import shutil
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from freecad_swarm.engine import find_freecad

MESH = """import subprocess
assert not App.GuiUp
beam = App.openDocument(str(inputs['beam']))
beam.Body.Shape.exportBrep('beam.brep')
subprocess.run([GMSH, 'beam.brep', '-3', '-nt', '1', '-clmax', '3', '-order', '2',
                '-format', 'inp', '-o', str(output_dir / 'beam.inp')], check=True)
"""

SOLVE = """import json
import os
import subprocess
from pathlib import Path

nodes, elements = {}, []
section = ''
for line in inputs['mesh'].read_text().splitlines():
    if line.startswith('**') or not line.strip():
        continue
    if line.startswith('*'):
        keyword = line.upper().replace(' ', '')
        section = 'node' if keyword == '*NODE' else 'tet' if keyword.startswith('*ELEMENT,TYPE=C3D10,') else ''
    elif section == 'node':
        number, x, y, z = line.split(',')
        nodes[int(number)] = tuple(map(float, (x, y, z)))
    elif section == 'tet':
        assert len(line.split(',')) == 11, line
        elements.append(line)
assert elements, 'No C3D10 volume elements were found'
fixed = [number for number, point in nodes.items() if abs(point[0]) < 1e-8]
tip = [number for number, point in nodes.items() if abs(point[0] - 100) < 1e-8]
assert fixed and tip
deck = ['*NODE', *(f'{n},{x},{y},{z}' for n, (x, y, z) in nodes.items()),
        '*ELEMENT, TYPE=C3D10, ELSET=BEAM', *elements, '*NSET, NSET=TIP']
deck.extend(','.join(map(str, tip[i:i+12])) for i in range(0, len(tip), 12))
deck.extend(['*MATERIAL, NAME=STEEL', '*ELASTIC', '210000,0.3',
             '*SOLID SECTION, ELSET=BEAM, MATERIAL=STEEL', '*BOUNDARY'])
deck.extend(f'{number},1,3' for number in fixed)
deck.extend(['*STEP', '*STATIC', '*CLOAD'])
deck.extend(f'{number},3,{-LOAD / len(tip):.12g}' for number in tip)
deck.extend(['*NODE PRINT, NSET=TIP', 'U', '*END STEP'])
Path('beam.inp').write_text('\\n'.join(deck) + '\\n')
env = dict(os.environ, OMP_NUM_THREADS='1')
subprocess.run([CCX, '-i', 'beam'], env=env, check=True)
displacements = {}
for line in Path('beam.dat').read_text().splitlines():
    fields = line.split()
    if len(fields) == 4 and fields[0].isdigit() and int(fields[0]) in tip:
        displacements[int(fields[0])] = float(fields[3])
assert len(displacements) == len(tip), 'Missing tip displacement results'
measured = sum(displacements.values()) / len(tip)
expected = -LOAD * 100**3 / (3 * 210000 * (10 * 10**3 / 12))
error = abs(measured / expected - 1)
assert error < 0.05, (measured, expected, error)
summary = dict(load_n=LOAD, tip_mm=measured, analytical_mm=expected, relative_error=error,
               elements=len(elements), nodes=len(nodes))
(output_dir / 'summary.json').write_text(json.dumps(summary, indent=2))
for name in ('beam.inp', 'beam.dat'):
    (output_dir / name).write_bytes(Path(name).read_bytes())
"""


def executable(name, override):
    path = Path(override) if override else (Path(found) if (found := shutil.which(name)) else find_freecad().with_name(name))
    if not path.is_file() or not os.access(path, os.X_OK):
        raise SystemExit(f"Cannot find {name}; set --{name} to its executable path")
    return str(path.resolve())


async def run(endpoint, gmsh, ccx):
    token = os.environ["FREECAD_SWARM_TOKEN"]

    async def job(**request):
        async with (
            httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False) as client,
            streamable_http_client(endpoint, http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            submitted = await session.call_tool("submit_python", {"request": request})
            result = submitted.structuredContent
            if submitted.isError or not result or result["status"] != "queued":
                raise RuntimeError(submitted)
            run_id = result["run_id"]
            async with asyncio.timeout(90):
                while result["status"] in {"queued", "running"}:
                    await asyncio.sleep(0.1)
                    response = await session.call_tool("get_run", {"run_id": run_id})
                    if response.isError or not response.structuredContent or not response.structuredContent.get("result"):
                        raise RuntimeError(response)
                    result = response.structuredContent["result"]
            if result["status"] != "success":
                raise RuntimeError(f"{request['task_id']}: {result['problem']}; logs: {result['logs']}")
            return result

    model = await job(task_id="beam", document_var="doc", object_var="body", code="""
doc = App.newDocument('Cantilever')
body = doc.addObject('PartDesign::Body', 'Body')
beam = body.newObject('PartDesign::AdditiveBox', 'Beam')
beam.Length, beam.Width, beam.Height = 100, 10, 10
""")
    mesh = await job(task_id="beam_mesh", inputs={"beam": {"run_id": model["run_id"]}},
                     artifacts=["beam.inp"], code=f"GMSH = {gmsh!r}\n" + MESH)
    cases = await asyncio.gather(*(job(
        task_id=f"load_{load}", inputs={"mesh": {"run_id": mesh["run_id"], "artifact": "beam.inp"}},
        artifacts=["summary.json", "beam.inp", "beam.dat"], code=f"CCX = {ccx!r}\nLOAD = {load}\n" + SOLVE,
    ) for load in (100, 200)))
    summaries = [json.loads(Path(case["artifact_files"][0]).read_text()) for case in cases]
    print(json.dumps({"model": model["fcstd_path"], "mesh": mesh["artifact_files"], "cases": summaries,
                      "results": [case["artifact_files"] for case in cases]}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765/mcp")
    parser.add_argument("--gmsh")
    parser.add_argument("--ccx")
    args = parser.parse_args()
    asyncio.run(run(args.endpoint, executable("gmsh", args.gmsh), executable("ccx", args.ccx)))
