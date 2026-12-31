---
name: daily-brief-deploy
description: Guide any AI coding agent to probe available LLM CLIs or OpenAI-compatible APIs, pick the best model for the user, deploy daily-brief-agent on Linux/VPS, verify with DRY_RUN, and enable twice-daily scheduled delivery.
---

# Daily Brief Agent 自适应部署技能

当用户希望在自己的 Linux 主机或 VPS 上复现、部署或迁移 `daily-brief-agent` 时，按以下 5 步执行，不绑定特定厂商模型，始终优先选用**用户当前已有且可用的模型后端**。

## Step 1：环境与模型能力探测

在目标 Linux 主机只读探测（不修改系统配置）：
1. 检查系统资源与依赖：`uname -a`、`free -h`、`python3 --version`（需 3.11+）、`git`、`bash`。
2. 检查已安装的模型 CLI：
   - `command -v agy && agy models`（Antigravity CLI）
   - `command -v claude && claude --version`（Claude Code CLI）
   - `command -v codex && codex --version`（Codex CLI）
3. 若主机未安装任何已登录的 Agent CLI，询问用户是否提供任意 OpenAI 兼容 API（如 DeepSeek、OpenRouter、OpenAI、通义、Kimi、智谱或本地 vLLM/Ollama）。

## Step 2：与用户确认 4 项最小参数

向用户给出唯一推荐并确认：
1. **模型后端与模型名**：
   - `agy`：Free/Plus/追求极省额度推荐 `gemini-helium-xhigh`；Pro/Ultra 追求深度分析推荐 `gemini-4-neon-high`。
   - `claude`：推荐当前账号主力 Sonnet/Opus 模型（仅放行 `WebSearch,WebFetch`）。
   - `codex`：选用账号可用推理模型并设 `CODEX_REASONING_EFFORT=high`。
   - `openai_compat`：确认 `OPENAI_API_BASE`、`OPENAI_MODEL`，并将 `OPENAI_API_KEY` 仅写入 `600` 权限 `.env`。
2. **订阅模式**：需要他人发信 `订阅`/`退订` 自动生效首选 `DAILY_BRIEF_SUBSCRIPTION_MODE=imap`（直接复用应用密码，免 Google Cloud OAuth）；仅个人固定收件人选 `static`；需 Gmail API 标签管理再选 `gmail`。
3. **发信与收件**：SMTP 主机/端口（常用 `465` SSL）、发件邮箱、应用专用密码/授权码、收件邮箱列表。
4. **发信时段**：默认 Asia/Shanghai `06:00` 与 `18:00`（预检提前 15 分钟：`05:45` 与 `17:45`）。说明 `>= 17:00` 自动视为晚间版并省略“历史上的今天”。

## Step 3：安装与私有配置初始化

1. 克隆仓库并建立虚拟环境：`python3 -m venv .venv && .venv/bin/python -m pip install -e .`。
2. 复制并锁权（`chmod 600`）：
   - `.env.example` → `.env`（填写 SMTP 凭据、`DAILY_BRIEF_SUBSCRIPTION_MODE`、各 CLI 绝对路径或 `OPENAI_API_KEY`）
   - `config/agent-runtime.env.example` → `config/agent-runtime.env`（填写所选 `AGENT_PROVIDER` 与对应模型参数）
   - `state/subscribers.example.json` → `state/daily-brief-subscribers.json`（填写 `owner` 与 `subscribers`）
3. 运行全量本地回归测试：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v` 与 `bash -n scripts/*.sh`。

## Step 4：端到端真实 `DRY_RUN=1` 验收（严禁跳过）

先不发真邮件，跑通完整链路：
```bash
./scripts/run-subscription-preflight.sh
DAILY_BRIEF_DRY_RUN=1 ./scripts/run-daily-brief.sh
```
验收通过标准（缺一不可）：
- `subscription_preflight=ok`
- `source_collection=... lanes:11/11 ... markets:22/22`
- `brief_validation=ok`
- `usage_banner=ok`（若未关闭顶部 Token 统计栏）
- `dry_run=true send_success=0 send_failed=0`

## Step 5：实发 1 封验收与启用定时任务

1. 直接使用刚通过校验的样稿验证真实 SMTP 投递（无需二次消耗模型）：
   ```bash
   PYTHONPATH=src .venv/bin/python -m daily_brief_agent.smtp_send logs/dry-run-message-*.md state/daily-brief-subscribers.json
   ```
   确认输出 `send_success=N send_failed=0`，并把样稿复制为 `logs/sent-message-*.md` 供下一期去重。
2. 按实际安装目录和运行用户调整 4 个 systemd 单元并执行 `sudo systemd-analyze verify` 与 `sudo systemctl daemon-reload`。
3. 启用定时器：`sudo systemctl enable --now daily-brief-subscription.timer daily-brief-agent.timer`；如 `Persistent=true` 在首次启用时立即触发补跑且刚已发过测试信，按需停止该次重复运行，再用 `systemctl list-timers --all daily-brief-*.timer` 确认下一次触发时间准确。
