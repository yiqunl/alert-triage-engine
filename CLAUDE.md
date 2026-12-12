# CLAUDE.md — AlertTriage（alert-triage-engine）

给 Claude Code 的项目工作指南。本文件是定稿：核心设计规则改动前先讨论，不要自行推翻。

## 语言约定

- **开发阶段**：本文件、代码注释、docstring、`docs/` 下的文档用中文，方便 Colin 逐模块复核和讲解。
- **一开始就用英文**：代码标识符（变量、函数、类、模块名）、日志信息、API 字段、commit message。
  commit 历史不能改写，所以 commit message 不存在事后翻译。
- **`README.md` 和 `AI_WORKFLOW.md` 从第一版起就直接写英文**，不走翻译流程。
- **收尾阶段（周五）只翻译对外的部分**：公开 API 的 docstring，以及 `docs/` 里评审会看的文档。
  内部注释和 `docs/design-journal.md` 可以保留中文——journal 是工作笔记，不必为了翻译
  挤占验证和 demo 彩排时间。翻译单独提交一个 commit。

## 编码前思考

- 如果不确定，询问并要求澄清
- 当存在歧义时，不要默默选择，多询问
- 如果后续发现存在更简单的方法，说出来
- 对于多步骤任务，请提出简要计划和验证

## 简洁优先

编写新代码时：
- 不要添加要求之外的功能
- 不要为一次性代码创建抽象
- 不要添加未要求的“灵活性”或“可配置性”
- 不要为不可能发生的场景做错误处理

边界说明：
- 核心设计规则里明确要求的抽象和可配置项（repository 层、规则文件）
  属于"要求之内"，不能以简洁为由省略。
- 系统边界（接入 API、规则文件加载）要校验外部输入；内部模块之间互相信任，不重复校验。

改动代码时：
- 删除因你的新增改动而变得无用的导入/变量/函数

## 项目是什么

面向 SRE on-call 的告警降噪与事件关联引擎。接入合成的告警流，按指纹去重，
在滑动时间窗口内做关联，把告警聚合成事件（带时间线和 RCA 草稿），并模拟通知路由。

**边界：本服务只接收告警，不接收指标或健康信号**（Colin 的决定）。需要在指标上计算的东西
（SLO 燃烧率、心跳）由上游（如 Prometheus）完成，算出的结果以告警的形式送进来。
理由：职责单一（降噪引擎不演变成时序数据库）；指标量随流量增长、告警量随故障增长，
二者不该压在同一个接入层上；燃烧率只在指标所在的地方算一次。

数据流：

```
generators（风暴 / 抖动 / 慢燃 / 级联）
  -> ingest API（校验、幂等）
  -> fingerprint（标签规范化、去重）
  -> correlate（滑动窗口、根因规则、flapping 抑制、背压、二级关联简化版）
  -> incidents（生命周期、时间线、RCA 草稿）
  -> notify（按级别 + 团队归属路由，输出到日志/文件）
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
  correlate/     滑动窗口关联、根因规则、flapping 抑制、背压、二级关联
  incidents/     事件状态机、时间线、RCA 草稿
  notify/        路由模拟（级别 + 团队归属，只到团队、不到个人）
  generators/    场景生成器：storm、flapping、slow-burn、cascade
  storage/       repository 层：SQLite 连接、建表、所有 SQL（根目录第 11 条）
  api/, cli/     查询事件、手动 ack、跑场景
  clock.py       可注入时钟（见下文"时间"）
tests/
  unit/          纯逻辑：规范化、窗口边界、抑制规则
  integration/   生成器 -> 接入 -> 关联 -> 事件 全链路
  scenario/      风暴只产出 1 个事件；flapping 被抑制；慢燃的燃烧率告警正确归并、升级；级联故障
docs/
  design-journal.md   设计决策与 trade-off，边做边记
```

## 核心设计规则（改动前先讨论）

0. **内部告警模型** = Prometheus 单条告警结构（`status`、`labels`、`annotations`、
   `startsAt`、`endsAt`）+ 接入元数据（`source`、`label_hash`、`received_at`、
   `delivery_count`、`quality_flags`、`source_ref`）。元数据不放进 `labels`。`generic` 格式在接入时
   转换成这个结构。
1. **指纹**（关联用，回答"是不是同一类问题"）= hash(选定的 labels)。选哪些 labels 由服务端
   规则文件按 scope 配置（`include_labels` / `exclude_labels`），团队可提需求调粗或调细；
   默认规则去掉高基数标签（instance、pod、IP、request id），它们只保留在告警明细里。
   指纹管归类，明细管定位。
2. **幂等**（接入用，回答"是不是同一次投递"）：接入是 at-least-once。
   幂等键 = `(source, label_hash, startsAt, status)`，其中 `label_hash` 由服务端对
   **全部** labels（排序后）计算，不可配置，也不使用发送方提供的 ID 或 fingerprint。
   用 UNIQUE 索引兜底。重复投递只更新 `delivery_count` 和最后收到时间，不交给下游。
   `label_hash` 和关联指纹是两个东西，命名不能混用。
3. **关联**：以规则为主（可解释、可测试），时间窗口为辅。滑动窗口；静默期满后关闭事件。
4. **二级关联（级联）简化版是必做项，不是可选项**：用静态依赖图（如 gateway -> app -> db）
   把下游事件挂到上游父事件下，根因取组内最上游服务，父事件只 page 一次、子事件 owner
   收低级别通知。**不做 re-root**：更上游的告警后到时，只在时间线记一条"疑似更上游根因
   待确认"，不换根。理由：级联场景是本项目最严苛的测试场景，也是 demo 的核心一幕，
   砍掉它 demo 主线就不完整。
   **退路**：周四晚上如果一级关联还不稳定，二级关联先只做"按依赖图挂父子 + 根因取最上游"，
   通知分级挪到周五。
5. **抑制绝不能静默吞掉真故障**：每条抑制规则都有过期时间和上限；被抑制的计数始终可见；
   超过上限就升级提醒。
6. **燃烧率在上游计算，本服务只归并燃烧率告警**（按上面的边界，Colin 的决定）。
   多窗口、燃烧率阈值、最小样本门槛都配置在上游的告警规则里（默认 1h 快燃 -> page，
   6h 慢燃 -> ticket，样本不够绝不触发），`docs/` 里给出示例规则和原理。
   本服务负责：同一个 SLO 不同窗口的燃烧率告警归入同一个事件（指纹去掉窗口标签）；
   `page` / `ticket` 映射到事件严重度；作为用户可感知的症状，按依赖图挂到级联的根因下。
7. **事件状态只有 `open -> ack -> resolved`**，没有其他状态（没有 `recovering`，也没有
   单独的 `reopened` 状态）。`resolved` 之后同一指纹在重开窗口内再次触发，事件回到 `open`，
   时间线记一条 "reopened"；超过重开窗口则新建事件。父事件的关闭同理：根因事件 `resolved`
   且子事件全部 `resolved` 或静默超时后关闭，不引入额外状态。
8. **开事件与阻尼**：分成四条机制，分别对应不同的噪音来源。
   - **8a 默认立即开事件**：没有配置规则的告警，第一条 firing 就开事件，不延迟任何真故障。
   - **8b 聚合阈值**（按规则配置，只对指定告警生效）：单发不重要、多发才重要的告警
     （如单节点 CPU > 70%）先待定；同一指纹**同时 firing 的不同成员**（不同来源或 `label_hash`）
     达到阈值才开事件，并按成员数升级严重度；单个成员持续超过 `hold_minutes` 也开
     （按告警本身级别，走工单不 page）。阈值即第 5 条的上限，`hold_minutes` 即过期时间。
     恢复了、最终没开事件的告警记为"抑制"。不设计数窗口：告警是状态（第 10 条），
     数的是"现在仍在 firing 的成员"，窗口只会把仍在故障中的成员排除掉。
   - **8c 恢复确认**：事件里的告警全部 resolved 后，静默满 X 分钟才置为 resolved；
     静默期内再次 firing，事件保持 open，时间线记 flap，不重新通知。
   - **8d Flapping 标记**：同一条告警（同一 `label_hash`）N 分钟内 firing M 次，事件标记为
     flapping，之后的反复只记时间线、不通知；持续抖动超过过期时间则再提醒一次。
   8c、8d 抑制的是**通知**，告警本身仍归入事件。
9. **背压**：风暴时按指纹聚合（进程内队列 + 每个指纹一个计数器）。重复告警只加计数，
   不逐条走完整关联。牺牲明细的实时性，保住接入可用性。
10. **时间语义：告警是状态，不是事件。** 一条 firing 告警从 `startsAt` 起持续活跃，直到
    收到 resolved；`startsAt` 是一小时前很正常（长时间故障、重复发送、批量延迟）。
    关联判断"现在是否活跃"，基于处理时间（`received_at`）；`startsAt`/`endsAt` 只用于
    时间线排序和根因判断。告警不设迟到上限，只对未来的时间戳标 `clock_suspect`。
11. **存储**：有意选 SQLite（零配置、可复现），开 WAL 模式。所有 SQL 都在 repository 层里，
    其他地方不写 SQL，换 Postgres 只动这一层。生产化路径（Postgres + 时间分区）作为局限
    写进文档，不实现。
12. **规范化，宽进严标**：接入层把不同来源的格式（字段名、P1–P4 与 critical/warning 等
    级别体系、时间格式）统一成内部 schema。能解析的告警都接收，并打上质量标记（如时间戳
    在未来时标 `clock_suspect`）。只有核心字段（service、指纹原料）缺失才拒绝，且每次
    拒绝都计数。
13. **规则**：每条关联/抑制规则都有 `id`、`version`、`priority` 和显式的 `scope`
    （默认只作用于单个 service；全局规则必须显式标记）。事件记录命中的规则 id + 版本。
    规则变更不改写已生成的事件。
14. **人工操作优先**：手动 ack / 拆分 / 重开会给事件设 `manual_lock`；自动逻辑可以往
    被锁的事件追加告警，但不能改变它的归属和状态。手动重开 = 事件从 `resolved` 回到
    `open`，时间线记"手动重开"，不引入新状态。
15. **自监控**：内部计数器（接入速率、队列深度、关联延迟、被抑制数、拒绝数）和
    `/health` 端点。
16. **守恒不变量**：任意时刻，

    ```
    接收数 = 拒绝 + 重复投递 + 抑制 + 归入事件 + 待定（队列中 / 聚合中）
    ```

    每条告警在任意时刻只属于其中一类，一条不能凭空消失。场景测试在中途和结束时都要断言
    这条不变量；场景结束且时钟推进过所有窗口后，"待定"必须为 0。这是"不丢告警"的硬证据。

## 范围（三天）

**完整做**：指纹、幂等、抑制保险、背压、可注入时钟、repository 层、
守恒不变量断言。

**做简化版**：规范化（两种来源格式 + `clock_suspect`）、规则的 priority/version/scope
字段（不做规则管理界面）、计数器 + `/health`、`manual_lock` + 拆分 + 手动重开（不做合并）、
场景录制与回放（热更新只做"重新加载规则文件"）、二级关联（静态依赖图挂父子事件、
根因取最上游、不做 re-root，见核心设计规则第 4 条）、燃烧率告警的接收与归并（第 6 条）。

**只写文档，不实现**：燃烧率的计算（上游示例规则：多窗口、短窗口确认、最小样本门槛）；
Dead man's switch（讲清心跳必须由外部监测，不能自己报自己的死）；
生产化扩缩路径（接入层无状态可扩、关联层按指纹分片、SQLite 换 Postgres 的三条红线）。

**不做**：Kubernetes/自动扩缩容的实现、Kafka/Redis、规则管理界面、re-root。

## 时间

所有依赖时间的代码都接收一个 `Clock`（可注入）。领域代码里禁止直接调用
`datetime.now()` / `time.time()`。测试用假时钟并显式推进——测试里禁止 `sleep()`。
场景测试必须确定性复现，毫秒级跑完。

## 工作方式

- 一次只做一个小任务。写代码前先说清输入、输出和边界情况。不要一步写完整个模块。
- 每段新逻辑都在同一次改动里带上测试。
- 必须测试的边界：空窗口、单条告警、指纹冲突、样本为 0、窗口边界、乱序到达、`startsAt` 很久以前的告警。
- **复核点（硬性）**：每个增量完成、`pytest` 全绿后，先停下来向 Colin 汇报 diff 摘要
  （改了什么、为什么、测试结果），等 Colin 确认后再 commit。不要连续跑完多个增量才汇报。
  汇报时附上拟定的 commit message；Colin 可以修改，按 Colin 确认的版本提交。
- 代码要能讲清楚：Colin 要能在面试中逐个模块讲解。宁可写清楚，不要写巧妙；
  讲不清的复杂度就砍掉。
- 发现之前的设计有错就直说，并给出替代方案，不要悄悄绕过去。
- 重要的决策和 trade-off 记到 `docs/design-journal.md`。

**每个模块的完成标准**：能跑、`pytest` 全绿、边界用例在列、README 里对应段落已更新、
design-journal 里记了一条"这个模块最大的取舍是什么"。四项缺一不算完成。

## 分支流程

- **所有新功能先从最新的 `main` 拉分支再开发，不直接在 `main` 上写代码。**
- **粒度按模块开分支**，不要一个小增量开一个分支——三天项目经不起频繁合并的开销。
  一个模块一个分支，分支内小步 commit。
- 分支命名：`feat/<模块或功能>`（如 `feat/ingest-idempotency`）、`fix/<问题>`、
  `test/<内容>`、`docs/<内容>`。一个分支只做一个功能。
- 功能完成、`pytest` 全绿、且 Colin 已复核后再合回 `main`。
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
pip install -c constraints.txt -e ".[dev]"   # 安装（版本按 constraints.txt 锁定）
pytest                      # 全部测试
pytest tests/unit           # 快速单元测试
docker compose up --build -d  # 启动服务（数据在命名卷 alert-triage-data）
docker compose run --rm alert-triage pytest   # 在容器里跑测试
python -m alert_triage.generators list                  # 场景列表
python -m alert_triage.generators report <场景>          # 进程内回放并打印事件时间线
python -m alert_triage.generators send <场景> --to URL --speed 20   # 发给正在跑的服务
```

（命令落地后同步更新这一节。）
