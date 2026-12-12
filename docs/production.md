# 生产化路径与已知局限

> **Summary (English).** The rest of this document is in Chinese. The service is deliberately a
> single process on SQLite; this document covers what a production deployment would change,
> without implementing it.
>
> 1. **Dead man's switch.** The engine cannot report its own death. An always-firing
>    `Watchdog` alert travels the whole pipeline and is routed to an external check-in
>    service, which pages through a separate channel when check-ins stop. `/health` is a
>    supplement, not a replacement. The check-in route is not implemented.
> 2. **Scaling path.** Ingest is stateless and scales horizontally, since idempotency is a
>    database constraint. Correlation is sharded by fingerprint, so each fingerprint has one
>    processor, and cascade linking becomes a separate serialized step. Storage moves to
>    Postgres with daily partitions of the `alerts` table and connection pools.
> 3. **Three red lines** when changing storage or adding replicas: idempotency stays a database
>    constraint (never check-then-insert); one processor per fingerprint at a time; every state
>    change commits in the same transaction as its record.
> 4. **Known limitations**, including: no authentication; notifications written to a log and a
>    file only, at most once; a symptom alert (an SLO burn) can be suggested as an upstream
>    root; no retention period.

这个项目有意做成单进程 + SQLite（根目录第 11 条）：零配置、可复现、场景测试毫秒级跑完。
本文写清楚三件"只写文档、不实现"的事：Dead man's switch、生产化扩缩路径、换 Postgres 时
不能破的红线；最后列出现在的已知局限。燃烧率的计算在 [slo-burn-rate.md](slo-burn-rate.md)。

## 1. Dead man's switch：自己不能报告自己的死

告警引擎本身也会挂：进程崩溃、事件循环卡死、数据库写不进去、通知发不出去。
这时候它**不能**给自己发告警——发告警的正是已经挂掉的那个东西。所以必须反过来：

- **引擎定期证明自己活着，由外部系统在"证明停止"时报警。** 沉默才是信号。
- **心跳要走完整条链路**，不能只证明进程在：
  1. 上游（Prometheus）配置一条永远 firing 的告警（社区惯例叫 `Watchdog`，表达式 `vector(1)`），
     和真实告警走同一个 Alertmanager、同一个接入地址。
  2. 本服务照常接入、指纹、关联、通知；通知路由里给它一条专门的规则：不 page 任何人，
     而是请求外部的心跳服务（例如 healthchecks.io 一类的"签到"接口）。
  3. 外部心跳服务在 N 分钟内没收到签到，就**通过另一条通道**叫人（不经过本服务，
     也最好不经过同一个 Alertmanager）。
- 这样一次签到同时证明了：上游在评估规则、Alertmanager 在发送、接入在落库、关联在跑、
  通知能发出去。任何一环断了，签到就停。
- `/health` 端点（第 15 条）是补充，不是替代：它能被负载均衡器、`docker compose` 的 healthcheck
  探测到，但只证明"能回答 HTTP"，证明不了"告警在流动"。队列积压（`oldest_queued_seconds`）、
  `errors` 上升这类"活着但不干活"的情况，要由外部监控抓取 `/health` 的数字来报警。

和燃烧率一样（[slo-burn-rate.md](slo-burn-rate.md)），心跳是健康信号，按本服务的边界
（只接收告警）由外部监测；本服务只需要把心跳告警当普通告警处理，并能路由到签到接口。
**本项目没有实现签到路由**（通知只输出到日志和文件）。

## 2. 扩缩路径

现在的结构：一个进程，接入和关联在同一个事件循环线程、共用一个 SQLite 连接
（见 design-journal"关联接进服务"）。实测单机写入约 35,000 条/秒（一个请求 100 条），
关联约 17,000–24,000 条/秒（`scripts/bench_*.py`），对单个团队的告警量绰绰有余。
瓶颈出现在要跑多个副本（高可用）或告警量再高一两个数量级时。按顺序：

### 2.1 接入层：无状态，可以水平扩展

接入做的事——校验、规范化、算 `label_hash`、落库——不依赖进程内的状态：

- `label_hash` 由服务端对全部 labels 计算（第 2 条），任何副本对同一条告警算出同一个幂等键；
- 幂等靠数据库的 UNIQUE 约束兜底，不靠内存；
- 规范化只依赖请求本身。

所以前面放一个负载均衡器、跑 N 个副本就行，前提是它们写同一个数据库（见 2.3）。
内存里的东西要改：接入速率（`IngestRate`）是每个进程各算各的，要汇总成全局的数需要
改成导出指标（例如 Prometheus counter）由监控系统求和。

### 2.2 关联层：按指纹分片

关联不能简单地多开几个：同一个指纹的告警如果被两个处理者同时处理，会开出两个事件。
做法是**按指纹分片**：

- `hash(fingerprint) mod N` 决定由哪个关联进程处理，每个指纹在任意时刻只有一个处理者，
  分片内仍是现在的"每个指纹一个计数器"的队列（第 9 条）。
- 队列本来就能从库里重建（`outcome` 为空 = 待定，重启时 `recover()` 重新入队），
  所以分片只需要按指纹过滤待定告警；分片进程挂了，接手的进程从库里恢复，不丢告警（第 16 条）。
- 分片数变化时要一次"停 -> 换分配 -> 恢复"的交接，或者用一致性哈希减少迁移。

**难点在跨指纹的那一步**：二级关联（第 4 条）要把一个指纹的事件挂到另一个指纹的事件下，
两个事件可能在不同分片。可行的做法是把"挂接"从分片里拿出来，变成一个单独的、按组串行的步骤
（新开事件后发一条"请求挂接"，由一个处理者或按组的根加行锁来做）。这一步的量远小于告警量
（只在开事件时发生），串行可以接受。

### 2.3 存储：SQLite 换 Postgres + 时间分区

所有 SQL 都在 `storage/` 里（第 11 条），换数据库只动这一层。要改的：

- **连接**：每个副本一个连接池，代替现在"整个进程一个连接"。
- **时间分区**：`alerts` 是唯一会无限增长的表（每次投递一行）。按 `received_at` 按天分区，
  保留期外的分区直接删掉（比逐行 DELETE 便宜得多）；事件和时间线小得多，按月分区或不分区。
- **守恒统计**：`/health` 现在每次扫一遍 `alerts` 表重新统计（演示规模够用）。
  生产上改成增量计数器：在同一事务里随状态变化加减。
- **持久化**：现在 SQLite 用 `synchronous=NORMAL`（整机断电可能丢最近一小段已提交的数据，
  见 design-journal）。Postgres 用默认的同步提交，并配主从复制。

### 2.4 换数据库的三条红线

换存储、加副本时，下面三条一旦破了，"不丢告警、不重复开事件"就不成立了。
（根目录 CLAUDE.md 只说要写"三条红线"，没有列出内容；下面三条由 AI 整理，Colin 复核确认（2026-12-11）。）

1. **幂等必须是数据库约束，不能变成"先查再插"。** UNIQUE `(source, label_hash, starts_at, status)`
   + `ON CONFLICT` 更新 `delivery_count`。多个接入副本并发时，"先查有没有、没有再插"一定会有
   两个副本同时查到"没有"，同一次投递被算两次。
2. **同一个指纹任意时刻只有一个处理者。** 靠分片（2.2）或行锁（`SELECT ... FOR UPDATE`）保证，
   不能靠"大概率不会同时到"。破了的后果是同一个故障开出两个事件，抑制和通知全乱。
3. **状态变化和它的记录在同一个事务里。** 告警的 `outcome` 和它归入的事件、时间线一起提交；
   通知记录和通知游标一起提交。守恒不变量（第 16 条）和"通知不重复、不漏"都建立在这一条上；
   拆成两个事务，崩溃在中间时就会有告警"凭空消失"或通知被重复决定。

## 3. 已知局限

| 局限 | 现在怎么样 | 生产上要怎么做 |
|---|---|---|
| 没有鉴权 | 所有接口（接入、人工操作、规则重新加载、演示的清空数据）谁都能调 | 接入用来源各自的 token；人工操作接 SSO，操作人取登录身份而不是请求体里的 `actor` |
| 通知只输出到日志和文件 | 没有对接 PagerDuty、Slack 等；输出在事务提交之后写，提交后、写出前崩溃，这条通知有记录但没发出（最多一次） | 通知表当作 outbox：记录发送状态，由投递进程重试到成功（至少一次），接收端按通知 id 去重 |
| 疑似根因按服务判断 | 依赖图只认 service，分不出症状告警和原因告警：cascade-storm 里燃烧率告警（症状）也被提示为 gateway 的疑似根因 | 给告警加"症状"标记（例如燃烧率告警），不参与疑似根因提示；这是关联规则的改动，需要先讨论 |
| 不换根（re-root） | 根因后到时只记"疑似更上游根因"，由人挂接；先开的事件各 page 一次 | 有意不做（第 4 条）：自动换根会在故障中途改变归属和通知对象，可解释性差 |
| 依赖图是静态文件 | 手工维护 `rules/dependencies.toml`，改了要重新加载 | 从服务目录或链路追踪自动生成，人工审核后发布 |
| 单进程、内存计数 | 接入速率、错误计数重启后归零（告警和事件都在库里，不丢） | 导出成 Prometheus 指标 |
| 没有保留期 | `alerts` 表一直增长 | 按天分区 + 保留期（2.3） |
| 规则重新加载只作用于当前进程 | 多副本时要逐个调用 | 规则文件放到共享配置，副本监听变更；版本历史（第 13 条）已经能发现"同版本不同内容" |
| 接入格式只有两种 | Alertmanager webhook 和一种 generic 格式 | 每加一种来源写一个转换器，转成内部模型（第 0 条） |
| 演示页面 | 列表只取最新 100 个事件；没有登录 | 只用于演示 |
