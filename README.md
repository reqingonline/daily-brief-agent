# Daily Brief Agent

一个面向生产环境、**模型无关（Model-Agnostic）**的中文全球新闻与市场邮件简报系统。它不是简单的“抓 RSS 后让模型总结”，而是把资料采集、历史去重、联网核验、模型写作、结构化质量校验、错误驱动的完整重写、订阅安全、顶部真实 Token 统计与 SMTP 发送串成一条可审计链路。

你可以直接把本仓库交给任意 AI 编程助手（Antigravity、Claude Code、Codex、Cursor 等），AI 读取 [`AGENTS.md`](AGENTS.md) 与 [部署技能](.agents/skills/daily-brief-deploy/SKILL.md) 后，会根据你手头已有的 CLI 或 API 自动选型并完成部署。

## 核心流程

```text
订阅预检（static 静态名单 / gmail 邮件命令）
    -> 历史简报与“历史上的今天”去重上下文
    -> 11 类新闻 / 可选 Buzzing 发现 / 事实核查 / 智库 / 战争 / 22 项行情与财报日历采集
    -> 可插拔 AI 模型后端生成完整 HTML（agy / claude / codex / openai_compat）
    -> 本地结构、语言、直链粒度、来源多样性与财报域名校验
    -> 最多两次错误驱动的完整重写
    -> 校验通过后注入顶部真实 Token 与耗时统计栏
    -> 按订阅者逐一 SMTP 发送
```

设计原则：**校验失败可以自动修复，但绝不绕过校验发送不合格内容。**

## 支持的模型后端（任选你手头可用的）

通过私有配置 `config/agent-runtime.env`（复制自 [`config/agent-runtime.env.example`](config/agent-runtime.env.example)）一键切换，核心采集/校验/发信链路零耦合：

| `AGENT_PROVIDER` | 对应工具 / 接口 | 联网能力 | 适用场景与示例模型 |
| :--- | :--- | :--- | :--- |
| `agy` | **Antigravity CLI (`agy`)** | 内置 `search_web`，会话级禁用命令执行与写盘 | `gemini-helium-xhigh`（全套餐高性价比）、`gemini-4-neon-high`（Pro/Ultra 深度分析）等任意 `agy models` |
| `claude` | **Claude Code CLI (`claude`)** | 仅放行 `WebSearch,WebFetch` | `claude-sonnet-4-6` / 账号可用 Claude 模型 |
| `codex` | **OpenAI Codex CLI (`codex`)** | 内置 `--search` 与沙盒 | 账号可用 Codex / GPT 推理模型 |
| `openai_compat` | **任意 OpenAI 兼容 HTTP API**（纯标准库，零额外依赖） | 基于预采集全量资料包直出 | DeepSeek (`deepseek-reasoner`)、OpenRouter、OpenAI、通义、Kimi、智谱、Ollama/vLLM 等 |

## 特性

- 11 个新闻类别交错采集，避免单一媒体或单一主题占满头部；
- Buzzing 仅作为最多 3 条的可选发现候选池，抓取失败不影响主流程，也不产生独立邮件栏目；
- 独立的事实核查、权威智库、战争观察、国际期货（1 日涨跌口径与正确合约单位）、股票指数和结构化财报日历候选池；
- 参考最近已发送简报做 72 小时新闻/战争、7 天智库/核查以及跨期“历史上的今天”去重；
- 强制校验来源域名多样性、集中度、裸首页链接上限（禁止用站点根主页冒充文章直链）、财报一手域名与语言纯净度；
- 首稿不合格时，将具体错误反馈给模型，最多完整重写两次；
- 校验通过后在邮件顶部自动注入全口径 Token（新增输入 / 缓存命中 / 输出与思考）与耗时统计条（可用 `DAILY_BRIEF_SHOW_USAGE_BANNER=0` 关闭）；
- 支持零 OAuth 的 `imap` 自动订阅/退订模式（直接复用邮箱应用专用密码/授权码，只读 `BODY.PEEK` 不改未读状态），同时支持 `static` 固定名单与 `gmail` OAuth 模式；
- SMTP 按收件人单独发送，日志只输出计数，不暴露邮箱地址；
- 提供 systemd 模板、CI、隐私扫描和全量隔离回归测试。

## 快速开始

要求：Linux、Python 3.11+、Bash、任一支持的模型后端（`agy` / `claude` / `codex` 或 OpenAI 兼容 API Key），以及 SMTP 发信账号。

```bash
git clone https://github.com/reqingonline/daily-brief-agent.git
cd daily-brief-agent
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .

cp .env.example .env
cp config/agent-runtime.env.example config/agent-runtime.env
cp state/subscribers.example.json state/daily-brief-subscribers.json
chmod 600 .env config/agent-runtime.env state/daily-brief-subscribers.json
```

修改上述私有配置后，先执行不发送邮件的端到端验收：

```bash
./scripts/run-subscription-preflight.sh
DAILY_BRIEF_DRY_RUN=1 ./scripts/run-daily-brief.sh
```

Buzzing 候选池默认开启，但它不是必需来源；设置 `DAILY_BRIEF_BUZZING_ENABLED=0` 只会关闭这组补充发现，不会关闭常规新闻、事实核查或质量校验。

真实部署、Gmail OAuth、systemd 和回滚步骤见 [部署文档](docs/deployment.md)。提示词分层、资料信任边界、质量规则和自动修复机制见 [模型设计](docs/model-design.md)。给 AI 助手直接读取的自动选型与部署规范见 [`AGENTS.md`](AGENTS.md)。

## 配置边界

可以提交：

- `config/brief-prompt.txt`：编辑模型和版式规则；
- `config/source-policy.txt`：来源、核验和安全策略；
- `AGENTS.md`、`.agents/skills/` 与所有 `*.example` 示例文件。

严禁提交：

- `.env`、`config/agent-runtime.env`、`config/agy-runtime.env`、`config/codex-runtime.env`；
- SMTP 密码、API Key、Gmail OAuth 客户端或刷新令牌；
- `state/` 中的真实收件人和命令状态；
- `logs/`、`workspace/`、生成邮件、拒收草稿和资料包；
- VPS 地址、用户名、私钥、生产绝对路径或任何 CLI 登录凭证。

发布前运行：

```bash
python tools/privacy_scan.py
```

## 定时设计

默认 systemd 模板使用 Asia/Shanghai：

- `05:45`、`17:45`：订阅预检；
- `06:00`、`18:00`：开始生成；
- 校验通过后立即发送。

`06:00`/`18:00` 是生成卡点，不是保证收件的时刻（实际耗时主要来自联网核验和模型推理，通常数分钟内送达）。`>= 17:00` 自动进入晚间版并省略“历史上的今天”。

## 测试

```bash
python -m compileall -q src tests tools
python -m unittest discover -s tests -p 'test_*.py' -v
bash -n scripts/*.sh
python tools/privacy_scan.py
```

测试不会连接真实 SMTP，也不会给任何人发送邮件。

## 许可证

[MIT](LICENSE)


## Star 趋势

<p align="center">
  <a href="https://www.star-history.com/?repos=reqingonline%2Fdaily-brief-agent&amp;type=date&amp;legend=top-left">
    <img src="https://api.star-history.com/chart?repos=reqingonline%2Fdaily-brief-agent&amp;type=date&amp;legend=top-left" alt="reqingonline/daily-brief-agent Star 趋势" width="100%" />
  </a>
</p>
