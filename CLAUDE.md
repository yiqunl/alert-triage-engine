# CLAUDE.md — AlertTriage（alert-triage-engine）

给 Claude Code 的项目工作指南。

## 语言约定（开发阶段）

- **本文件、代码注释、docstring、`docs/` 下的文档：用中文。**
- **代码标识符（变量、函数、类、模块名）、日志信息、API 字段、commit message：用英文。**
- 收尾阶段（周五）统一把注释、docstring、文档翻译成英文，单独提交一个 commit。
  commit message 一开始就用英文，因为历史提交不能改写。

## 项目是什么

面向 SRE on-call 的告警降噪与事件关联引擎。接入合成的告警/指标流，按指纹去重，
在滑动时间窗口内做关联，计算 SLO 燃烧率，把告警聚合成事件（带时间线和 RCA 草稿），
并模拟通知路由。

数据流：

```
generators（风暴 / 抖动 / 慢燃）
  -> ingest API（校验、幂等）
  -> fingerprint（标签规范化、去重）
  -> correlate（滑动窗口、根因规则、flapping 抑制、背压）
  -> incidents（生命周期、时间线、RCA 草稿）
  -> burnrate（多窗口 SLO 告警）
  -> notify（按级别 + 值班表路由，输出到日志/文件）
```

所有数据都是合成的。不得加入真实生产数据、真实 IP、凭据，或任何前雇主的材料。

## 技术栈

- Python 3.12、FastAPI、SQLite（标准库 `sqlite3`）、pytest
- Docker Compose 一键启动
- 依赖尽量少；新增任何依赖都要在 commit message 里说明理由。

## 目录结构

```
src/alert_triage/
  ingest/        FastAPI 接入、校验、幂等、落库
  fingerprint/   指纹生成、标签规范化、去重存储
  correlate/     滑动窗口关联、根因规则、flapping 抑制、背压
  burnrate/      多窗口 SLO 燃烧率（默认 1h 快燃 / 6h 慢燃）、最小样本门槛
  incidents/     事件状态机、时间线、RCA 草稿
  notify/        路由模拟（级别 + 值班表）
  generators/    场景生成器：storm、flapping、slow-burn
  api/, cli/     查询事件、手动 ack、跑场景
  clock.py       可注入时钟（见下文"时间"）
tests/
  unit/          纯逻辑：规范化、窗口边界、燃烧率数学、抑制规则
  integration/   生成器 -> 接入 -> 关联 -> 事件 全链路
  scenario/      风暴只产出 1 个事件；flapping 被抑制；慢燃触发燃烧率告警；级联故障
docs/
  design-journal.md   设计决策与 trade-off，边做边记
```

## 核心设计规则（改动前先讨论）

1. **指纹** = hash(service + metric + 规范化后的标签)。高基数标签（instance、pod、
   IP、request id）不进指纹，只保留在告警明细里。指纹管归类，明细管定位。
2. **幂等**：接入是 at-least-once。幂等键 = 指纹 + 来源事件 ID，用 UNIQUE 索引兜底。
   重复投递只更新计数和最后出现时间。
3. **关联**：以规则为主（可解释、可测试），时间窗口为辅。滑动窗口；静默期满后关闭事件。
4. **抑制绝不能静默吞掉真故障**：每条抑制规则都有过期时间和上限；被抑制的计数始终可见；
   超过上限就升级提醒。
5. **燃烧率**：窗口可配置，不写死。每个 SLO 声明一个窗口列表
   `(窗口长度, 燃烧率阈值, 告警级别)`。默认只有两项：1h 快燃 -> page，6h 慢燃 -> ticket。
   每个窗口都有最小样本门槛，样本不够绝不触发。
6. **事件状态只有 `open -> ack -> resolved`。** 没有其他状态（没有 `recovering`，
   也没有单独的 `reopened` 状态）。`resolved` 之后同一指纹在重开窗口内再次触发，
   事件回到 `open`，时间线记一条 "reopened"；超过重开窗口则新建事件。
   **Flapping 阻尼**：N 分钟内触发 M 次才正式开事件；静默满 X 分钟才确认恢复。
7. **背压**：风暴时按指纹聚合（进程内队列 + 每个指纹一个计数器）。重复告警只加计数，
   不逐条走完整关联。牺牲明细的实时性，保住接入可用性。
8. **时间语义**：用事件时间，设迟到上限（如 5 分钟）；超限的告警打标记，不静默丢弃。
9. **存储**：有意选 SQLite（零配置、可复现），开 WAL 模式。所有 SQL 都在 repository
   层里，其他地方不写 SQL，换 Postgres 只动这一层。生产化路径（Postgres + 时间分区）
   作为局限写进文档，不实现。
10. **规范化，宽进严标**：接入层把不同来源的格式（字段名、P1–P4 与
    critical/warning 等级别体系、时间格式）统一成内部 schema。能解析的告警都接收，
    并打上质量标记（如时间戳在未来时标 `clock_suspect`）。只有核心字段（service、
    指纹原料）缺失才拒绝，且每次拒绝都计数。
11. **规则**：每条关联/抑制规则都有 `id`、`version`、`priority` 和显式的 `scope`
    （默认只作用于单个 service；全局规则必须显式标记）。事件记录命中的规则 id + 版本。
    规则变更不改写已生成的事件。
12. **人工操作优先**：手动 ack/拆分会给事件设 `manual_lock`；自动逻辑可以往被锁的事件
    追加告警，但不能改变它的归属和状态。
13. **自监控**：内部计数器（接入速率、队列深度、关联延迟、被抑制数、拒绝数）和
    `/health` 端点。

## 范围（三天）

完整做：指纹、幂等、抑制保险、带样本门槛的燃烧率、背压、可注入时钟、repository 层。

做简化版：规范化（两种来源格式 + `clock_suspect`）、规则的 priority/version/scope
字段（不做规则管理界面）、计数器 + `/health`、`manual_lock` + 拆分（不做合并）、
场景录制与回放（热更新只做"重新加载规则文件"）。

周五有余力再做，否则只写文档：二级（跨服务）关联——按静态依赖图挂父子事件，
根因 = 最上游的服务；不做 re-root。Dead man's switch 只写文档，不实现。

不做：Kubernetes/自动扩缩容、Kafka/Redis、规则管理界面。

## 时间

所有依赖时间的代码都接收一个 `Clock`（可注入）。领域代码里禁止直接调用
`datetime.now()` / `time.time()`。测试用假时钟并显式推进——测试里禁止 `sleep()`。
场景测试必须确定性复现，毫秒级跑完。

## 工作方式

- 一次只做一个小任务。写代码前先说清输入、输出和边界情况。不要一步写完整个模块。
- 每段新逻辑都在同一次改动里带上测试。
- 必须测试的边界：空窗口、单条告警、指纹冲突、样本为 0、窗口边界、迟到事件。
- 代码要能讲清楚：Colin 要能在面试中逐个模块讲解。宁可写清楚，不要写巧妙；
  讲不清的复杂度就砍掉。
- 重要的决策和 trade-off 记到 `docs/design-journal.md`。

## 分支流程

- **所有新功能先从最新的 `main` 拉分支再开发，不直接在 `main` 上写代码。**
- 分支命名：`feat/<模块或功能>`（如 `feat/ingest-idempotency`）、`fix/<问题>`、
  `test/<内容>`、`docs/<内容>`。一个分支只做一个功能。
- 分支上照样小步 commit；功能完成、`pytest` 全绿后再合回 `main`。
- 合并用 `git merge --no-ff`（或 GitHub PR 选 "Create a merge commit"），
  **禁止 squash merge 和 rebase merge**，保留分支上的每个 commit。
- 合并后推送 `main`，删除已合并的分支。

## 数据库文件

- **SQLite 数据库文件（`*.db`、`*.sqlite3`）不提交到 git**，`.gitignore` 已忽略。
  它是运行时生成的数据，会随每次运行变化，提交后只会产生无意义的二进制 diff。
- 提交的是"怎么生成它"：建表语句放在 repository 层的 schema 代码里，服务启动时
  自动建表；演示数据由 `generators/` 的场景生成器产生。
- 测试一律用临时库或 `:memory:`，不依赖任何已有的 `.db` 文件。

## Commit 规范

- commit 小而频繁，每个只做一件事；信息真实、具体，用英文。
- 发现 AI 生成的代码有误并修复时，单独提交：
  `fix(<module>): AI-generated X was wrong, changed to Y because Z`。
- 禁止 squash、rebase、amend 已推送的 commit、force-push。历史必须呈现真实的开发过程。

## 常用命令

```
pip install -e ".[dev]"     # 安装
pytest                      # 全部测试
pytest tests/unit           # 快速单元测试
docker compose up           # 启动服务
```

（命令落地后同步更新这一节。）
