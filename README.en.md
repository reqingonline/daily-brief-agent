# Daily Brief Agent

Daily Brief Agent is a model-agnostic, production-oriented pipeline for creating Chinese global-news and market email briefings. It combines broad source collection, history-aware editorial context, pluggable AI backends (Antigravity CLI `agy`, Claude Code CLI `claude`, Codex CLI `codex`, or any OpenAI-compatible HTTP API such as DeepSeek / OpenRouter / OpenAI / Qwen / Kimi / local servers), strict local validation, bounded error-informed regeneration, optional top-of-email token usage stats, static or Gmail-command subscriber management, and per-recipient SMTP delivery.

AI coding agents can read [`AGENTS.md`](AGENTS.md) and [`.agents/skills/daily-brief-deploy/SKILL.md`](.agents/skills/daily-brief-deploy/SKILL.md) to probe available CLIs or API keys, recommend the best model for the user, and complete deployment safely.

The public repository contains no production credentials, subscribers, reports, logs, or host details. Start with the [Chinese README](README.md) for installation and operations.

Core reliability rule: a quality failure may trigger a full repair generation, but validation is never bypassed and invalid output is never sent.
