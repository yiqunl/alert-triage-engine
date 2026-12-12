# AI 协作记录

> **Summary (English).** The rest of this log is in Chinese, the working language during
> development. It records two kinds of entries, each with the date, the context, what changed
> and where it landed (a commit or a rule):
>
> - **Colin's suggestions (34)**: input from me that changed the AI's plan or the project rules.
>   Examples: deduplication identity computed by the server from the labels rather than trusted
>   from the sender (7); suppression split into an aggregation threshold and flapping
>   detection (10); acked incidents are never closed automatically, so a person closes them
>   and writes the RCA (12); rule versions are immutable once used (14); the service receives
>   alerts only, and burn rates are computed upstream (25); notifications go to teams, not
>   individuals (28).
> - **AI errors (11)**: mistakes in AI-generated code, configuration or design, with how each was
>   found and fixed. Examples: deprecated CI action versions from the model's memory (1);
>   treating alerts like stream events with a "late" cut-off, although an alert is a state that
>   stays true (4); an SQLite connection created on the wrong thread (5); rule files with a BOM
>   failing to load (6); a design that promised "one transaction" the code could not deliver (7);
>   a query that became quadratic under a single-fingerprint storm, found by a scaled
>   benchmark (8); a test that failed only inside the Docker image (11).

记录开发过程中两类事情，作为"人如何主导、如何验证 AI"的证据：

- **Colin 的建议**：Colin 提出、改变了 AI 方案或项目规则的意见
- **AI 的错误**：AI 生成的代码、配置或方案中被发现的错误，以及怎么发现、怎么修正

每条记录：日期、背景、内容、结果（对应的 commit 或规则）。新记录追加在对应分类的末尾。

---

## Colin 的建议

### 1. 合并到 main 必须保留完整分支历史（2026-12-09）

- **背景**：AI 最初的流程是直接在 `main` 上提交。
- **建议**：所有新功能先拉分支再开发；合并用 `--no-ff`，禁止 squash merge 和 rebase merge。
  之后又细化为"按模块开分支，不按增量开"，避免三天里频繁合并的开销。
- **结果**：写入根目录 CLAUDE.md"分支流程"一节。

### 2. 每次提交前人工复核，commit message 由 Colin 确认（2026-12-09）

- **背景**：AI 原本写完就直接提交。
- **建议**：每个增量完成、测试通过后，AI 先汇报 diff 摘要和拟定的 commit message，
  Colin 可以修改，确认后才提交。
- **结果**：写入 CLAUDE.md"工作方式"中的硬性复核点。

### 3. 编码前思考与简洁优先（2026-12-09）

- **背景**：AI 遇到有歧义的需求时会自己选一种解释，例如自行决定了事件"重开"的处理方式，
  事后才告知。
- **建议**：不确定就问、有歧义不要默默选择、多步骤任务先给计划和验证方式；
  不加要求之外的功能、抽象、可配置性。
- **结果**：Colin 亲手写入 CLAUDE.md"编码前思考""简洁优先"两节；AI 补充了边界说明
  （核心规则要求的抽象不算违反；只在系统边界校验输入）。commit `39cba92`。

### 4. 评审机器是 Linux，要验证跨平台（2026-12-09）

- **背景**：开发机是 Windows，之前只在 Windows 上跑过测试。
- **建议**：确认项目能在 Linux 上跑起来。
- **结果**：增加 `.gitattributes` 强制 LF 换行；增加 GitHub Actions CI，每次推送都在
  全新的 Ubuntu 机器上从头安装并跑测试。commit `d26694f`、`1fe74d0`。

### 5. 时钟漂移导致时间戳倒退（2026-12-09）

- **背景**：AI 设计的 `FakeClock.advance` 禁止时间倒退。
- **建议**：Colin 指出，现实中各节点存在时钟漂移，不同节点发来的告警时间戳可能出现
  秒级倒退，问是否要考虑。
- **结果**：
  - 明确区分两种时间：事件时间（告警自带，允许乱序，由业务逻辑处理）与处理时间
    （引擎自己的时钟，保证单调）。
  - 这个问题暴露出 AI 方案的一个遗漏：`SystemClock` 读取的墙上时间在 NTP 往回校时时
    也会倒退。改为 `SystemClock` 保证单调不减（方案 A）。见下方"AI 的错误"第 2 条。
  - "乱序到达（时间戳秒级倒退）"加入必测边界；首次/最后出现时间必须用 `min`/`max`
    更新，不能直接覆盖。

### 6. 内部告警模型直接采用 Prometheus 格式（2026-12-09）

- **背景**：AI 最初设计了一个自定义的内部 `Alert` 结构，两种来源格式都转换成它。
- **建议**：Colin 提出舍弃自定义结构，直接用 Prometheus Alertmanager 的格式，
  `generic` 格式转换成 Prometheus 格式；这样能直接对接 Prometheus，labels 也更便于去重。
- **讨论**：AI 指出 webhook 外层（receiver、groupLabels 等）是"一次通知"的概念，
  拆成单条后没有意义；接入元数据也不能放进 labels，否则会破坏指纹。
- **结果**：内部模型 = Prometheus 单条告警结构 + 接入元数据。写入根目录 CLAUDE.md 第 0 条。

### 7. 判重身份由服务端根据内容计算，不信任发送方的 ID（2026-12-09）

- **背景**：AI 设计的判重键使用发送方提供的 `event_id`，并为"同一个 ID 但内容不同"
  准备了五种冲突处理方案。
- **建议**：Colin 认为发送方 ID 复用之类的 bug 不应由服务端处理，两种格式统一按
  Prometheus 的思路由 labels 算身份。
- **结果**：幂等键改为 `(source, label_hash, startsAt, status)`，`label_hash` 由服务端
  对全部 labels 计算。ID 由内容算出，"同一个 ID 但内容不同"从根本上不会发生，
  冲突处理整类问题消失。AI 补充：`label_hash` 必须与关联指纹分开命名（前者用全部
  labels，后者去掉高基数标签）。更新根目录 CLAUDE.md 第 2 条。

### 8. 团队可按需调整告警聚合粒度（2026-12-09）

- **背景**：Colin 提出让发送方在请求里指定用于判重的 labels。
- **讨论**：AI 指出放在判重层会把不同 pod 的真实告警当重复吞掉，下游看不到影响范围；
  且请求里的配置会随发送方升级而变化，Prometheus 也发不出这个字段。
  AI 先问清了 Colin 的真实场景：团队觉得告警太碎想合并，或需要更细粒度。
- **结果**：判重固定用全部 labels；可配置的是**关联指纹**用哪些 labels，放在服务端
  规则文件里，按 scope 配置、带版本号。团队提需求，改配置文件即可。更新根目录
  CLAUDE.md 第 1 条。

### 9. 指纹规则统一按 priority 选择，并支持按告警名细分（2026-12-09）

- **背景**：AI 的方案是"服务规则一律优先于全局规则，priority 只在同一层里比较"，
  并且每个服务最多一条规则。这样 priority 字段在服务层实际用不上。
- **建议**：Colin 提出简化为统一按 priority 选择，不区分层级，全局规则的 priority 最低；
  一个服务可以有多条规则，但只支持按 alertname 这一个维度细分。默认规则去掉 `host`，
  需要的服务在自己的规则里加回来。
- **结果**：选择逻辑只剩一条（取匹配规则中 priority 最大的），priority 字段真正有用；
  scope 收敛为三种形态，不会膨胀成通用匹配语言。AI 补充两项加载校验：全局规则的
  priority 必须低于所有服务规则；同一服务内 priority 不能重复，避免选择有歧义。
  写入 `src/alert_triage/fingerprint/CLAUDE.md`。

### 10. 把"阻尼"拆成聚合阈值和 flapping 两种机制（2026-12-10）

- **背景**：根目录第 8 条原文是"N 分钟内触发 M 次才正式开事件"。AI 指出它和"告警是状态"
  冲突：持续的真故障只会被 correlate 看到一次（重发在 ingest 被判为重复），照字面执行
  永远开不了事件。AI 的方案是加一个"持续 firing 满 P 分钟也开事件"的出口。
- **建议**：Colin 从 on-call 实际场景出发，指出要区分两种噪音：
  1. 单发不重要、多发才重要：单个节点 CPU > 70% 是 P4，但 10 个以上节点同时出现，
     就该聚合成一个 P3 甚至 P2 的事件。
  2. 同一故障反复出现又很快恢复，每次 `startsAt` 不同，会一直告警。
- **结果**：第 8 条改为四条机制：8a 默认第一条 firing 就开事件（不延迟真故障）；
  8b 聚合阈值，按同一指纹下不同成员的数量开事件并升级严重度；8c 恢复后静默满 X 分钟
  才确认；8d 同一告警反复 firing 标记 flapping。AI 补充：8b 的阈值和持续时间正好就是
  第 5 条要求的抑制"上限"和"过期时间"；8c、8d 抑制的是通知，告警仍归入事件。
  更新根目录 CLAUDE.md 第 8、16 条。

### 11. 用实测确认风暴承受能力，并追问内存队列的崩溃安全（2026-12-10）

- **背景**：AI 设计了"先落库、再入队、后台按指纹合并处理"的风暴处理方案。
- **建议**：Colin 追问了两点：风暴时数据库的写操作扛得住吗；队列放在内存里，服务垮了
  能否通过已落库的数据恢复队列。并要求之后对告警风暴做端到端压测来确认。
- **结果**：
  - AI 没有凭感觉回答，先写基准测试实测：每秒约 2,800 条（`synchronous=FULL`），
    改为 `NORMAL` 后约 19,000 条；风暴例子约 500 条/秒。改用 `NORMAL`，并新增可复现的
    `scripts/bench_ingest.py`。commit `2a406d0`。
  - 崩溃恢复成为 correlate 的明确设计原则："内存里只放能从数据库重建的东西"：
    待定告警按 `outcome` 为空重新入队；更新事件与写 `outcome` 同一事务；各种窗口从
    时间戳推算。并加入 correlate 的必测边界。
  - 讨论中 AI 主动说明：这个设计严格说是"合并降载 + 缓冲"，不是教科书意义的背压。
  - 端到端压测列为待办，记录在 design-journal 的"告警风暴"一节。

### 12. 被 ack 的事件不自动关闭，留给人工收尾和 RCA（2026-12-10）

- **背景**：根目录第 14 条规定人工 ack 会设 `manual_lock`，自动逻辑不能改变被锁事件的状态。
  AI 指出照字面执行，被 ack 的事件告警全部恢复后也不会自动关闭，建议改为"ack 不加锁"，
  像 PagerDuty、Opsgenie 那样自动恢复。
- **建议**：Colin 否决了 AI 的建议，保留第 14 条：被人接手的事件必须由人手动 resolve，
  告警恢复时给出提醒。理由是方便后续的人工 RCA 流程——自动关闭会让"有人确认收尾"
  这一步悄悄消失。
- **结果**：告警全部恢复并静默满 X 后，只在时间线记一条"待人工确认关闭"并提醒一次。
  AI 补充一个推论：被锁事件关闭后复发，不自动重开，而是新建事件并互相注明"复发自 / 复发为"，
  因为人已经确认关闭（可能写了 RCA）。写入 `src/alert_triage/incidents/CLAUDE.md`。

### 13. 事件严重度统一用 P1–P4，不认识的值按 P3（2026-12-10）

- **背景**：Alertmanager 的 `severity` 标签可以是任意值。AI 提议事件用
  info/warning/high/critical 四级，并额外定义 `page -> critical`、`error -> high` 等别名。
- **建议**：Colin 把事件严重度统一成 P1–P4（值班最常用的说法），只认 P1–P4 和
  Prometheus 常见的 critical/high/warning/info 四个词，不再额外定义别名；
  缺失或不认识的值一律按 P3。
- **结果**：`incidents/model.py` 的 `SEVERITY_ORDER` 改为 P4 -> P1，新增
  `normalize_severity()`；别名表从 AI 提议的更长列表缩到四项。不认识的值按 P3
  而不是 P4，理由是根目录第 5 条：宁可多提醒，不把真故障降成最低级。

### 14. 规则版本号一旦确定就不能改（2026-12-10）

- **背景**：事件记录命中的规则 `(id, version)`（根目录第 13 条），但加载规则时只校验文件本身，
  没人拦得住"改了规则内容却不升版本号"。这样两个事件都写着 `("default", 1)`，用的却是
  不同的规则，RCA 时查到的规则不可信。
- **建议**：Colin 在审增量计划时问：规则号是不是需要保证新建时只能递增、一旦确定就不能更改？
- **结果**：AI 给出两种做法：只和内存里的旧规则比（重启后失效），或把每个版本的内容存进库。
  Colin 选了后者：新增 `rule_versions` 表，同一版本内容不能变、版本号不能回退，
  启动和重新加载时都检查；RCA 时还能查到某个版本当时的内容。

### 15. 风暴时要尽快落库：追问索引开销，引出按请求批量提交（2026-12-10）

- **背景**：AI 在 1b 给 alerts 表一次加了三个索引，重跑基准后发现写入慢了约 35%，提议合并成
  一个联合索引、推迟按事件的索引。
- **建议**：Colin 先逐个追问"加了哪些索引、为什么要加"，然后提出：能不能把写索引延后，
  只求尽快落库，降低风暴时的风险。接着追问批处理对平时有没有影响——只有一条告警时是否要
  等凑满一批。
- **结果**：
  - 索引：只留一个 `(fingerprint, outcome)`，每个索引都对应一个真实的查询；按事件的索引推迟。
  - AI 说明 SQLite 无法延后维护索引，但借这个问题实测发现真正的开销在"每条告警一个事务"：
    改为一个请求一个事务，写入提高约 3 倍，索引的代价从约 30% 降到 6%–8%。
  - Colin 的第二个追问让设计说清楚了"批由发送方决定、我们不攒批、平时零额外延迟"，
    并明确排除了会丢数据的 group commit。数据和理由写进 design-journal。

### 16. 乱序到达的过时 firing 不开事件（2026-12-10）

- **背景**：resolved 先于同一次故障的 firing 到达（重试导致乱序）。如果照常开事件，之后不会再有
  resolved 来，事件会一直停在 open。AI 给了两个方案：照常开事件并把先到的 resolved 挂回来
  （8c 静默期满后自动关闭），或者不开事件、直接抑制，AI 推荐前者。
- **建议**：Colin 选了后者：故障已经结束，为它开事件只会制造噪音。
- **结果**：过时的 firing 记为抑制，原因 `already_resolved`；它没有凭空消失，在抑制计数里
  按原因可见（根目录第 5 条）。

### 17. 默认指纹去掉 severity（2026-12-10）

- **背景**：AI 写升级测试时发现默认指纹保留 `severity`，同一告警的 warning / critical 会开
  两个事件，于是把是否排除交给 Colin 决定（这改变的是所有团队的默认归类方式）。
- **建议**：Colin 决定排除 severity。
- **结果**：`rules/fingerprint.toml` 升到第 2 版；同一告警的不同级别进同一个事件，更严重的升级。

### 18. 8b 去掉计数窗口；关闭聚合用 `min_members = 0`；升级用阶梯（2026-12-10）

- **背景**：AI 细化 8b 时发现根目录 8b 的"窗口内的不同成员"与第 10 条"告警是状态"冲突：
  仍在 firing、但最近没有重发的成员会被窗口排除，反而吞掉真故障。AI 推荐去掉窗口；
  另外两个规则格式问题 AI 推荐"聚合参数只许写在服务规则里"和"阶梯"。
- **建议**：Colin 同意去掉窗口、选阶梯；但**没有采纳**"只许写在服务规则里"，改为全局规则写
  `min_members = 0` 表示不启用，保持"全局规则写全所有参数"的约定不破例。
- **结果**：根目录 8b 措辞修改；关联规则升到第 3 版（`min_members`、`hold_minutes`、`escalate`）。

### 19. 8d flapping 的三个取舍（2026-12-10）

- **背景**：AI 设计 8d 时给出三条推荐：取消加滞后（降到 1 次以下才取消）、只抑制通知不改状态机、
  `flap_threshold = 0` 表示不启用。
- **建议**：Colin 全部采纳。
- **结果**：关联规则升到第 4 版（`flap_window_minutes`、`flap_threshold`、`flap_expire_minutes`）。

### 20. 二级关联的四个取舍（2026-12-11）

- **背景**：AI 设计级联时指出根目录第 4 条"最上游"的方向有歧义，并给出四条推荐：
  按"A 依赖 B、根因取依赖链最底层"定义方向；挂接加 15 分钟时间窗；父事件等子事件全部关闭再关、
  不另设超时；依赖图复用规则文件的版本号保护和重新加载。
- **建议**：Colin 全部采纳。
- **结果**：拆成 6a（依赖图）和 6b（挂接与关闭）两个增量。

### 21. 关联接进服务的三个取舍（2026-12-11）

- **背景**：AI 给出增量 7 的四条推荐：后台循环和接入同线程；测试关掉循环；关联延迟用队列最老一项的
  等待时间；接入速率用 60 秒滑动窗口。
- **建议**：Colin 选定同线程、队列等待时间、60 秒窗口，并要求守恒直接放进 /health。
- **结果**：新增 `correlate/runner.py`、`ingest/rate.py`；/health 增加 correlate、ingest_rate、conservation。

### 22. 人工挂接和人工操作接口一起做（2026-12-11）

- **背景**：Colin 问是否支持人工挂接。AI 指出目前没有，而 6b 的"疑似更上游根因，待确认"缺一个确认的操作。
- **建议**：Colin 决定和 ack / 拆分 / 手动重开的接口一起做，不放进 correlate。
- **结果**：做法已约定（挂接整组、保持一层、加 `manual_lock`、两边记操作人），在 api 模块实现。

### 23. 场景生成器的四个取舍（2026-12-11）

- **背景**：AI 给出 generators 模块的四条推荐：场景测试在进程内走完整 HTTP 链路；
  现场只实时演示 storm 和 cascade，flapping 用报告展示，不做加速时钟；场景可导出成 JSONL 再回放；
  slow-burn 放到 burnrate 模块。
- **建议**：Colin 全部采纳。
- **结果**：拆成 G1（模型、回放、storm）、G2（flapping、cascade）、G3（JSONL、发送器、命令行）三个增量。

### 24. 场景文件和实时发送的四个取舍（2026-12-11）

- **背景**：AI 给出 G3 的四条推荐：`report` 用的 httpx 留在开发依赖；`--speed` 压缩场景时间、不压缩服务；
  场景文件存相对时间的场景本身；导出的文件不提交。
- **建议**：Colin 全部采纳。
- **结果**：没有新增运行依赖；flapping 用 `report` 展示，storm、cascade 用 `send` 实时演示。

### 25. 本服务只接收告警，燃烧率应在上游计算（2026-12-11）

- **背景**：AI 设计 burnrate 时，打算在引擎里接收请求计数（`POST /metrics`）、按 SLO 算燃烧率，
  并把"给没有 PromQL 的来源做中心评估"作为理由。
- **建议**：Colin 问燃烧率是不是应该在告警方（Prometheus）实现，并明确："我们的服务应该只接收
  alert，不接收好的信号。"
- **结果**：这成了项目的边界，写进根目录 CLAUDE.md。burnrate 不再作为代码模块，改为上游计算、
  本服务归并燃烧率告警（指纹第 3 版去掉窗口标签、page / ticket 映射、挂到级联根因下），
  上游规则只写文档。AI 没有先提出"该不该在这里算"这个问题，而是直接按原范围设计。

### 26. 加一个可交互的演示页面，放在 notify 之后（2026-12-11）

- **背景**：Colin 问能不能做一个前端页面，让用户手动体验场景，而不只是在后台跑测试。
- **建议**：采纳 AI 的方案（服务自带的静态页面：场景按钮、手动发单条告警、事件和守恒的实时面板），
  并决定排在 notify 之后，硬性内容优先。
- **结果**：计划在 `feat/demo-ui` 分支实现。

### 27. 通知的来源、策略、值班表（2026-12-11）

- **背景**：AI 给出 notify 的设计：读事件时间线当发件箱；一张逐条的路由策略表；按周轮换的值班表；
  拆成 N1、N2 两个增量。
- **建议**：Colin 四条全部采纳，包括策略表里的三处取舍：flapping 持续提醒按事件本身的级别、
  子事件只发 info、resolved 发 info 收尾。
- **结果**：N1 实现值班表和路由纯函数；N2 实现通知器和场景断言。

### 28. 通知只到团队，不做值班轮换（2026-12-11）

- **背景**：N1 按第 27 条实现了按周轮换的值班表（`rules/oncall.toml`：名单、起始时间、班长，
  通知到具体的人）。Colin 先问值班表要不要建表、是不是写死在程序里（答：是规则文件，版本记在库里），
  接着指出这是在做 PagerDuty 的活。
- **建议**："精简一下，不去做 PagerDuty 的活，只把分配做到组级别，比如 SRE 组，而不是个人。"
- **结果**：值班表换成团队归属 `rules/teams.toml`（团队 -> 服务 + 兜底团队），通知的收件人是团队；
  删掉了轮换逻辑和它的测试。和第 25 条一样，是在划清本服务的职责边界。

---

### 29. 人工操作时可以写 comment（2026-12-11）

- **背景**：AI 建议的下一步是补生产化文档和几个小项。
- **建议**：Colin 提出在 ack、关闭等人工操作时，操作人可以写一条 comment，显示在时间线里。
  AI 一开始把范围扩大成"系统条目也生成说明 + 单独写备注的接口 + 附进通知和 RCA 的单独一节"，
  Colin 收窄为：只在人工操作时、由操作者写。
- **结果**：五个人工操作（ack、resolve、reopen、split、link）都接受可选的 `comment`，
  记在这次操作的时间线条目里；演示页面加了输入框和时间线的 Comment 列。不改表结构。

### 30. 加上解除挂接，解除后发 ticket（2026-12-11）

- **背景**：A3 时 AI 推荐不做取消挂接（"挂错的代价只是少了几次升级 page"），Colin 当时采纳。
- **建议**：Colin 问有没有 unlink，决定要做；解除后通知它自己的团队，用 ticket 级别。
- **结果**：`POST /incidents/{id}/unlink`。补上之后，被误挂成症状的独立故障，升级不会再被一直按住
  （根目录第 5 条）——这一点 AI 在 A3 时没有想到，当时只算了"少几次 page"的代价。

### 31. 演示页面加上清空数据（2026-12-11）

- **背景**：D1 时 AI 推荐不做清空数据（没有鉴权的删除接口风险太大），从头演示用 `docker compose down -v`。
- **建议**：Colin 要在演示页面加一个 reset 按钮。
- **结果**：AI 先说明了和之前决定的冲突，提出用默认关闭的开关关住、只在 Compose 里打开、规则版本历史
  保留，Colin 按推荐采纳。演示时不用再切到终端重启容器。

### 32. 单独评论，不和操作绑定（2026-12-11）

- **背景**：第 29 条时 Colin 把范围收窄为"手动操作时可以加 comment"。
- **建议**：Colin 要求 comment 可以单独提交，加一个按钮；操作时带 comment 的用法保留。
- **结果**：`POST /incidents/{id}/comment` 和页面的 "Add comment" 按钮。AI 提出单独评论不加锁
  （否则一句留言就会停掉自动恢复），Colin 采纳。

### 33. 全链路风暴场景（2026-12-11）

- **建议**：Colin 要一个模拟最复杂情况的场景：底层数据集群出问题，然后全链路风暴，放在 cascade-reversed 后面。
- **结果**：`cascade-storm`（风暴 + 级联 + 根因后到 + 燃烧率 + 无关干扰）。AI 方案里的干扰项 search-api 其实在
  gateway 的依赖图上，写代码前发现，换成图外的 inventory-sync。跑出来发现燃烧率症状也会被提示为 gateway 的疑似根因，
  如实写进断言和 README，没有为了场景好看去改规则。

### 34. 场景接连运行时的重开（2026-12-11）

- **建议**：Colin 提出给每个场景换不同的组件名，这样接连运行多个场景时能看到不同的事件。
- **结果**：AI 说明了换名字的代价（依赖图和团队要加三条平行链、演示失去同一个系统的主线、掩盖第 7 条的重开），
  推荐保留名字、页面说明并指向 Reset；Colin 选了这个。

## AI 的错误

### 1. CI 使用了已弃用的 action 版本（2026-12-09）

- **错误**：AI 生成的 CI 配置使用 `actions/checkout@v4` 和 `actions/setup-python@v5`，
  这两个版本基于已弃用的 Node.js 20 运行时。版本号来自 AI 的训练记忆，没有核实。
- **发现方式**：CI 首次运行通过，但运行结果里出现 Node.js 20 弃用警告。
- **修正**：用 `gh` 查询两个 action 仓库的最新 release，并读取其 `action.yml` 确认使用
  `node24`，升级到 v7。CI 再次运行通过且警告消失。commit `fa76aa7`。
- **教训**：第三方依赖的版本号要现查，不能凭记忆写。

### 2. 时钟方案遗漏了系统时间倒退（2026-12-09）

- **错误**：AI 的时钟方案只保证了测试用的 `FakeClock` 不倒退，默认 `SystemClock`
  读取的 `datetime.now()` 一定单调，忽略了 NTP 往回校时会让墙上时间倒退，可能导致
  "静默了多久"等计算出现负数。
- **发现方式**：Colin 关于时钟漂移的提问（见"Colin 的建议"第 5 条）。
- **修正**：`SystemClock` 记住上一次返回的时间；系统时间比它早时返回上一次的值，
  保证引擎时间只增不减。

### 3. 接入请求格式无法对接真实的 Alertmanager（2026-12-09）

- **错误**：AI 设计的接入接口要求请求体外面包一层 `{source, source_format, payload}`。
  真实的 Prometheus Alertmanager 只会把原始 webhook JSON 原样 POST 到配置的 URL，
  不会包这一层，按原设计无法直接对接 Prometheus。
- **发现方式**：Colin 提出先单独做通 Prometheus 流程、不和 generic 混在一起；
  AI 在拆分实现步骤时意识到包装层与真实发送方不兼容。
- **修正**：按格式分接口（`/alerts/alertmanager`、`/alerts/generic`），来源放在 URL 的
  `source` 参数里，请求体保持发送方原样。Alertmanager 只需在 `webhook_configs` 里配置 URL。
- **教训**：设计接口时要先确认真实发送方能发什么，而不是假设对方会配合我们的格式。

### 4. 把流处理的"迟到上限"照搬到告警上（2026-12-09）

- **错误**：AI 按流处理的思路，给告警设了"迟到上限"：`startsAt` 早于"现在 - 5 分钟"
  就标记 `late`，并计划让关联窗口据此拒绝迟到的告警。
- **发现方式**：AI 先注意到 Alertmanager 的批量延迟（`group_interval` 默认 5 分钟）会造成
  大量误标；Colin 根据实际经验指出更根本的问题：现实中很多告警的 `startsAt` 在一小时以前，
  并认为 resolved 告警不应该按迟到处理。
- **根因**：Alertmanager 的告警是**状态**（"从 `startsAt` 起一直在 firing"），不是**事件**。
  持续一小时的故障、重复发送、批量延迟、服务重启后首次收到，`startsAt` 都会很早，
  但问题此刻仍然存在。按原设计，这些仍在发生的故障将无法与当前事件关联。
- **修正**：去掉 `late` 标记，只保留 `clock_suspect`（时间戳在未来）；区分"问题开始的时间"
  （`startsAt`，用于时间线和根因）与"我们知道的时间"（`received_at`，用于判断是否活跃）。
  重写根目录 CLAUDE.md 第 10 条。

### 5. SQLite 连接在错误的线程里创建（2026-12-10）

- **错误**：AI 在 `create_app()` 里直接打开 SQLite 连接。接口都是 `async def`，会在事件循环
  线程里执行，但调用 `create_app()` 的线程不一定是事件循环线程。SQLite 连接不能跨线程使用。
- **发现方式**：提交前跑集成测试，7 个接口测试全部返回 500；用测试客户端复现，异常是
  "SQLite objects created in a thread can only be used in that same thread"。
  用 uvicorn 直接启动时两者碰巧都在主线程，**真实运行可能不会暴露这个问题**，是测试抓到的。
- **修正**：改为在 FastAPI 的 lifespan 钩子里打开连接、存到 `app.state`；lifespan 与接口
  运行在同一个事件循环线程。修正后集成测试全部通过，并用真实 uvicorn 验证。
- **教训**：同一份代码在测试和生产里的线程模型可能不同；资源要在使用它的线程里创建。

### 6. 规则文件不接受带 BOM 的 UTF-8（2026-12-10）

- **错误**：AI 用 `tomllib.load` 以二进制方式读取规则文件。Windows 上的一些编辑器
  （以及 PowerShell 5.1 的 `Set-Content -Encoding utf8`）保存时会在文件开头写入 BOM，
  `tomllib` 遇到 BOM 直接报语法错误。团队在 Windows 上改完规则文件，重新加载会失败。
- **发现方式**：单元测试全部通过（测试用 Python 写文件，不带 BOM）。提交前用真实 uvicorn
  模拟"团队修改规则文件后重新加载"，在 PowerShell 里改文件，重新加载返回 422。
  旧规则保持生效，说明"失败时保留旧规则"的设计按预期工作。
- **修正**：改为用 `utf-8-sig` 编码读取文本再解析，BOM 会被自动去掉；新增带 BOM 文件的测试。
- **教训**：单元测试的输入是自己造的，会和真实使用方式有差距；系统边界上的文件要用真实
  工具链走一遍。

### 7. 设计说"同一事务"，代码却做不到（2026-12-10）

- **错误**：correlate 的崩溃恢复原则写明"更新事件"和"写告警 `outcome`"在同一个事务里，
  但 AI 写 incidents 的 repository 时，每个写方法都用 `with conn` 各自提交。Python 的
  `with conn` 退出时总是提交，嵌套使用时内层会把外层做到一半的工作提前提交——两步之间崩溃，
  就会出现"事件开了、告警还标着待定"，重启后重复开事件。
- **发现方式**：AI 在动手写增量 2 之前梳理 `drain()` 的步骤时发现，还没有造成实际的 bug。
- **修正**：storage 层新增可嵌套的 `transaction()`：最外层 BEGIN / COMMIT，出错整体回滚，
  内层直接并入外层；所有 repository 改用它。新增测试模拟"开了事件、写 outcome 之前出错"，
  验证两边都没有留下。单独调用时行为不变，写入速度不变。
- **教训**：设计文档里的"同一事务"是一个要被代码兑现的承诺；写每个 repository 时就要想清楚
  它会不会被组合进更大的事务里。

### 8. 单指纹风暴的处理是平方级的（2026-12-10）

- **错误**：关联引擎处理每条告警时要查"同一条告警的 resolved / firing"。AI 写的查询按指纹
  过滤再找 `label_hash`，只能用 `(fingerprint, outcome)` 索引，每条告警都扫一遍整个指纹：
  风暴里同一指纹的告警越多，每条越慢。1,000 条时 10,300 条/秒，10,000 条时只剩 711 条/秒——
  恰好是本项目最该扛住的场景。
- **发现方式**：测试全部通过（测试数据量小，看不出来）。AI 提交前跑了 1,000 和 10,000 条的
  drain 计时，发现放大 10 倍、速度掉了 14 倍，再看查询计划确认是全指纹扫描。
- **修正**：查询限定同一来源，用上幂等键的唯一索引，10,000 条时约 24,000 条/秒，写入零代价
  （另一个方案"加 label_hash 索引"写入要慢约四分之一）。新增查询计划测试锁住索引，
  新增 `scripts/bench_correlate.py` 可复现。
- **教训**：每条告警都要执行的查询，要按"风暴时这个指纹有一万行"去想，并且用数据量放大的
  基准验证"放大 10 倍、速度不变"，而不是只看测试通过。

### 9. 同一批里正常顺序的 resolved 被当成"先到"（2026-12-10）

- **错误**：判断"resolved 已经先到"时，AI 的查询只看库里有没有这条 resolved，没有限定
  "比这条 firing 收到得更早"。同一个请求里 firing 在前、resolved 在后（完全正常的顺序），
  firing 也会被误判为过时而抑制，这次故障就看不到了。
- **发现方式**：AI 写的单元测试"同一批里的 firing 和它的 resolved"失败。
- **修正**：加上 `id < firing.id`（id 就是收到的先后）。

### 10. 规则内容里的 null 会让"新增参数"变成全员违规（2026-12-10）

- **错误**：2b 里 AI 写的 `rule_content()` 把关联规则的所有字段写进内容，没写的参数记为 `null`。
  版本号保护比较的正是这份内容。以后新增参数（比如 8c 的 `quiet_minutes`），所有已有规则的内容
  都会多出一个 `"quiet_minutes": null`，团队没动过的服务规则会在升级后被判为"改了内容却没升版本"，
  服务直接拒绝启动。
- **发现方式**：AI 在动手给规则加第二个参数之前，推演"已有的规则文件升级后还能不能加载"时发现，
  还没有造成实际问题。
- **修正**：没写的参数不放进内容；新增测试锁住这一点。
- **教训**：做"内容指纹"时，要想清楚以后 schema 演进会不会改变旧数据的指纹。

### 11. 容器里跑测试有 1 个失败（2026-12-11）

- **错误**：demo reset 增量里 AI 写的 `test_compose_enables_it` 直接读仓库根目录的 `docker-compose.yml`。
  镜像里只复制了运行和测试需要的文件，没有这个文件，README 写的
  `docker compose run --rm alert-triage pytest` 会报 1 个失败——评审照着 README 做，第一眼就是红的。
- **发现方式**：锁定依赖版本后，AI 在镜像里跑全部测试做验证时发现；切回 `main` 重建镜像，同样失败，
  确认是之前就有的问题。当初 reset 的 Docker 验证只看了按钮和数据，没有在容器里跑测试。
- **修正**：文件不在时跳过这个测试并写明原因；本地和 CI 从仓库里跑，照常检查。
- **教训**：读仓库文件的测试，要想到"测试会在哪些环境里跑"；Docker 验证要包括 README 里写的
  每一条命令，而不只是页面能打开。
