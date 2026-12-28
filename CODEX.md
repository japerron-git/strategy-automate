# CODEX.md — entry point for OpenAI Codex CLI

Codex CLI, read [`AGENTS.md`](AGENTS.md) first, then [`memory/MEMORY.md`](memory/MEMORY.md) for the durable Strategy automation index.

Everything else (skills, scripts, env-var setup) is in the repo structure documented in [`README.md`](README.md).

Notes specific to Codex:
- Codex finds this repo's skills by itself: `.agents/skills/` holds one small pointer per skill (name, description, where the real file is). `/skills` lists them and `$<name>` starts one. The instructions themselves are in `skills/<name>/SKILL.md`; read `AGENTS.md` before them. The authoritative skill list and precedence chain are in `AGENTS.md` (cold-start routing) — do not rely on any list here.
- All shell commands run via Codex's default shell tool. Prefer `/usr/bin/python3` on machines with Anaconda OpenSSL mismatch (see `memory/reference_strategy_env.md`).
- MCP tool names (`get_projects`, `get_models` — older servers `get_mosaic_models` — `get_semantics`, `query`) are referenced in memory. If you have no MCP, see the REST fallback in `AGENTS.md`.

Git defaults and credentials are in [`AGENTS.md`](AGENTS.md).
