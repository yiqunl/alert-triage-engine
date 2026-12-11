# generators 模块

场景生成器：用合成数据模拟 on-call 的典型问题，驱动整条链路；场景测试和 demo 都用它。

## 设计（Colin 采纳的四条推荐）

- **场景 = 相对时间的请求列表**（`scenario.py`）：`Scenario(name, description, steps, until)`，
  `Step(at, format, source, alerts)`，`SyntheticAlert(status, labels, starts, ends, summary)`。
  时间全是相对场景开始的偏移量，回放时 `render_body(step, start)` 才渲染成
  Alertmanager webhook 或 generic 的请求体。`until` 是回放要推进到的时刻，所有窗口都已走完。
- **生成器是带种子的纯函数**：同样的参数每次输出完全一样的场景。
- **场景测试在进程内走完整 HTTP 链路**（`replay.py` 的 `Replayer`）：按 `Step.at` 推进假时钟，
  请求发给真实的接入接口，然后把关联跑到没有积压；两个请求之间每 30 秒推进一次时钟再跑关联
  （`SETTLE_EVERY`），让 tick 推进静默期、hold、flapping。Replayer 只接收"发请求"和
  "跑一片关联"两个函数，不依赖具体客户端。
- **Demo**：现场只实时演示 storm 和 cascade（发给真正在跑的服务，几秒见结果）；
  flapping 要 90 分钟，用进程内回放 + 打印报告。不做加速时钟。
- **录制与回放**（G3）：场景可导出成 JSONL 文件再读回来回放；不录真实服务收到的流量。
- **slow-burn**：Colin 后来定下边界"本服务只接收告警"，燃烧率改在上游计算，
  slow-burn 生成的是上游算好的燃烧率告警（根目录第 6 条）。

## 场景

- `storm`（G1）：一个服务的 500 个 pod 在 90 秒内报同一个告警，Alertmanager 每组 100 条；
  每个 webhook 有 30% 概率 30 秒后被原样重发；20 分钟后全部恢复（resolved 也可能重发）。
- `flapping`（G2）：orders-db 的一条告警每 5 分钟 firing、1 分钟后恢复，持续 90 分钟；
  每一轮是新的故障（新的 startsAt），接入不去重，降噪靠 8c、8d。没有随机成分。
- `cascade`（G2）：依赖链 gateway -> checkout-api -> orders-db，generic 格式，gateway 两个节点；
  `root_first=True` 根因先到、`False` 最下游先到（变体名 `cascade-reversed`）。
  15 分钟后按同样的顺序恢复。没有随机成分。

- `cascade-storm`（Colin 要求，最复杂的场景）：orders-db 数据集群 3 个节点 0:00 出问题、告警 3:00 才到；
  在它之前 gateway 40 个节点、checkout-api 300 个 pod 经 Alertmanager 分批报警（30% 重发），1:00 燃烧率快燃 page，
  1:30 不在依赖图里的 inventory-sync 碰巧失败（干扰项）；15 分钟后自底向上恢复。有随机成分（pod 名、出问题的秒数、重发），带种子。
  干扰项起初打算用 search-api，但 gateway 依赖 search-api，它会被提示为疑似根因，所以换成图外的服务。
- `slow-burn`：上游的 `ErrorBudgetBurn` 告警，6h ticket 先到、40 分钟后 1h page、再先后恢复；
  `slow-burn-cascade` 另有 orders-db 早 2 分钟出问题。没有随机成分。

## 增量

- G1：模型、进程内回放、storm 生成器 + 场景测试
- G2：flapping、cascade 生成器 + 场景测试
- G3：JSONL 导出 / 读取（`files.py`）、发给真实服务的发送器（`sender.py`）、
  进程内报告（`report.py`）、命令行（`__main__.py`：list / export / send / report）。内置场景的注册表在 `catalog.py`，命令行和演示页面共用。
  Colin 采纳的四条：
  - `report` 需要的 httpx 仍是开发依赖，没装时报清楚的错误，不新增运行依赖；
  - `send --speed N` 把场景时间整体压缩 N 倍（间隔和时间戳一起），服务的窗口不压缩；
  - 场景文件存场景本身（相对秒数），不存渲染好的请求体；读取时校验，出错报行号；
  - 导出的文件不提交，生成器是确定的，随时可以重新生成。
  发送器出错（非 200、连不上）就停下并报出是哪一步，不自动重试；等待和发请求都是注入的，
  测试不 sleep。报告读库走 repository 层（`IncidentRepository.all()`、`timeline()`）。

## 不做

- 不写 SQL、不直接调关联引擎：一切经由 HTTP 接入，场景测的是交付的整条路径。
- 不加入真实数据：服务名、pod 名都是编的，不含 IP（有测试检查）。

## 必测边界

- 生成器确定性：同种子相同、不同种子不同
- 形状：pod 数、每组不超过 batch_size、firing 不早于故障开始发出、每个 pod 都恢复
- 渲染：Alertmanager 的"未结束"写法；generic 的 firing 用开始时间、resolved 用结束时间
- 场景测试：中途（落库后、关联前）和结束时守恒都成立；结束时待定为 0
- storm：只开 1 个事件；重复数 = 按幂等键独立算出的值；队列里最多 1 个指纹；
  最后一个 pod 恢复后静默满 5 分钟关闭
- flapping：始终 1 个事件、不重开；第 3 次 firing 标记、只标记一次；标记满 60 分钟提醒一次；
  最后一次恢复静默满 5 分钟关闭；倒数第 2 次 firing 移出窗口时取消标记（滞后）
- 场景文件：四个场景导出再读回来完全相等；坏文件（空、非 JSON、版本、格式、负时间、
  缺标签、firing 带结束时间、乱序）报出行号
- 时间压缩：所有时间同比缩短；speed <= 0 拒绝；压缩后时间戳不会在未来
- 发送器：等待总时长 = 最后一步的偏移；第一个错误就停；命令行参数错误不出 traceback
- slow-burn：两个窗口同一个事件；ticket 开 P3、page 到来时升到 P1；page 先恢复不关事件，
  两个都恢复后静默满 5 分钟关闭；有根因时挂到 orders-db 下、根因等症状关闭后才关
- cascade：根因先到 -> 一组、一层、根是 orders-db、父事件晚于子事件关闭；
  根因后到 -> 不换根、三个独立事件、下游记疑似根因、orders-db 记可能是谁的根因
- cascade-storm：5 个事件、各层成员数（40、300、3）、没有事件被移动；orders-db 最后开、链上三个事件记疑似根因、
  它记可能是谁的根因；燃烧率也被提示为 gateway 的疑似根因（局限，断言固定下来）；干扰项不提示也不被提示、
  走 ticket 给 sre；链上四个各 page 一次；RCA 写出最早的 startsAt；中途和结束守恒；人工把三个挂到 orders-db 下；确定性
