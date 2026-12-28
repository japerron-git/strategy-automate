# GEMINI.md — entry point for Gemini CLI

This repo's agent instructions live in [`AGENTS.md`](AGENTS.md). Gemini CLI, please read that file first, then `memory/MEMORY.md` for the durable knowledge index.

Everything else (skills, scripts, env-var setup) is in the repo structure documented in [`README.md`](README.md).

Skills: Gemini CLI finds the pointers in `.agents/skills/` by itself (one per skill; `gemini skills list` shows them). Each one leads to the real file, `skills/<name>/SKILL.md`.

Git defaults and credentials are in [`AGENTS.md`](AGENTS.md).
