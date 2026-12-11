# correlate 模块

关联引擎：决定每条已接收的告警去哪里——归入事件、阻尼中待定、还是被抑制。
它只做"决定"，事件本身（状态机、时间线、manual_lock）归 incidents 模块。

## 处理模型（根目录第 9 条）

- ingest 落库成功后把告警交给 `engine.submit()`：放进进程内队列，**按指纹合并**——
  同一指纹已在队列里时只加计数，不重复排队。队列长度上限 = 不同指纹的个数，风暴时也有界。
- 后台任务定期调用 `engine.drain()`（处理队列）和 `engine.tick()`（推进计时：阻尼、静默期）。
  测试里用 FakeClock 显式调用这两个方法，不 sleep，结果确定。
- 每条告警的关联结果写回 alerts 表（`outcome`：attached / suppressed / held = 聚合中待定 /
  空 = 还没处理）。held 和空都算守恒等式里的"待定"（根目录第 16 条的"聚合中 / 队列中"）。
  指纹在 ingest 落库时一起存下，重启后不用按（可能已改过的）规则重算。
- **内存里只放能从数据库重建的东西**：
  - 重启时把待定（`outcome` 为空或 held）的告警按指纹重新入队。
  - "更新事件"和"写 `outcome`"在同一个事务里，崩溃后要么重做、要么已完成，不会处理两次。
  - 8b hold、8c 静默期、8d flapping 计数都从库里的时间戳推算，不用内存计时器；
    停机期间到期的，重启后由 `tick()` 补处理。
- 实现：`engine.py` 的 `CorrelationEngine`——`submit()`、`drain(max_fingerprints)`、
  `recover()`、`queue_depth`。**一个指纹一个事务**（storage 的可嵌套 `transaction()`）。
- **接进服务**（`runner.py` + `app.py`，Colin 的决定）：后台循环和接入跑在同一个事件循环线程、
  共用同一个 SQLite 连接。`CorrelationRunner.step()` 每一片 drain 最多 100 个指纹、每秒 tick 一次，
  有积压时只让出一次事件循环就继续，没有积压时等 0.2 秒。启动时先 `recover()` 再启动循环；
  关闭时取消任务（取消发生在 await 处，一片总会做完）。出错只记日志和 `errors` 计数，不让循环停下。
  每一片在 drain、tick 之后再跑通知器（notify N2，时间线当发件箱），它的积压也让循环继续。
  测试传 `correlate_interval=None` 关掉循环，通过 `client.portal.call(runner.step)` 在应用线程里调用。
- **自监控**（/health，根目录第 15 条）：队列深度、关联延迟 = 队列里最老一项的等待时间
  （`oldest_queued_age()`，队列项记首次提交时间，O(1)）、held 指纹数、错误数、按原因的抑制数、
  守恒等式及 `balanced`。
  指纹先出队再处理：出错时事务回滚、告警仍待定，不会卡在队首反复失败，由 `recover()` 重做。

## 一级关联（根目录第 3、8、10 条）

- 先调 incidents 的 `match_fingerprint(fingerprint, now, reopen_window)`，按结果处理：
  - ACTIVE：归入该事件（被锁的也照常归入，根目录第 14 条）。
  - REOPEN：firing 时重开该事件再归入（时间线记 "reopened"）。
  - RECURRENCE：被锁事件已人工关闭，不重开；新开事件并标 `recurrence_of`，两边时间线互相注明。
  - NEW：按第 8 条决定是否开事件。
  REOPEN、RECURRENCE、NEW 只由 firing 触发；只有 resolved 的告警不开也不重开事件。
- 归入已有事件时，告警的严重度更高就升级事件（默认指纹规则不含 severity，同一告警的
  warning / critical 进同一个事件）。
- **resolved 跟着它对应的 firing 走**：归入同一来源、同一 `label_hash`、开始不晚于它结束的
  最近一条已归入的 firing 所在的事件（即使事件已关闭）；找不到 -> 抑制，原因
  `resolved_without_incident`。
- **乱序（Colin 选方案 2）**：firing 到达时，同一次故障的 resolved 已经先到了
  （同一来源、同一 `label_hash`、resolved 的结束不早于 firing 的开始、收到得更早）
  -> 这条 firing 已经过时，不开事件，抑制，原因 `already_resolved`。
- "同一条告警"限定同一来源：一个来源的 firing 由它自己的 resolved 结束；查询因此走幂等键的
  唯一索引，单指纹风暴的处理不会退化成平方级（有查询计划测试和 `scripts/bench_correlate.py`）。
- 被抑制的告警记 `suppress_reason`，`AlertRepository.suppressed_by_reason()` 按原因计数。
- **开事件时的严重度**：用 incidents 的 `normalize_severity()` 把告警的 severity 标签转成
  P1–P4；不认识或缺失按 P3，并在 "opened" 时间线里记下原值。
- **8a 默认**：没有聚合规则的告警，第一条 firing 就开事件。
- **8b 聚合阈值**（只对规则指定的告警，`min_members > 0`）：告警先待定（`outcome = held`）；
  同一指纹**同时 firing 的不同成员**（同一来源 + 同一 `label_hash`，与 8c 相同）达到
  `min_members` 才开事件，严重度取"告警本身"和 `escalate` 阶梯中较高的；
  单个成员持续 firing 满 `hold_minutes` 也开事件（告警本身级别，时间线记 `trigger = hold`，
  走工单不 page）。恢复了、最终没开事件的告警记为"抑制"（`aggregated_recovered`），计数可见。
  这就是抑制保险（根目录第 5 条）：`min_members` 是上限，`hold_minutes` 是过期时间。
  **没有计数窗口**（Colin 的决定）：告警是状态，窗口只会把仍在故障中的成员排除掉。
  实现：
  - 8b 只决定**什么时候开（或重开）事件**：已有活跃事件就直接归入；否则待定，达到条件后
    走和 8a 一样的匹配（重开 / 新开 / 复发）。开事件之后成员继续增加，按阶梯升级（只升不降）。
  - 每条告警只分类一次（乱序检查、匹配事件），之后标为 `held`；评估只读 held 告警分组计数。
    成员恢复后又 firing，之前已恢复的那几次立即抑制，每个成员通常只留一条待定，
    评估代价与成员数成正比（`scripts/bench_aggregation.py`）。
  - 发送方只发新的 firing、从不发 resolved 时，旧的几次没有恢复信号只能保留，代价随之增长；
    正常的 Prometheus / Alertmanager 不会这样发，记为已知局限。
  - `tick()` 重新评估还有 held 告警、且不在队列里的指纹（hold 是否到期）。
    这个指纹集合在内存里，`recover()` 会把 held 的指纹也重新入队，drain 后集合即恢复。
- **8c 恢复确认**：事件里所有告警 resolved 后，静默满 X 分钟才把事件置为 resolved；
  静默期内再次 firing，事件保持 open，时间线记 flap，不重复通知。
  被锁（已 ack）的事件静默满 X 后**不自动关闭**，改调 `await_manual_resolve`：
  时间线记"待人工确认关闭"并交给 notify 提醒，每次恢复只提醒一次。
  实现：
  - "全部恢复" = 每个成员（同一来源 + 同一 `label_hash`）最近收到的那条已归入告警都是 resolved
    （`AlertRepository.active_members()`）。过时的 firing 已被抑制、不会归入，按收到的先后判断就够。
  - `drain()` 里只在状态可能变化时判断：归入了 firing 且事件已恢复 -> 取消恢复（flap）；
    归入了 resolved 且事件未恢复 -> 查一次是否全部恢复。同一批两种都有就两步都做，
    静默期从现在重新计时。已关闭的事件收到补发的 resolved 什么都不改。
  - `tick()` 找"已恢复、未关闭"的事件，静默期（`quiet_minutes`，按事件的服务和告警名选规则）
    满了就自动关闭，被锁的改为提醒。完全按库里的 `recovered_at` 判断，停机期间到期的重启后补处理。
- **8d Flapping**：同一成员（同一来源 + 同一 `label_hash`）N 分钟内 firing M 次 -> 事件标记
  flapping，之后的反复只记时间线；持续抖动超过过期时间再提醒一次。
  实现（三条都是 Colin 采纳的推荐）：
  - 数的是窗口内（按收到时间，恰好 N 分钟前的不算）归入事件的 firing 条数；重发已在接入时去重，
    每一条都是一次新的故障。只在 `drain()` 归入 firing 时、只数这批涉及的成员，走
    `alerts_by_incident` 索引。事件重开后仍是同一个事件，计数跨重开累计。
  - **取消有滞后**：标记要 M 次，取消要最近一个窗口内没有任何成员 firing 超过 1 次（`tick()` 检查），
    避免在阈值附近反复标记、取消。不再抖动后稳定 firing 或稳定恢复，一个窗口后取消。
  - **只抑制通知，不改状态**：flapping 的事件照常走 8c 关闭、重开，状态机不变；
    "不通知"由 notify 读 `incident.flapping` 实现。
  - 过期提醒：标记满 `flap_expire_minutes` 仍在抖动，时间线记 `flapping_persisting`
    （带标记以来的 firing 次数），每次标记只提醒一次，取消后再标记会再提醒。
  - `flap_threshold = 0` 关闭检测（与 `min_members = 0` 同一约定）；关闭后已有的标记由 `tick()` 取消。
- 8c、8d 只抑制通知；告警本身归入事件。
- 默认值：聚合默认不启用（全局规则 `min_members = 0`，规则文件里只放示例）；
  `hold_minutes` = 30；X = 5 分钟；N = 30 分钟、M = 3 次、过期 60 分钟；重开窗口 30 分钟。
- "活跃"只看状态：firing 且之后没有收到 resolved。发送方失联时事件保持 open
  （宁可多开，不静默吞掉，根目录第 5 条）。
- 参数放在 `rules/correlate.toml`（`correlate/rules.py`），格式与指纹规则相同
  （id / version / priority / scope），公共部分在 `alert_triage/rulebase.py`：同一套校验、
  选规则、版本号保护和重新加载（`POST /rules/correlate/reload`）。
  不同点：**服务规则里没写的参数取全局规则的值**，只回退到全局规则、不在服务规则之间层层继承；
  所以全局规则必须写全所有参数。每个增量只加当时用得到的参数。
  事件记录的是选中的规则（可能是服务规则，即使它的参数全部来自全局规则）。

## 二级关联（根目录第 4 条，增量 6a 依赖图 + 6b 挂接）

- **方向**（Colin 确认）：`A -> B` 表示 A 调用 / 依赖 B，故障逆着箭头传播。"上游"、"根因"
  指依赖链**最底层**的服务：db 挂了，db 的事件是父，app、gateway 的事件是子。
  根目录第 4 条的"上游"按这个意思理解。
- **依赖图** `rules/dependencies.toml`（`dependencies.py`）：`version`、`link_window_minutes`、
  `[depends_on]`（服务 = [直接依赖]）。加载时算好传递闭包 `upstream_of(service)`；
  不允许依赖自己、不允许有环（环会让"最上游"没有定义）。
  依赖图当作只有一条"规则"（id `graph`）的 RuleBook 持有：版本号保护、
  `POST /rules/dependencies/reload`、/health 展示都与其他规则文件共用。
- **挂接**（6b）：新事件（NEW / RECURRENCE）开出时，在它 `upstream_of` 的服务里找未关闭、
  且在 `link_window_minutes` 内开出的事件，挂到其中最上游（它下面没有其他候选）的那个下；
  同一层有多个取最早开的。父子只有一层：`parent_id` 一律指向组的根。重开的事件保留原来的父。
  被锁的事件可以当父（不改变它的归属和状态）；只有新开的事件会被挂接，已有的事件
  （包括被锁的）不会被改挂。实现：`engine._link_cascade()`，两边时间线
  `linked_to_parent` / `child_linked` 同一事务写入，带依赖图版本。
- **不做 re-root**：更上游的事件后到时，自己单独开事件，不收编已有的组；已有组的根的时间线
  记"疑似更上游根因 INC-x 待确认"，新事件也注明。代价是这种情况下有两个独立的事件。
  确认由人来做：`POST /incidents/{id}/link`（api 模块 A3，`IncidentService.manual_link`）。
  挂错了（引擎挂的或人挂的）由人撤回：`POST /incidents/{id}/unlink`（api U1），引擎不会再把它挂回去。
- **关闭**（根目录第 7 条）：父事件静默期满时还有未关闭的子事件就先不关，子事件全部关闭后
  在下一次 `tick()` 关闭。子事件按自己的 8c 独立关闭。不另设超时：子事件不恢复说明故障还在。
- 通知分级（父事件只 page 一次、子事件低级别）由 notify 按 `parent_id` 实现。

## 不做

- 不写 SQL（经 repository 层）；不直接改事件状态（调 incidents 的接口）。
- 不改被 `manual_lock` 锁住的事件的归属和状态，只能追加告警（根目录第 14 条）。
- 不做 re-root、不做跨指纹的模糊匹配。

## 必测边界

- 空队列 drain；单条告警；同一指纹风暴 1000 条 -> 队列里只有 1 项、只开 1 个事件
- 单条告警立即开事件（8a）；严重度规范化：critical -> P1，未知值 -> P3 且时间线有原值
- 聚合：9 个节点不开、第 10 个开并升级；`hold_minutes` 边界（差 1 秒 / 恰好满）；
  同一节点重复不算多个成员；单节点满 `hold_minutes` 开低级别事件；恢复 -> 抑制；
  聚合也管重开；停机期间 hold 到期，重启后补处理
- 静默期内再次 firing 不重新通知；同一告警 N 分钟内第 M 次 firing -> flapping；
  恰好 N 分钟前的不算；不同成员各一次不算；跨重开累计；只标记一次；取消的滞后；过期只提醒一次
- `startsAt` 很久以前的告警照常关联（活跃看处理时间）；乱序到达
- resolved 先于 firing 到达（同批 / 跨批）；同一批里 firing 在前、resolved 在后是正常顺序；
  上一次故障的 resolved 不影响下一次；别的成员、别的来源的 resolved 不算
- 被锁事件不被自动改状态；被锁事件静默满 X 只提醒一次、不关闭
- match_fingerprint 四种结果各走对应分支；被锁事件关闭后复发 -> 新事件且互相注明
- 级联：根因先到 -> 下游挂父；子事件的子挂到组的根；根因后到 -> 不换根、只记疑似根因；
  最上游的候选优先于更早开的；时间窗边界；已关闭的不当父；菱形依赖取最早的；
  被锁的父照收子事件；图外的服务不挂；重开的子事件保留父；父事件等子事件关闭
- 崩溃恢复：submit 后、drain 前丢掉引擎，用同一个库新建引擎 -> 结果与没崩溃时完全相同；
  停机期间 hold 到期 -> 重启后正确补处理
- 守恒：任意时刻 received = rejected + duplicate + suppressed + attached + pending；
  时钟推进过所有窗口后 pending = 0
