# 变更记录

本文件按提交记录本仓库每次提交实际更新的内容和日报板块。提交代码、配置、测试或文档时，必须在同一个提交中补充一条记录；如果一次提交同时影响多个板块，逐项列出。不要把生产收件人、VPS 地址、绝对生产路径、运行日志、邮件正文或凭据写入这里。

记录格式：

```text
## YYYY-MM-DD · commit message
- 提交：<短 hash；提交前可写 commit message，提交后补齐 hash 时另建一条记录>
- 栏目/模块：<日报板块或内部模块>
- 更新：<具体改动>
- 验证：<测试、校验或未验证边界>
```

## 2026-12-31 · feat: add zero-OAuth IMAP automatic subscription manager

- 提交：随本 PR 提交
- 栏目/模块：订阅预检、IMAP 自动订阅/退订管理、回信文案、隐私扫描与部署文档
- 更新：新增 `imap_subscription_manager.py`，直接复用 `.env` 中的邮箱应用专用密码以只读 `INBOX`（`readonly=True` + `BODY.PEEK`）扫描近 7 天精确 `订阅`/`退订` 来信，复用 `sender_is_safe`、`exact_command`、`CommandJournal` 与 `SubscriberStore` 实现免 Google Cloud OAuth 的自动增删订阅与 SMTP 确认回信；更新自动回复文案至 `北京时间 06:00、18:00`；在 `run-subscription-preflight.sh` 支持 `DAILY_BRIEF_SUBSCRIPTION_MODE=imap`，并将 `imap-command-journal.json` 纳入隐私扫描黑名单。
- 验证：新增 `tests/test_imap_subscription_manager.py` 覆盖只读抓取、附件忽略、发件人过滤、订阅/退订与幂等性；通过本地与 Linux 生产主机完整测试、真实 Gmail IMAP 预检验证及 `privacy_scan.py`。

## 2026-12-31 · feat: add multi-provider AI backends, quality fixes, and agent setup skill

- 提交：随本 PR 提交
- 栏目/模块：模型后端调度（agy / claude / codex / openai_compat）、静态订阅预检、顶部 Token 统计栏、Yahoo 行情与玉米单位、历史上的今天跨期去重、直链质量闸门、18:00 晚间版定时与 AI 部署技能
- 更新：
  1. 新增可插拔多模型后端支持：Antigravity CLI（`agy_runner.py`，stream-json stdin 与会话级最小只读联网权限）、Claude Code CLI（`claude_runner.py`，仅放行 `WebSearch,WebFetch`）、任意 OpenAI 兼容 HTTP API（`openai_compat_runner.py`，纯标准库适配 DeepSeek / OpenRouter / OpenAI / 通义 / Kimi 等），并保持原有 Codex CLI 完全兼容；新增通用配置模板 `config/agent-runtime.env.example` 与 `config/agy-runtime.env.example`。
  2. 新增免 Gmail OAuth 的静态收件人预检模式（`static_preflight.py` + `DAILY_BRIEF_SUBSCRIPTION_MODE=static`），以及校验通过后自动注入邮件顶部的全口径 Token 与耗时统计栏（`usage_banner.py`）。
  3. 修复 Yahoo Finance `range=5d` 误用 5 日前 `chartPreviousClose` 导致单日涨跌幅失真及玉米期货 `ZC=F` 单位误作“美元/蒲式耳”的问题（改为 `range=1d` + 多日收盘防御取倒数第二日 + “美分/蒲式耳”）。
  4. 修复 `editorial_context.py` 未把最近已发邮件中的“历史上的今天”送入去重上下文的问题；修复 `validate_brief.py` 晚间版硬编码 `hour == "17"` 与 `>= 17` 不一致的问题；新增裸首页链接上限拦截（`bare_homepage_links_excessive`）并强化提示词直链复用规则；默认 systemd 模板调整为 `05:45`/`17:45` 预检、`06:00`/`18:00` 生成。
  5. 新增 `AGENTS.md` 与 `.agents/skills/daily-brief-deploy/SKILL.md`，让任意 AI 助手读取后可根据用户手头 CLI/API 自动选型部署；同步更新 `README.md`、`README.en.md`、`docs/deployment.md`、`docs/model-design.md` 及隐私扫描黑名单。
- 验证：新增多后端（agy / claude / openai_compat）、静态预检、顶部 Token 统计栏、Yahoo 1 日昨收与玉米单位、历史去重、18:00 晚间版和裸首页拦截回归测试；通过 `compileall`、完整 `unittest`、`bash -n scripts/*.sh` 与 `python tools/privacy_scan.py`。

## 2026-08-31 · feat: move daily brief to 05:00 and 17:00 China time

- 提交：`9d63744`
- 栏目/模块：每日邮报调度、编辑上下文、历史板块质量闸门、订阅回复、部署文档
- 更新：将 Asia/Shanghai 下的两次日报生成时间调整为 05:00 和 17:00，订阅预检调整为 04:45 和 16:45；同步早间/晚间版市场状态、历史上的今天规则、去重上下文、订阅成功提示、systemd 模板及使用文档。
- 验证：本地 67 个 Python 回归测试、compileall、Bash 语法和隐私扫描通过；生产 VPS 已完成备份、精确原子替换、systemd 日历/单位校验、timer 重载、下一次调度和代码语法/版次行为检查；未手动补发邮件，真实收件结果仍待下一次自动运行验收。

## 2026-08-28 · fix: make fact-check section conditional and retain Codex diagnostics

- 提交：`f9b610c`
- 栏目/模块：事实核查质量闸门、日报 runner、Codex 生成失败诊断
- 更新：事实核查在当天没有合适候选时允许省略，但不放宽其他栏目、来源多样性、财报官方链接或 SMTP 发送闸门；Codex 非零退出与空最终输出分别记录退出状态、stderr 和 JSON 事件诊断，并继续 fail-closed，不向收件人发送未通过校验的邮件。
- 验证：新增事实核查可省略、空输出重试与非零退出诊断回归测试；完整测试和 Bash 语法检查通过。生产下一次原定任务的真实发送结果仍需单独验收，未手动补发昨晚邮件。

## 2026-08-22 · fix: allow weekend briefs without market sections

- 提交：`fix: allow weekend briefs without market sections`（提交前记录）
- 栏目/模块：周末版质量闸门、市场总览、国际期货与大宗商品、股票与指数、下一次财报
- 更新：移除 Bash 中重复且无上下文的 generated_quality_gate 业务检查，改为轻量输出预检并统一交给 validator；按 Asia/Shanghai 周六、周日省略并禁止市场/期货/股票/财报板块，跳过周末财报链接校验；补齐 23:00 版历史板块规则，并把财报链接校验限定在“股票与指数”板块，避免普通新闻“官方公告”链接被误判为财报。
- 验证：新增周末允许省略、拒绝市场板块、跳过财报链接和 23:00 版规则的回归测试；生产真实邮件发送将在下一次自动定时运行观察，不手动补发。

## 2026-08-21 · docs: design commodity and earnings sections

- 提交：`c57fcab`
- 栏目/模块：国际期货与大宗商品、股票与指数、下一次财报、02513.HK 身份核验
- 更新：记录六个期货合约、财报日期与当日官方链接闸门、周末省略规则，以及公开仓库与 Lightsail 生产边界。
- 验证：设计文档完成自检；生产地址、收件人和运行时秘密未进入公开文件。

## 2026-08-21 · docs: add commodity and earnings implementation plan

- 提交：`29b7624`
- 栏目/模块：采集器、财报日历、日报 prompt、来源策略、validator、Lightsail 部署、GitHub Draft PR
- 更新：将实现拆为 registry、结构化日期、官方链接、质量闸门、本地回归、备份回滚、真实邮件验收和公开仓库发布任务。
- 验证：通过 `git diff --check`、占位符扫描和公开性扫描。

## 2026-08-21 · feat: add commodity and earnings support

- 提交：随本功能实现提交
- 栏目/模块：国际期货与大宗商品、股票与指数、下一次财报、02513.HK、采集健康、日报验证
- 更新：新增六个 Yahoo 期货 registry、期货分组与单位字段、下一次财报结构化记录、Nasdaq 日期适配、SEC 当日一手公告闸门、过期链接拒绝规则；更新 source bundle、prompt、来源策略和工作日 validator；`02513.HK` registry 保留 HKEX 官方更名公告链接。
- 验证：提交前运行完整 Python 测试、编译检查、Bash 语法检查和隐私扫描；真实供应商可用性与 Lightsail 结果在部署记录中单独复核。
