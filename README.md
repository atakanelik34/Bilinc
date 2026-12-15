<!-- mcp-name: io.github.atakanelik34/bilinc -->

<p align="center">
  <a href="https://bilinc.space/?utm_source=github&utm_medium=readme&utm_campaign=bilinc"><img src="https://raw.githubusercontent.com/ReARCLabs/bilinc/9774f8a97fb16b16cea10b974e9179e6f41df826/docs/assets/readme-hero.jpg" alt="Bilinc: memory you can look back through. Hosted memory for AI agents." width="100%"></a>
</p>

# Bilinc

[![PyPI](https://img.shields.io/pypi/v/bilinc.svg)](https://pypi.org/project/bilinc/)
[![Python](https://img.shields.io/pypi/pyversions/bilinc.svg)](https://pypi.org/project/bilinc/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/ReARCLabs/bilinc/blob/main/LICENSE)
[![MCP](https://img.shields.io/badge/MCP-server-purple.svg)](https://bilinc.space/for/mcp)
[![atakanelik34/Bilinc MCP server](https://glama.ai/mcp/servers/atakanelik34/Bilinc/badges/score.svg)](https://glama.ai/mcp/servers/atakanelik34/Bilinc)
<a href="https://pepy.tech/project/bilinc"><img src="https://static.pepy.tech/badge/bilinc" alt="Downloads"></a>

**Hosted memory for AI agents.** Save what your agents learn, recall it before they act, see who wrote each memory and what changed, and roll back when a run goes wrong.

The `bilinc` package on PyPI is the Python SDK, the `bilinc` CLI and the stdio MCP adapter for [Bilinc Cloud](https://bilinc.space/?utm_source=github&utm_medium=readme&utm_campaign=bilinc). Its source is [ReARCLabs/bilinc](https://github.com/ReARCLabs/bilinc); the hosted service is not part of the package.

## Start in 60 seconds

**Claude, ChatGPT or Codex, without Python.** In Claude, open **Customize → Connectors → Add custom connector**, name it Bilinc and paste `https://mcp.bilinc.space/mcp`. Sign in and choose read-only or read and write. In Claude Code:

```bash
claude mcp add --transport http --scope user bilinc https://mcp.bilinc.space/mcp
```

The same address works in ChatGPT and Codex: [remote MCP guide](https://bilinc.space/docs/remote-mcp).

**Python, the CLI or any MCP client.**

```bash
pip install -U bilinc
bilinc login        # browser sign-in, free, no card required
bilinc quicktest    # one hosted commit, one recall and a status check
```

`bilinc login` saves an API key for this computer with owner-only permissions; the key never appears in a URL or your terminal. Without a browser, use `bilinc login --device`. For CI and scripts, set `BILINC_API_KEY`.

## Where Bilinc sits

<p align="center"><img src="https://raw.githubusercontent.com/ReARCLabs/bilinc/9774f8a97fb16b16cea10b974e9179e6f41df826/docs/assets/where-bilinc-sits.png" alt="Claude, ChatGPT, Codex, Cursor and Python agents connect with a sign-in or an API key to one Bilinc Cloud workspace. Operations: commit, recall, revise, forget; snapshot, diff, rollback; list, history, export, confirm. Every memory keeps who wrote it, every version, why it changed and when it was last confirmed." width="100%"></p>

Every write records where it came from and returns a version you can pass back, so a change is refused if the memory moved since you read it. Forget requires a reason and revise accepts one. In the remote connector, recall shows when each memory was last confirmed and marks entries past their review window as possibly outdated; nothing is hidden or deleted by that check.

## Benchmark

On [DolphinBench](https://dolphinbench.ai/leaderboard), Mem0's open benchmark for agent memory, the Hermes agent with GPT 5.6 Luna and Bilinc as its memory passed **443 of 600 tasks (73.8%)** for $55.61. On the published leaderboard (read 25 November 2026) the best memory system on the same harness and model was Mem0 with 424 of 600 (70.7%) for $96.21; with no external memory the same setup passed 394.

Method, per-persona results and the full table: [bilinc.space/benchmark](https://bilinc.space/benchmark?utm_source=github&utm_medium=readme&utm_campaign=bilinc). Grade files and a verify script: [ReARCLabs/bilinc-dolphinbench-results](https://github.com/ReARCLabs/bilinc-dolphinbench-results), archived as [doi:10.5281/zenodo.24525418](https://doi.org/10.5281/zenodo.24525418).

## Similar is not the same as current

<p align="center"><img src="https://raw.githubusercontent.com/ReARCLabs/bilinc/9774f8a97fb16b16cea10b974e9179e6f41df826/docs/assets/similar-vs-current.png" alt="Search over saved text returns three similar answers to 'where do we deploy?' and cannot say which is current. Bilinc recall returns the key deploy.target with value production, who wrote it, why and when it was confirmed, with its history from v1 staging to v2 production." width="100%"></p>

Use Bilinc when:

- a long-running agent (coding, support, research, a personal assistant) needs earlier decisions before a risky action;
- you need to know which run, tool or person wrote a piece of agent state;
- a bad run wrote wrong state and you need a way back, not a manual cleanup;
- several agents or teammates share one memory and you want per-key access and visible usage.

Reach for something else when you only need semantic search over documents (a vector database is the simpler tool), when you need a fully self-hosted memory runtime (this package is an Apache-2.0 client for Bilinc Cloud; the memory engine is hosted, not shipped), or when you want the memory layer to also be your agent framework.

## Python SDK

```python
from bilinc import CloudClient

client = CloudClient()  # reads BILINC_API_KEY or the key saved by `bilinc login`

# Write, and keep the version for optimistic concurrency.
written = client.commit("agent.goal", {"ship": "reliable memory"}, memory_type="semantic")
results = client.recall("agent goal", limit=5)

# Correct something you already know. Fails if the key does not exist.
client.revise("agent.goal", {"ship": "verifiable memory"},
              reason="scope corrected", expected_version=written["entryVersion"])

# Checkpoint before risky work, then see what changed.
snapshot = client.create_snapshot(label="before-autonomous-run")["snapshot"]
client.diff(snapshot["id"])

# Recover. The preview is free; executing needs its token.
preview = client.rollback_preview(snapshot["id"], reason="undo bad agent run")
client.rollback(snapshot["id"], confirmation_token=preview["confirmationToken"],
                reason="undo bad agent run")

# Review what is stored. Listing, history and export are free reads.
for entry in client.iter_memories(prefix="agent."):
    print(entry["key"], entry["updatedAt"])
client.history("agent.goal")
client.confirm("agent.goal")   # still accurate; costs one write

# Take a memory out of use. A reason is required and recorded.
client.forget("agent.goal", reason="superseded by the planner service")
```

## CLI

```bash
bilinc status                          # plan, capabilities, limits, usage
bilinc commit --key agent.goal --value '{"ship":"reliable memory"}'
bilinc recall --query "agent goal"
bilinc revise --key agent.goal --value '{"ship":"verifiable memory"}' --reason "scope corrected"
bilinc list --prefix agent.            # keys, types, update times, value previews
bilinc history agent.goal              # recorded changes, newest first
bilinc snapshot create --label before-autonomous-run
bilinc diff --from-snapshot snap_...
bilinc export -o bilinc-export.json    # full values; the file is readable only by you
bilinc forget --key agent.goal --reason "superseded by the planner service"
```

Rollback is two steps, and execute never prompts, so it is safe in automation:

```bash
bilinc rollback preview --snapshot snap_... --reason "undo bad agent run"
bilinc rollback execute --snapshot snap_... --reason "undo bad agent run" \
  --confirmation-token <token-from-preview>
```

## MCP adapter

The stdio adapter works with any MCP client: Claude Code, Codex, Cursor, Hermes Agent, opencode and others. After `bilinc login`, let the CLI write the setup:

```bash
bilinc mcp install --client claude-code     # prints a ready `claude mcp add ...` command
bilinc mcp install --client claude-desktop  # prints the config and where Claude Desktop keeps it
bilinc mcp install                          # plain mcpServers JSON for any other client
```

The config carries no key; the adapter reads the one `bilinc login` saved. On a machine without one, add `"env": { "BILINC_API_KEY": "..." }`.

| Tool | What it does |
| --- | --- |
| `commit_mem` | Save durable state with its source; returns a version. |
| `recall` | Find earlier context and decisions before acting. |
| `revise` | Correct an existing memory. It never creates one. |
| `forget` | Take a memory out of use. **Destructive**; a reason is required. |
| `status` | Workspace, plan, capabilities, limits and usage. Never billed. |
| `snapshot` | Save a checkpoint before risky work, or list checkpoints. |
| `diff` | Compare a checkpoint with another one or with now. |
| `rollback` | Restore a checkpoint: a free preview, then a confirmed execute. |
| `list_memories` | Browse what is stored. Free. |
| `history` | One memory's changes, newest first. Free. |
| `confirm` | Record that a memory is still accurate. One write. |
| `dream_start` | Start a dream pass: the entries changed since the last one, for your agent to review. Stdio adapter and hosted connector. |
| `dream_apply` | Apply the dream's merges, retirements, confirmations and flags. **Destructive**; undo with `dream_undo`. Stdio adapter and hosted connector. |
| `dream_undo` | Undo a dream in one step, for 7 days. Stdio adapter and hosted connector. |
| `export_wiki` | Write your memory as Obsidian-compatible Markdown into a folder on your machine, the same export as `bilinc wiki`. Stdio adapter only. |

The remote connector at `https://mcp.bilinc.space/mcp` has 13 tools, the dream tools included; a read-only connection lists only the four read tools. Client guides: [Claude Code](https://bilinc.space/docs/claude-code) · [Codex](https://bilinc.space/docs/codex) · [Cursor](https://bilinc.space/docs/cursor) · [any MCP client](https://bilinc.space/for/mcp).

## Forget and purge

<p align="center"><img src="https://raw.githubusercontent.com/ReARCLabs/bilinc/9774f8a97fb16b16cea10b974e9179e6f41df826/docs/assets/forget-and-purge.png" alt="Comparison of forget and forget --purge. Both stop recall and hide earlier values in memory history. After forget, saved checkpoints still contain the memory and the audit trail keeps each change. After purge, the memory is removed from every checkpoint and its values are removed from the audit trail; the key name and a fingerprint of each change stay. Encrypted backups keep earlier copies until they expire in both cases." width="100%"></p>

Since 2.5.0: `client.forget(key, reason=..., purge=True)`, `bilinc forget --key ... --reason ... --purge`, or `"purge": true` in the REST API also removes the memory's stored content from storage and history. It works on a memory you forgot earlier and cannot be undone. See the [privacy policy](https://bilinc.space/privacy) for what is kept and for how long.

## Hosted API

All endpoints live under `https://bilinc.space`. Memory operations need an API key and an active Bilinc Cloud plan; the free plan needs no card.

| Endpoint | Notes |
| --- | --- |
| `GET /api/cloud/health` | Public service health. No key, never billed. |
| `GET /api/cloud/status` | What one key can do. Never billed. |
| `POST /api/cloud/memory/commit` · `recall` · `revise` | Write, read, correct. |
| `POST /api/cloud/memory/forget` | Destructive. Reason required; `"purge": true` also removes stored content. |
| `GET` · `POST /api/cloud/memory/snapshots` | List (free) or create checkpoints. |
| `POST /api/cloud/memory/diff` | Compare checkpoints. Free. |
| `POST /api/cloud/memory/rollback/preview` | Free. Returns a confirmation token. |
| `POST /api/cloud/memory/rollback` | Destructive. Requires that token. |

Send an `Idempotency-Key` header on any write you might retry: the same key with the same payload replays the original result and is billed once; a different payload is refused with `409 idempotency_conflict`. Saves that contain a credential, such as an API key, token or private key, are refused with `secret_detected` and the value is never echoed back.

## What leaves your machine

Bilinc is a cloud SDK: `commit`, `recall`, `revise`, `export` and the other calls send the memory keys and values you pass, with your API key, to Bilinc Cloud over HTTPS. The package keeps no memory store on your computer. `bilinc login` saves the API key and the host it belongs to in `~/.config/bilinc/config.json` (or `$BILINC_CONFIG_DIR`), readable only by you (0600); `bilinc wiki` and the `export_wiki` tool write files only to the folder you name. Remove a memory with `forget`, and its stored content as well with `--purge`. What Bilinc Cloud keeps, and for how long, is in the [privacy policy](https://bilinc.space/privacy).

## What's new in 2.7.6

- **Trace setup for Claude Code**: with the Bilinc plugin for Claude Code, `/bilinc:trace on` now gets its own trace-only key from the key `bilinc login` saved, so no key is pasted anywhere. A trace key can only send trace events; it cannot read or change memory, and it stops working when the key that asked for it is revoked. No SDK code changes.

## What's new in 2.7.5

- **Apache-2.0 license**: the `bilinc` package (SDK, CLI and MCP adapter) is now licensed under Apache-2.0, so you can build it into commercial products. Earlier versions stay under the Business Source License 1.1. No code changes.

## What's new in 2.7.4

- **Agent app labels**: the local MCP adapter tells Bilinc Cloud which agent app is calling (the name and version it gave in MCP `initialize`, such as Claude Code or Cursor), so usage can be shown per app. Labels only, never used for identity.

## What's new in 2.7.3

- **Faster hosted recall**: Bilinc Cloud reads only the columns recall uses, loads result details in one query, no longer slows sharply on "what is the current X" questions over thousands of memories, and lists checkpoints from small summaries instead of reading every checkpoint in full.
- **Recall timing**: hosted recall responses carry a `Server-Timing` header (no memory content) so slow calls can be traced.

## What's new in 2.7.2

- **Safer base URLs**: the API key goes only to an `https://` host (plain `http://` only for localhost), a key saved by `bilinc login` goes back to the host it was saved for, and saving a key for a host other than bilinc.space needs `--allow-custom-host`.
- **Newer minimum dependencies**: `mcp>=1.30.0` and `certifi>=2026.10.18`, which close known advisories in older versions.

## What's new in 2.7.1

- **Newer optional libraries**: the `semantic` and `embeddings` extras accept sentence-transformers 6 and huggingface_hub 2; development installs accept pytest 9 and mypy 2.

## What's new in 2.7.0

- **Wiki export**: `bilinc wiki <dir>` writes your memory as Obsidian-compatible Markdown, one page per key, with recent changes, links between keys and an index. It is one-way, never touches files it did not write, and reruns reuse unchanged pages. `--wikilinks` writes `[[...]]` links; the stdio MCP adapter has the same export as `export_wiki`.
- **Dream pass**: your agent tidies its own memory (merges duplicates, retires stale entries, flags what a person should decide) and you can undo the pass's own changes in one step for 7 days. Bilinc runs no model for this. Available in the SDK, the CLI (`bilinc dream`), the stdio MCP adapter and the hosted connector.

Every release: [changelog](https://bilinc.space/changelog).

## Links

- [bilinc.space](https://bilinc.space/?utm_source=github&utm_medium=readme&utm_campaign=bilinc) · [Docs](https://bilinc.space/docs) · [Install guide](https://bilinc.space/install) · [Pricing](https://bilinc.space/pricing) (free plan, no card) · [Changelog](https://bilinc.space/changelog) · [Trust](https://bilinc.space/trust)
- Compare: [vector memory](https://bilinc.space/compare/vector-memory) · [Mem0](https://bilinc.space/compare/mem0) · [Zep](https://bilinc.space/compare/zep) · [Letta](https://bilinc.space/compare/letta)
- Guides: [What is AI agent memory?](https://bilinc.space/answers/ai-agent-memory) · [Rolling back an agent memory write](https://bilinc.space/answers/agent-memory-rollback) · [Auditing what an agent remembered](https://bilinc.space/answers/audit-agent-memory)
- For machines: [llms.txt](https://bilinc.space/llms.txt) · [ai-index.json](https://bilinc.space/ai-index.json)

## Feedback and security

Questions, bugs and ideas: [GitHub Issues](https://github.com/ReARCLabs/bilinc/issues). Report security issues privately to bilincsupport@rearclabs.com (see [security.txt](https://bilinc.space/.well-known/security.txt)). Please keep memory values, API keys and production logs out of issues and screenshots.

## License

Apache License 2.0, from version 2.7.5. Copyright ReARC Labs Inc. See [LICENSE](https://github.com/ReARCLabs/bilinc/blob/main/LICENSE) and [NOTICE](https://github.com/ReARCLabs/bilinc/blob/main/NOTICE). Versions up to 2.7.4 were released under the Business Source License 1.1. The hosted Bilinc Cloud service is not part of this package. The memory engine behind that service is a separate codebase under the Business Source License 1.1 and is not distributed in this package.
