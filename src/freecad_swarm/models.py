from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

TaskID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
RunID = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
ExportFormat = Literal["step", "stl"]
Status = Literal[
    "success", "invalid_request", "busy", "queue_timeout", "recompute_error",
    "execution_error", "timeout", "crash", "cancelled", "queued", "running",
]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


ObjectName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")]
ArtifactName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]


class ScriptInput(Model):
    run_id: RunID
    artifact: ArtifactName | None = Field(default=None, description="Declared artifact filename; omit for the native model bundle.")


class ScriptRequest(Model):
    task_id: TaskID
    exports: list[ExportFormat] = Field(default_factory=list, max_length=2)
    timeout_s: float | None = Field(default=None, gt=0, le=3600)
    code: str = Field(min_length=1, max_length=131_072, description="Trusted Python running inside FreeCADCmd.")
    document_var: ObjectName | None = Field(default=None, description="Script variable holding the document to save as FCStd.")
    object_var: ObjectName | None = Field(default=None, description="Script variable holding the object to validate and optionally export.")
    artifacts: list[ArtifactName] = Field(
        default_factory=list, max_length=32, description="Files the script writes directly in the provided output_dir.",
    )
    inputs: dict[ObjectName, ScriptInput] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def validate_outputs(self):
        if not self.code.strip():
            raise ValueError("code must not be blank")
        if self.object_var and not self.document_var:
            raise ValueError("object_var requires document_var")
        if self.exports and not self.object_var:
            raise ValueError("STEP/STL exports require document_var and object_var")
        if any(name.endswith(".") for name in self.artifacts):
            raise ValueError("artifact names cannot end in a dot")
        if len(set(map(str.lower, self.artifacts))) != len(self.artifacts):
            raise ValueError("artifact names must be unique (case insensitive)")
        return self


class FeatureNode(Model):
    name: str
    label: str
    type_id: str
    state: list[str]
    dependencies: list[str]
    children: list[str]


class Problem(Model):
    message: str
    object_name: str | None = None
    traceback: str | None = None


class RunResult(Model):
    task_id: TaskID
    run_id: RunID | None = None
    status: Status
    queue_s: float = 0
    execution_s: float = 0
    exit_code: int | None = None
    fcstd_path: str | None = None
    exported_files: list[str] = Field(default_factory=list)
    artifact_files: list[str] = Field(default_factory=list)
    model_object: str | None = None
    feature_tree: list[FeatureNode] = Field(default_factory=list)
    problem: Problem | None = None
    logs: list[str] = Field(default_factory=list)


class WorkerResult(Model):
    status: Literal["success", "invalid_request", "recompute_error", "execution_error"]
    model_object: str | None = None
    feature_tree: list[FeatureNode] = Field(default_factory=list)
    problem: Problem | None = None


class LogPage(Model):
    text: str
    next_offset: int
    eof: bool
