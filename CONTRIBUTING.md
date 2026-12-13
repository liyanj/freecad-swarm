# Contributing

Install Python 3.11+, uv, and a FreeCAD distribution with a command-line executable. Run `uv sync --locked` and `uv run --locked freecad-swarm doctor`. Code comments and docstrings are in English.

The control plane is in `src/freecad_swarm/`. `worker.py` runs in FreeCAD's Python interpreter and must not import the host project's dependencies. Keep CAD workflows in submitted Python, not in server-side modeling tools.

When changing CLI flags, MCP endpoints, authentication, or tool availability, update the README examples, [architecture and HTTP auth](doc/freecad_swarm.md), and relevant security notes in the same change.

```sh
uv run --locked python tests/check_run_storage.py
uv run --locked python tests/check_script_execution.py
uv run --locked python tests/check_shared_http.py --with-assembly
uv build
```

The storage test uses a stub worker. The integration checks use the actual FreeCAD process for native features, recompute, timeout and cancellation, input bindings, and parallel assembly. Add `--with-fem` to the HTTP check when Gmsh and CalculiX are available.

For a desktop spot check, open the quick-start `.FCStd`, change `Pad.Length` from `6 mm` to `8 mm`, and recompute. In bug reports, include the OS, FreeCAD version, a minimal script, and the run status; redact private paths, logs, and geometry.
