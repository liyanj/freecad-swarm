import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from .models import RunResult

EMPTY_CONFIG = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<FCParameters><FCParamGroup Name="Root"/></FCParameters>\n'
)


def write_json(path: Path, data: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


@dataclass(frozen=True)
class Workspace:
    root: Path

    @classmethod
    def create(cls, parent: Path, run_id: str | None = None) -> "Workspace":
        parent.mkdir(parents=True, exist_ok=True)
        root = parent / (run_id or uuid.uuid4().hex)
        root.mkdir(mode=0o700)
        for folder in ("input", "work/staged", "logs", "cfg/home", "cfg/data", "cfg/temp"):
            (root / folder).mkdir(parents=True)
        for name in ("user.cfg", "system.cfg"):
            (root / "cfg" / name).write_text(EMPTY_CONFIG, encoding="utf-8")
        return cls(root)

    @property
    def staged(self) -> Path:
        return self.root / "work" / "staged"

    @property
    def output(self) -> Path:
        return self.root / "output"

    def environment(self) -> dict[str, str]:
        env = {
            key: value for key, value in os.environ.items()
            if key.upper() not in {
                "PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "QT_PLUGIN_PATH",
                "FREECAD_SWARM_TOKEN",
            }
        }
        scratch = str(self.root / "cfg" / "temp")
        env.update(
            FREECAD_USER_HOME=str(self.root / "cfg" / "home"),
            FREECAD_USER_DATA=str(self.root / "cfg" / "data"),
            FREECAD_USER_TEMP=scratch,
            TMPDIR=scratch,
            TMP=scratch,
            TEMP=scratch,
            PYTHONNOUSERSITE="1",
        )
        return env

    def save_result(self, result: RunResult) -> None:
        destination = self.staged if result.status == "success" else self.root
        write_json(destination / "result.json", result.model_dump(mode="json"))
