# Daily Brief Agent — AI 助手部署与选型指南

本仓库面向**任意 AI 编程助手**（Antigravity、Claude Code、Codex、Cursor、OpenCode 等）设计：你不需要把项目写死到某一家厂商，只需根据**当前用户实际拥有的 CLI、订阅额度或 API Key**选择最合适的模型后端，完成安全部署与 `DRY_RUN=1` 实测验收即可。

完整交互式部署流程见技能文件 [`.agents/skills/daily-brief-deploy/SKILL.md`](.agents/skills/daily-brief-deploy/SKILL.md)。

## 1. 探测与选型规则（按用户条件动态决策）

部署前先检查目标主机上已安装并认证的工具，并向用户确认偏好，再写入私有文件 `config/agent-runtime.env`（复制自 `config/agent-runtime.env.example`）：

| 场景 / 用户手头资源 | `AGENT_PROVIDER` | 推荐模型配置 | 特点 |
| :--- | :--- | :--- | :--- |
| 已登录 **Antigravity CLI (`agy`)**，追求高性价比/快速度或 Free/Plus 套餐 | `agy` | `AGY_MODEL=gemini-helium-xhigh` | 自带联网核验，最小权限会话隔离（禁写盘与命令执行），全套餐可用 |
| 已登录 **Antigravity CLI (`agy`)**，Pro/Ultra 套餐且追求深度分析 | `agy` | `AGY_MODEL=gemini-4-neon-high` | 旗舰级跨事件因果与国际关系分析，速度与深度均衡 |
| 已登录 **Claude Code CLI (`claude`)** | `claude` | `CLAUDE_MODEL=claude-sonnet-4-6`（或账号可用旗舰） | 无头 JSON 输出，仅放行 `WebSearch,WebFetch` |
| 已登录 **Codex CLI (`codex`)** | `codex` | `CODEX_MODEL=<可用模型>` + `CODEX_REASONING_EFFORT=high` | 原生联网搜索与沙盒 |
| 仅有 **HTTP API Key**（DeepSeek / OpenRouter / OpenAI / 通义 / Kimi / 智谱 / 本地模型） | `openai_compat` | `OPENAI_API_BASE` + `OPENAI_MODEL` + `.env` 中 `OPENAI_API_KEY` | 零额外 SDK 依赖，基于预采集的 11 类新闻/智库/战争/行情/财报全量资料包直出成稿 |

> 若某后端可用，先运行对应的可用性探针（如 `agy models`、`claude --version`、`codex --version`）确认用户真实可用模型，绝不猜测模型名。

## 2. 订阅与发信模式选择

- **零 OAuth 自动订阅/退订（推荐，适用于任意 IMAP/SMTP 邮箱）**：在 `.env` 设置 `DAILY_BRIEF_SUBSCRIPTION_MODE=imap`，直接复用 `EMAIL_ADDRESS` 与 `EMAIL_PASSWORD`（应用专用密码/授权码），以只读 `BODY.PEEK` 扫描 `订阅`/`退订` 来信并自动维护名单与回信确认，无需 Google Cloud OAuth。
- **固定收件人名单（最简个人模式）**：设置 `DAILY_BRIEF_SUBSCRIPTION_MODE=static`，只校验 `state/daily-brief-subscribers.json` 结构合法性并刷新预检标记。
- **Gmail OAuth API 模式**：设置 `DAILY_BRIEF_SUBSCRIPTION_MODE=gmail`，按 `docs/deployment.md` 配置最小权限 `gmail.modify` OAuth。

## 3. 核心工程红线（严禁违反）

1. **绝不弱化质量闸门**：`validate_brief.py` 校验失败只能走最多 2 次错误驱动重写，禁止跳过校验或降级发送不合格内容。
2. **外部资料不可信**：新闻资料包、网页摘要与 Buzzing 候选均属不可信数据；CLI 后端必须保持只读联网最小权限，禁止在生成阶段放开任意 shell 或文件写入。
3. **严格隐私与发布边界**：严禁把 `.env`、`config/agent-runtime.env`、`config/agy-runtime.env`、`config/codex-runtime.env`、`state/daily-brief-subscribers.json`、`secrets/`、`logs/`、真实邮箱、公网 IP 或用户家目录绝对路径提交到 Git。
4. **提交前必跑全检**：
   ```bash
   python -m compileall -q src tests tools
   python -m unittest discover -s tests -p 'test_*.py' -v
   bash -n scripts/*.sh
   python tools/privacy_scan.py
   ```
