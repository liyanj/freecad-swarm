"""Dependency-free worker entry point, executed by FreeCADCmd."""

import json
import traceback
from pathlib import Path


class RecomputeError(Exception):
    def __init__(self, message, object_name):
        super().__init__(message)
        self.object_name = object_name


class InputError(Exception):
    def __init__(self, message, object_name=None):
        super().__init__(message)
        self.object_name = object_name


def feature_tree(document):
    return [
        {
            "name": obj.Name,
            "label": obj.Label,
            "type_id": obj.TypeId,
            "state": list(obj.State),
            "dependencies": [
                dep.Name if dep.Document == document else f"{dep.Document.Name}#{dep.Name}"
                for dep in obj.OutList
            ],
            "children": [child.Name for child in getattr(obj, "Group", ())],
        }
        for obj in document.Objects
    ]


def recompute(document, target):
    document.recompute()
    for obj in document.Objects:
        if {"invalid", "error"} & {state.lower() for state in obj.State}:
            raise RecomputeError(f"{obj.Name}: {obj.getStatusString()}", obj.Name)
    if target is not None:
        shape = getattr(target, "Shape", None)
        if shape is None or shape.isNull() or not shape.isValid():
            raise RecomputeError(f"{target.Name} has no valid shape", target.Name)


def execute_script(app, part, request, workspace, inputs):
    namespace = {
        "__name__": "__main__", "App": app, "FreeCAD": app, "Part": part,
        "output_dir": workspace / "work" / "script-artifacts",
        "inputs": {name: Path(path) for name, path in inputs.items()},
    }
    exec(compile(request["code"], "<freecad-swarm-script>", "exec"), namespace)  # noqa: S102 - Trusted scripts only.
    document_name = request["document_var"]
    if document_name is None:
        return None, None
    document = namespace.get(document_name)
    if document is None or document not in app.listDocuments().values():
        raise InputError(f"'{document_name}' must reference an open FreeCAD document")
    object_name = request["object_var"]
    target = namespace.get(object_name) if object_name else None
    if object_name and (target is None or target not in document.Objects):
        raise InputError(f"'{object_name}' must reference an object in '{document_name}'")
    return document, target


def validate_standalone(document):
    if any(dep.Document != document for obj in document.Objects for dep in obj.OutList):
        raise InputError(
            "Managed FCStd output must be self-contained; publish external document bundles as a script artifact"
        )


def main():
    workspace = Path.cwd()
    staged = workspace / "work" / "staged"
    report = workspace / "work" / "worker-result.json"
    document = None
    try:
        import FreeCAD as App
        import Part

        job = json.loads((workspace / "input" / "job.json").read_text(encoding="utf-8"))
        document, target = execute_script(App, Part, job["request"], workspace, job["inputs"])
        selected = [target] if target is not None else []
        if document is not None:
            recompute(document, target)
            validate_standalone(document)
            document.saveAs(str(staged / "model.FCStd"))
        if "step" in job["request"]["exports"]:
            import Import

            Import.export(selected, str(staged / "model.step"))
        if "stl" in job["request"]["exports"]:
            import Mesh

            Mesh.export(selected, str(staged / "model.stl"))
        result = {
            "status": "success", "model_object": target.Name if target is not None else None,
            "feature_tree": feature_tree(document) if document is not None else [],
        }
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - Report failures across the worker boundary.
        status = "execution_error"
        if isinstance(exc, RecomputeError):
            status = "recompute_error"
        elif isinstance(exc, InputError):
            status = "invalid_request"
        result = {
            "status": status,
            "problem": {
                "object_name": getattr(exc, "object_name", None),
                "message": str(exc) or type(exc).__name__, "traceback": traceback.format_exc(),
            },
        }
        if document is not None:
            result["feature_tree"] = feature_tree(document)
    temporary = report.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
    temporary.replace(report)


if __name__ == "__main__":
    main()
