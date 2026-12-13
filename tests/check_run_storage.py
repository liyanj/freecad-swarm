"""Verify script manifests, atomic publication, and nonblocking input staging."""

import asyncio
import errno
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from zipfile import ZipFile

from freecad_swarm.engine import ProcessResult
from freecad_swarm.models import RunResult, ScriptInput, ScriptRequest
from freecad_swarm.service import Swarm
from freecad_swarm.workspace import Workspace, write_json


class StubRunner:
    async def run(self, space, timeout_s):
        with ZipFile(space.staged / "model.FCStd", "w") as archive:
            archive.writestr("Document.xml", "<Document/>")
        (space.root / "work" / "worker-result.json").write_text(
            '{"status":"success","model_object":"Body"}', encoding="utf-8",
        )
        return ProcessResult(0)


async def verify(root):
    swarm = Swarm(StubRunner(), root, workers=1)
    request = ScriptRequest(task_id="model", code="pass", document_var="doc", object_var="body")
    with patch.object(Workspace, "save_result", side_effect=OSError(errno.ENOSPC, "injected")):
        failed = await swarm.execute_script(request)
    assert failed.status == "execution_error", failed
    assert not (swarm.workspace / failed.run_id / "output").exists()

    success = await swarm.execute_script(request)
    assert success.status == "success" and swarm.get_run(success.run_id) == success, success
    assert Path(success.fcstd_path).with_name("result.json").is_file()
    assert {"operation", "checks", "linked_files"}.isdisjoint(RunResult.model_json_schema()["properties"])
    downstream = ScriptRequest(
        task_id="downstream", code="pass", document_var="doc", inputs={"part": ScriptInput(run_id=success.run_id)},
    )
    copying = Event()
    release = Event()

    def slow_copy(source, destination):
        copying.set()
        assert release.wait(3), "Input staging blocked the event loop"
        destination.write_bytes(source.read_bytes())

    with patch("freecad_swarm.service.shutil.copyfile", side_effect=slow_copy):
        job = asyncio.create_task(swarm.execute_script(downstream))
        try:
            async with asyncio.timeout(5):
                while not copying.is_set():
                    await asyncio.sleep(0.01)
            assert not job.done()
        finally:
            release.set()
        result = await job
    assert result.status == "success", result
    assert (root / result.run_id / "input" / "bindings" / "part" / "model.FCStd").is_file()

    manifest = Path(success.fcstd_path).parent / "result.json"
    write_json(manifest, {**success.model_dump(mode="json"), "operation": "assemble", "checks": {}, "linked_files": []})
    stored = manifest.read_bytes()
    assert swarm.get_run(success.run_id) == success
    assert manifest.read_bytes() == stored


if __name__ == "__main__":
    with TemporaryDirectory(prefix="freecad-swarm-storage-test-") as temp:
        asyncio.run(verify(Path(temp)))
    print("Script run storage, rollback, and nonblocking input checks passed")
