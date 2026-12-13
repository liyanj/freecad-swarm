# freecad-swarm

Run native FreeCAD Python from AI agents, the CLI, or your own orchestrator. Each job gets a fresh headless FreeCAD process, a separate workspace, a deadline, and a result manifest.

**The agent writes the CAD code. Swarm schedules it, runs it, and publishes the results.** There is no recipe catalog or list of supported modeling features to keep in sync with FreeCAD.

## Quick start

Install Python 3.11+, uv, and a FreeCAD distribution with `FreeCADCmd` or `freecadcmd`. Apple Silicon with FreeCAD 1.1.4 is the integration reference. Linux and Windows package checks run in CI, but their FreeCAD integration is not yet verified end to end.

```sh
uv sync --locked
uv run --locked freecad-swarm doctor
uv run --locked freecad-swarm run examples/native_part.py --document-var doc --object-var body
```

Open the returned `fcstd_path` in desktop FreeCAD to edit the sketch and pad. Use `run -` to read Python from stdin, `--export step` or `--export stl` for optional exports, and `--artifact NAME` for files written to `output_dir`. Set `FREECAD_CMD_PATH` or use `--freecad` if detection fails. To install without uv, run `python -m pip install .` from the checkout.

## Connect an AI client

Choose one of the following configurations for `[mcp_servers.freecad-swarm]` in `~/.codex/config.toml`. **When switching transports, replace the entire section.** Do not mix stdio's `command` and `args` with HTTP's `url` and `bearer_token_env_var`.

### Option 1: stdio (local, started by Codex)

```toml
[mcp_servers.freecad-swarm]
command = "uv"
args = ["--directory", "/absolute/path/to/freecad-swarm", "run", "--locked", "freecad-swarm", "serve", "--allow-execute-python"]
```

Replace `/absolute/path/to/freecad-swarm` with the path to your checkout. If Codex cannot find `uv` on `PATH`, use the absolute path to the `uv` executable as `command`. Codex starts its own Swarm process; no separate server or token is needed. For another MCP client, use the same command and argument list in its stdio configuration.

### Option 2: Streamable HTTP (shared worker pool)

From the Swarm checkout, start one local HTTP server with a single Bearer token:

```sh
export FREECAD_SWARM_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
cd /path/to/freecad-swarm
uv run --locked freecad-swarm --workers 2 serve --transport streamable-http --allow-execute-python
```

Trusted clients connect to `http://127.0.0.1:8765/mcp` using `Authorization: Bearer <FREECAD_SWARM_TOKEN>`. For Codex, use this configuration:

```toml
[mcp_servers.freecad-swarm]
url = "http://127.0.0.1:8765/mcp"
bearer_token_env_var = "FREECAD_SWARM_TOKEN"
```

A second terminal does not inherit the export from the server terminal; supply the existing token there instead of generating another one. Keep the value out of `config.toml` and version control.

### Option 3: Persistent token (HTTP, recommended for regular use)

Generate a token once and store it in `~/.zshrc` so every terminal has it automatically:

```sh
# Generate once and copy the output
python3 -c 'import secrets; print(secrets.token_hex(32))'

# Add to ~/.zshrc (replace <value> with the output above)
echo 'export FREECAD_SWARM_TOKEN="<value>"' >> ~/.zshrc
source ~/.zshrc
```

Use the same Codex configuration as Option 2:

```toml
[mcp_servers.freecad-swarm]
url = "http://127.0.0.1:8765/mcp"
bearer_token_env_var = "FREECAD_SWARM_TOKEN"
```

Start the server from the Swarm checkout — no extra export needed:

```sh
cd /path/to/freecad-swarm
uv run --locked freecad-swarm --workers 2 serve --transport streamable-http --allow-execute-python
```

Codex and any other terminal pick up the token from the environment automatically. Keep the value out of `config.toml` and version control.

With `--allow-execute-python`, every authenticated client can execute scripts. Without the flag, the server exposes only `get_run` and does not require FreeCAD. All script clients on one server share the worker and queue limits; separate stdio processes do not. The worker count limits running jobs, not connected clients. See [HTTP troubleshooting](doc/freecad_swarm.md#troubleshooting-connections) for `401`, `404`, or missing script tools.

With the same `FREECAD_SWARM_TOKEN` in the demo terminal's environment:

```sh
uv run --locked python examples/parallel_assembly.py
uv run --locked python examples/cantilever.py
```

The first demo submits four independent part scripts, then builds a self-contained assembly and checks its size and interference in a fifth script. The second uses FreeCAD, Gmsh, and CalculiX to run a two-load-case cantilever benchmark; use `--gmsh` and `--ccx` to supply the solver paths if needed. These examples are client scripts, not registered server recipes.

### Deliver files to your project

Restart the client after changing its configuration or upgrading Swarm. Ask for a model normally, for example: “Use freecad-swarm to make a 50 × 30 × 6 mm bracket with a through hole and return the editable FreeCAD file.” The agent should write native FreeCAD Python and call `execute_python` or `submit_python`.

No extra prompt is needed to request delivery. Both MCP transports tell the agent at connection time and on successful runs with files to copy final deliverables (the editable `.FCStd` and any requested exports or artifacts) into `cad/` under the agent's current project directory. You can pick another directory or opt out. The agent should skip intermediate outputs, leave Swarm's originals in place for `run_id` references, and report the copied paths without overwriting existing files.

This is guidance for the agent, not a server-side copy. The client needs filesystem tools and permission to read the Swarm paths and write to your project. A remote HTTP path is not a local file; delivery requires a known shared filesystem. If the agent cannot copy, it should report that the files were generated but not delivered. Direct CLI runs are unchanged.

## Script contract

- Provide `task_id` and Python `code`. Use `execute_python` to wait for a result, or `submit_python` and `get_run` to monitor background work. Use `read_run_log` for paginated stdout/stderr and `cancel_run` to cancel background jobs.
- `App`, `FreeCAD`, `Part`, `output_dir`, and `inputs` are available in the script. Import other installed, headless-compatible modules as needed. GUI-only features still require a different workflow.
- Set `document_var` to a variable holding the open document to recompute and publish as `model.FCStd`. Set `object_var` to validate its shape or enable automatic STEP/STL export. Native feature history comes from the script; the runner does not turn static shapes into editable sketches or features.
- Bind upstream outputs with `inputs: {"source": {"run_id": "…", "artifact": "mesh.inp"}}`. The script gets a private copy at `inputs["source"]`. Omit `artifact` to bind an upstream native model.
- Write custom outputs directly in `output_dir` and list their filenames in `artifacts`. The managed `model.FCStd` must be self-contained. For assemblies with external document links, have the script package the linked documents together, for example as a ZIP, and publish that as an artifact.
- Check returned artifact paths before reporting delivery. A script can succeed without producing a model or file. Background jobs survive client disconnects, not a server restart.

## Workspace

The default workspace is `.freecad-swarm/runs`, relative to the server or CLI process's working directory, not the MCP client's. Set `--workspace` or `FREECAD_SWARM_WORKSPACE` to use a different directory. Jobs are not automatically deleted. A failed job does not publish a result bundle.

**Trust boundary:** Python runs with the executing account's permissions. Per-job directories and process cleanup are not an OS security sandbox. Only enable script execution for trusted agents and code. See [security](SECURITY.md), [architecture](doc/freecad_swarm.md), and [contributing](CONTRIBUTING.md).

Released under the [MIT license](LICENSE).
