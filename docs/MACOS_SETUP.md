# Retain on macOS

Use two independent Redis containers and one native Python **Retain** daemon. By default the daemon
serves Retain's native HTTP/JSON API on `http://127.0.0.1:8765` for `bin/retain` (CLI) and any HTTP
client; pass `--mcp` to the autostart installer if you also want the optional MCP Streamable HTTP
endpoint at `http://127.0.0.1:8765/mcp` (for Claude Code, Codex, Copilot CLI, Antigravity). The
embedding model loads once and stays warm in that process. Agents or environments that cannot reach a
local server can also run `bin/retain --direct ...` directly against Redis. The databases and HTTP
endpoint bind only to loopback. Colima supplies Docker on Apple Silicon without a desktop UI.

Automatic startup is at **user sign-in after boot**, using LaunchAgents. It does not run before login
or while the Mac is asleep. This matches the former Windows sign-in setup. The MCP agent waits for
Docker and Redis and retries failed startup; container volumes survive service and VM restarts.

## Install and restore

```sh
brew install colima docker docker-compose python@3.14
colima start --vm-type vz --cpu 2 --memory 4 --disk 30
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
```

Homebrew's Compose plugin needs `/opt/homebrew/lib/docker/cli-plugins` in the
`cliPluginsExtraDirs` array in `~/.docker/config.json` (`/usr/local/lib/docker/cli-plugins`
on Intel). Preserve other Docker settings when adding this array.

Restore each export with the repository's restore script, giving it a distinct container name:

```sh
.venv/bin/python scripts/restore_curated.py --bundle /path/to/reference-export --name project-memory-reference-redis --port 6380
.venv/bin/python scripts/restore_curated.py --bundle /path/to/projects-export --name project-memory-projects-redis --port 6381
```

The restore verifies checksums and refuses existing containers or volumes. It loads the snapshot
before enabling append-only persistence, then recreates the container and verifies the data again.
Do not run the restore on every startup. Do not start either Compose stack over restored containers.

Copy `memory_routes.example.json` to `memory_routes.local.json`, then combine both targets and
set their routes to this Mac's directories. Give any fixed-project target its exported shared project ID.
For automatic directory selection, targets without a fixed project need one project ID per checkout; use each ID
from its manifest. Include this tool's checkout as a route for automatic setup-note routing. Routes may be
prepared before a checkout exists. Directory selection requires an existing absolute `workdir`;
explicit `context`/`project` selection needs no checkout or route.
Linked worktrees inherit their main checkout's route. Without explicit context selection, unmapped
directories fail without searching another project or database. Restart the MCP agent after editing routes.

Set `read_only: true` or `false` independently on each target. Names and corpus labels do not
determine permissions. Restore defaults to read-only; pass `--writable` to allow explicit MCP saves.
Keep existing container names and volumes when changing routes; no database reimport is needed.

Create the ignored `redis-containers.local.json`:

```json
["project-memory-reference-redis", "project-memory-projects-redis"]
```

Download and warm the same model used by the exports, then install automatic startup:

```sh
.venv/bin/python -c 'from memory_store import load_model, encode; encode(load_model(), ["Project memory startup"])'
colima stop
brew services start colima
.venv/bin/python scripts/install-macos-autostart.py --dry-run
.venv/bin/python scripts/install-macos-autostart.py          # native Retain HTTP API (CLI/HTTP)
# Or add --mcp to also expose the optional /mcp Streamable HTTP endpoint:
# .venv/bin/python scripts/install-macos-autostart.py --mcp
```

The installer validates routing and existing container names, creates
`~/Library/LaunchAgents/local.project-memory.mcp.plist`, and starts it immediately. It preserves the
venv interpreter path, uses an explicit Docker context (`colima` by default), and loads the cached
model offline at sign-in. Reinstall after moving the checkout or changing the interpreter/port/flags.
Pass `--mcp` if you want MCP clients to connect at `/mcp`; omit it to run the native HTTP/JSON API
only. To use the `retain` CLI from any directory, symlink it into Homebrew's `bin` directory:

```sh
ln -s "$PWD/bin/retain" /opt/homebrew/bin/retain
```
`--docker-context` can select another already-running Docker provider.
Stopping the manually started VM before registering Colima lets its foreground service own the
running VM. Wait for Docker to become ready before running the MCP installer.

## Connect clients (CLI first, optional MCP)

Every agent with shell access can use `retain` directly without MCP configuration:

```sh
retain status
retain contexts
retain search "how are builds executed?" -c work
retain --direct search "how are builds executed?" -c work   # no local server needed
```

If you enabled `--mcp` on the daemon, you can also register the optional Streamable HTTP MCP endpoint
globally in MCP-capable clients:

```sh
codex mcp add project-memory --url http://127.0.0.1:8765/mcp
claude mcp add --transport http --scope user project-memory http://127.0.0.1:8765/mcp
copilot mcp add --transport http --timeout 120000 project-memory http://127.0.0.1:8765/mcp
```

Set `startup_timeout_sec = 60` and `tool_timeout_sec = 120` in Codex's
`[mcp_servers.project-memory]` table. Existing registrations should be backed up and replaced
selectively. Restart existing client sessions after registration. These are the supported
[Codex HTTP settings](https://learn.chatgpt.com/docs/extend/mcp) and
[Claude Code user-scope settings](https://code.claude.com/docs/en/mcp).

GitHub Copilot CLI stores the registration in `~/.copilot/mcp-config.json`. It asks before running
an MCP tool unless the tool is approved for the session or the CLI starts with
`--allow-tool project-memory`. Copilot Business and Enterprise seats also apply the organization's
MCP policy. When that policy only allows servers from the organization's MCP registry, Copilot
connects, then drops the server with `1 MCP server was blocked by policy: 'project-memory'`. Only
an organization owner can allow it; a Copilot account outside that organization is not affected.

Antigravity (the `agy` CLI and the desktop app) has no registration command. Add the server to
the `mcpServers` map of its global `~/.gemini/config/mcp_config.json`, preserving other servers:

```json
{
  "mcpServers": {
    "project-memory": { "url": "http://127.0.0.1:8765/mcp" }
  }
}
```

This is the global location and Streamable HTTP `url` key documented by the MCP guide bundled with
Antigravity 2.23.1. Antigravity CLI 1.4.0 (Homebrew cask `antigravity-cli`) reads the same file:
after a new `agy` session connects, it caches the server's instructions and three tool definitions
in `~/.gemini/antigravity-cli/mcp/project-memory/`. In the desktop app, restart it and check
**Additional Options (...) > MCP Servers**.

Each client reads the memory instructions below from its own global file: `~/.claude/CLAUDE.md`,
`~/.codex/AGENTS.md`, `~/.copilot/copilot-instructions.md` (check with `copilot instruction list`)
and Antigravity's global rules in `~/.gemini/GEMINI.md`. Keep the same block in all four. Copilot
adds MCP server instructions to its prompt only for allowlisted servers, so its instructions file
must carry the guidance. Gemini CLI also reads `~/.gemini/GEMINI.md`. In repositories, Copilot
and Antigravity also read `AGENTS.md`.

Agent instructions require retrieving missing project knowledge, while reusing sufficient facts
and source references still available in the active conversation. A new prompt or longer session
alone is not a reason to repeat a search. Retrieve uncovered topics, freshness-sensitive information,
explicit verification requests and conflicting evidence. After compaction/resume, recover missing
details with a focused search or `get_memory_history` for a known ID; a retained statement that a
search happened is not the result itself. Preserve context/project, source IDs and revisions with
reused facts. Earlier reads do not establish current revisions or write permissions.

From any directory, call `list_memory_contexts()` when its catalog is missing, does not cover the
required scopes, or current permissions need checking; otherwise reuse it. Pass `context="reference"`, or `context="projects"` with the desired
`project`. No `workdir` is needed. For automatic directory selection, pass the current absolute project
directory as `workdir`. Record decisions in project documentation and save lasting notes in writable contexts
explicitly when appropriate. Allow `mcp__project-memory__list_memory_contexts` in Claude's permissions
alongside the search/save tools if those are explicitly allowed.
For questions spanning contexts or projects, use the catalog's document names to map topics. Obtain
evidence for every relevant scope, reusing sufficient evidence still in context and searching
uncovered or freshness-sensitive parts separately. Combine the cited results. A multi-topic
request is not a reason to force the user to choose only one context.

The retrieval policy is instruction-based: the server does not suppress previously returned
results or keep a session-wide seen list. This allows recovery when the client's context changes.
After changing server instructions, restart `local.project-memory.mcp` and start new client sessions
so cached tool descriptions refresh. Also update the marked `project-memory` blocks in
`~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md`, `~/.copilot/copilot-instructions.md`, and
`~/.gemini/GEMINI.md`, preserving other instructions and client-specific transport rules.

## Synchronization is disabled

This setup installs **no synchronizer, watcher, import hook or scheduled publication**, and does not
create `sync_projects.json`. Routing only selects a database; it never scans a project. Manual MCP
saves are independent of project synchronization. Changes to source documents are not automatically
imported. The curated importer rejects broad legacy synchronization into these restored corpora.

Keep exports, private source documents, routing, container lists, downloaded models and database
snapshots out of Git. Only generic installation code and documentation should be committed.

## Inspect, restart and stop

```sh
brew services list
launchctl print gui/$(id -u)/local.project-memory.mcp
curl --fail http://127.0.0.1:8765/health
docker --context colima ps
claude mcp list
codex mcp list
copilot mcp list
```

Logs are in `~/Library/Logs/project-memory/mcp-server.stdout.log` and `mcp-server.stderr.log`.
The health endpoint confirms the shared model is loaded; a successful MCP search also checks Redis.
Colima's service lifecycle is documented in its [official FAQ](https://github.com/abiosoft/colima/blob/main/docs/FAQ.md).

Restart the shared process after code or route changes:

```sh
launchctl kickstart -k gui/$(id -u)/local.project-memory.mcp
```

After updating the checkout, restart the shared process to load its tool schemas. Open a new
client session if the displayed tools are cached. The shell client checks support before
sending a local-only candidate query or a save with an evidence reference.


To disable startup without deleting data:

```sh
launchctl disable gui/$(id -u)/local.project-memory.mcp
launchctl bootout gui/$(id -u)/local.project-memory.mcp
brew services stop colima
colima stop
```

Reinstall the MCP agent and run `brew services start colima` to enable startup again. Back up both
Redis databases using the repository's snapshot instructions before moving or removing Colima.

## Validation

On Apple Silicon with macOS 26.6 and Python 3.14.8, the pinned dependencies installed unchanged.
The full suite with `MEMORY_RUN_INTEGRATION=1`, `MEMORY_TEST_REAL_MODEL=1` and the cached model ran
102 tests: 98 passed, with four Windows-only tests skipped. This includes disposable Redis tests,
real HTTP clients, document-resource discovery, context selection without checkouts, model reuse and project isolation. Launcher
tests cover unavailable Docker, container startup failure, unavailable Redis and paths containing spaces.

## Enable memory history on an existing installation

Cache the local embedding model with
`.venv/bin/python scripts/provision-models.py` before offline startup. Relationships
are declared by agents; there is no additional comparison model. Keep the
existing embedding model, Redis containers, volumes and routes. Back up each Redis
instance and stop the MCP LaunchAgent while running `memory_history.py --redis-url
<configured-url>` for each destination. Then restart `local.project-memory.mcp`.
The migration preserves corpus text and embeddings; `/health` reports
`memory_history: 1`, `memory_relationships: "explicit"` and `relation_model: "off"`.
If version metadata is already initialized, no Redis migration is required for
explicit relationships: restart the server and reconnect clients for the new save
arguments. See
[memory history](MEMORY_HISTORY_PROPOSAL.md) for the complete procedure and limits.

## External MCP context sources

The optional `MEMORY_SOURCES` configuration attaches read-only sources to selected
contexts/projects. See [the source contract](CONTEXT_SOURCES.md). Install or reinstall
startup with the source configuration explicitly included:

```sh
.venv/bin/python scripts/install-macos-autostart.py --sources "$PWD/memory_sources.local.json"
```

The installer validates the source bindings before restarting the service. Pass the
same `--sources` argument when reinstalling to preserve this integration. No Redis
migration or source import is needed. `/health` reports the configured source count;
actual source availability is checked on demand.

Keep `memory_sources.local.json` and its credential file
`memory_sources.secrets.local.json` private and owner-readable. Both files are
ignored by Git and excluded from bundles. The Confluence adapter permits only
`confluence_searchContent` and `confluence_getContent`; coding agents' independent
Confluence connections retain their write tools. Configure a separately installed
upstream executable and update its path if that installation moves or is removed.
