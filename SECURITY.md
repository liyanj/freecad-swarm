# Security

freecad-swarm is a local automation tool, not a CAD sandbox or a multi-tenant service. The CLI `run` command executes trusted Python as the current user. Do not expose Streamable HTTP beyond loopback or share workspaces with untrusted users. Worker limits and execution deadlines do not cap memory usage.

HTTP binds to loopback and accepts one Bearer token on `/mcp`. Without `serve --allow-execute-python`, the server exposes only run status. With the flag, every authenticated client can run arbitrary Python as the service user. Generate a fresh token when migrating from the older two-token setup; do not reuse a former status-only token when enabling scripts. Keep the token out of command lines, logs, and version control. Clients share one workspace; do not treat run IDs as access controls.

The verifier holds a SHA-256 digest of the configured token and compares digests in constant time. The token is read from the server environment at startup and its variable is not passed directly to CAD workers. Scripts can still read other inherited variables, access files and the network, and start processes with the service user's permissions. Per-job directories and subprocesses separate workflow state, not security privileges. Only enable execution for trusted code and clients.

Report vulnerabilities privately via GitHub's private vulnerability reporting feature if it is enabled for this repository. Avoid posting exploit details or sensitive project data in a public issue.
