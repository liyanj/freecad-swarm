# freecad-swarm architecture

freecad-swarm gives AI agents a place to run native FreeCAD Python in parallel. The agent writes the modeling, assembly, meshing, or analysis script; Swarm handles submission, processes, logs, and published outputs. For installation, configuration, and examples, see the [README](../README.md).

## Execution flow

1. The CLI `run` command reads a Python file or standard input. An MCP server started with `--allow-execute-python` accepts `execute_python` or `submit_python` calls. Both entry points share the same execution logic; there are no modeling templates to register and no feature catalog to maintain.
2. `Swarm` caps concurrent jobs with a semaphore and caps additional waiting jobs at `--max-queue`. Clients of one HTTP server share the limits; separate stdio servers count separately. The number of connected clients is not the number of workers.
3. Every job starts a fresh `FreeCADCmd` subprocess with a per-`run_id` directory and its own FreeCAD configuration. A `task_id` is only a label; resubmitting it never overwrites an earlier result.
4. The worker runs the caller's Python. The server captures stdout/stderr, enforces queue and execution deadlines, and reclaims the process on cancellation or timeout. Long jobs can use `submit_python` to get an ID and poll `get_run`. Active runs live in memory; a server restart loses them.
5. On success, files and `output/result.json` are published together. On failure, no `output` is published; if storage is reachable, a failure manifest is written in the run directory. Background jobs cancelled or timed out while waiting can still leave a result; requests never accepted may have no `run_id` at all.

## HTTP authentication

The HTTP server listens only on loopback, exposes the single endpoint `/mcp`, and uses a single token, `FREECAD_SWARM_TOKEN`. Clients send `Authorization: Bearer <token>`; a missing or invalid token returns `401`. The server reads the token at startup and compares SHA-256 digests when authenticating. After changing the token, restart the server and update the client environment. stdio does not use this token.

| Startup mode | Tools open on `/mcp` |
| --- | --- |
| Without `--allow-execute-python` | `get_run` |
| With `--allow-execute-python` | `execute_python`, `submit_python`, `get_run`, `cancel_run`, `read_run_log` |

### Troubleshooting connections

| Symptom | What to check |
| --- | --- |
| Server asks to set `FREECAD_SWARM_TOKEN` | A valid token must be in the server environment before the HTTP server starts. Use the generation command from the README. |
| `401 Unauthorized` | The client process must hold the same token value the server was started with, and must send it as `Authorization: Bearer <token>`. |
| `404 Not Found` | The URL path must be exactly `/mcp`, with no trailing slash. If you changed `--port`, the client must use that port too. |
| Connected, but only `get_run` is available | The server is read-only. Restart it with `--allow-execute-python` and reconnect; give the token only to trusted clients. |

### Permission boundary

The single token does not separate read-only users from script users, or one agent from another. On a script-enabled server, everyone holding the token can run Python. When you only need status queries, start the server without script execution; it does not require FreeCAD. `get_run` returns artifact paths and diagnostics; it is not a public health check. The token variable is never passed to CAD workers, but scripts still run with the service account's permissions. See [SECURITY.md](../SECURITY.md).

## Code layout

| File | Responsibility |
| --- | --- |
| `cli.py`, `server.py`, `http.py` | CLI, MCP tool registration, loopback HTTP and authentication |
| `models.py`, `service.py` | Script requests, queueing, cancellation, log paging, input binding, and result publication |
| `workspace.py` | Run directories, configuration, and manifests |
| `engine.py`, `windows_job.py` | Locating FreeCAD, launching subprocesses, capturing logs, and process cleanup |
| `worker.py` | Running the script inside FreeCAD's bundled Python; recompute, save, and export on request |

## Outputs and job chaining

When a script sets `document_var`, Swarm recomputes and publishes a self-contained `model.FCStd`. Setting `object_var` validates the target geometry and enables optional STEP/STL export. The editable feature tree comes from the script using FreeCAD's native features; no file extension guarantees it.

Meshes, solver files, and analysis reports are written by the script into `output_dir` and declared in `artifacts`. Later jobs fetch private copies of upstream files through `inputs` by `run_id`; editing a copy never touches the original. Assemblies that need external document links should be packaged by the script into a single artifact; a self-contained assembly example is `examples/parallel_assembly.py`.

### Delivering files to the agent's project

MCP instructions state the default delivery rule at connection time. `execute_python` and `get_run` also append a plain-text reminder on successful runs that produced files; the structured result and output fields are unchanged. The agent copies only the final deliverables the user asked for — the editable `.FCStd`, requested exports, or declared artifacts — into `cad/` under the current project directory by default. The user can pick another directory or opt out. The agent skips intermediate files and logs, never overwrites existing files, and reports the copied project paths; Swarm's originals stay addressable by `run_id`.

The copy is performed by the agent, not by Swarm; the server never guesses or writes into the agent's directories. Local stdio and HTTP both work; an HTTP client on another machine needs a known shared filesystem. If the client has no file tools, cannot read the source paths, or cannot write the target directory, it should report generated but not delivered. Direct CLI runs are unchanged.

## Capability and security boundary

- Which APIs you can call depends on the installed FreeCAD version, the available workbenches, and external tools. Anything requiring a desktop, a window, or GUI interaction is out of scope for headless execution.
- Process and directory separation keeps jobs from sharing FreeCAD documents and scratch state; it is not an OS permission sandbox. Scripts run with the service account's permissions. See [SECURITY.md](../SECURITY.md).
- The macOS Apple Silicon integration regression covers native features, parallel assembly, meshing, and the linear static example. Linux and Windows FreeCAD integration is not yet verified end to end.
