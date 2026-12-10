# ingest 模块

接入层：系统的唯一入口。把外部告警转成内部告警模型、可信地落库，然后交给下游。

## 职责

- 按格式分接口，来源放在 URL 的 `source` 参数里，请求体就是发送方的原始 JSON
  （真实的 Alertmanager 只会原样 POST webhook，不能要求它包一层）：
  - `POST /alerts/alertmanager?source=<名字>`：Prometheus Alertmanager webhook，
    逐条取 `alerts[]`；外层的 receiver / groupLabels / commonLabels 不保留。
  - `POST /alerts/generic?source=<名字>`：扁平 JSON，单个对象或数组。
    `service` -> `labels.service`，`metric` -> `labels.alertname`，
    `priority` P1–P4 -> `labels.severity`（critical/high/warning/info），`tags` 合并进
    `labels`（**固定字段优先**，tags 里的同名键被忽略），`message` -> `annotations.summary`，
    `state` triggered/resolved -> `status` firing/resolved，`event_id` -> `source_ref`。
    `occurred_at`（Unix 秒）是状态变化的时间：firing 时填 `startsAt`；resolved 时不知道
    故障何时开始，`startsAt` 和 `endsAt` 都填它——只写确实知道的信息。
- 计算 `label_hash`，按幂等键 `(source, label_hash, startsAt, status)` 判重
  （根目录第 2 条）。发送方给的 ID / fingerprint 存进 `source_ref`，只用于排查，不参与判重。
- 打质量标记，标记后照常接收（根目录第 10、12 条）：
  事件时间（firing 取 `startsAt`，resolved 取 `endsAt`）在未来超过 1 分钟 ->
  `clock_suspect`。不标"迟到"：告警是状态，`startsAt` 很久以前是正常的。
- 先落库，再交给下游；落库失败时向调用方返回错误，不吞掉。
  一个请求一个事务：要么全部落库、要么全部不落库（500，发送方重试）。不攒批，批的大小由发送方决定。
- 维护计数器：received、accepted、duplicate、rejected（守恒不变量的入口部分）。

两种格式只在"转换"这一步不同；从判重开始走同一套逻辑。

## 开发顺序

先完整做通 alertmanager 流程（转换 -> 判重 -> 落库 -> 接口），测试全绿后再加 generic，
两者不混在同一个增量里。（两者均已完成。）

## 不做

- 不定义指纹规则、不做关联、不开/关事件。落库时调用 fingerprint 模块算好指纹一起存下
  （一个请求内用同一份规则），之后 correlate 只读库里的指纹，不重算。
  `resolved` 只如实记录，怎么处理由 correlate 决定。
- 不处理发送方的 bug（ID 复用、重试时改时间戳等），只按内容判重。
- 不在这里写 SQL：通过 repository 层落库（根目录第 11 条）。
- 不丢弃能解析的告警；只有核心字段（service、alertname、startsAt）缺失才拒绝。

## 关键约定

- `label_hash`：对全部 labels 按 key 排序后做哈希；同样的 labels 顺序不同，结果必须相同。
- 时间一律转成带时区的 UTC；"现在"只从注入的 `Clock` 取。
- 乱序到达时不能让时间倒退：需要记录"最后一次"之类的时间时用 `max`，不直接覆盖。
- 批量请求里一条坏数据不影响其他条；响应逐条返回 accepted / duplicate / rejected（附原因）。

## 必测边界

- 两种格式各一条正常告警，转换结果字段正确
- 核心字段缺失 -> rejected，计数 +1；其他条照常处理
- 同一告警重复投递 -> duplicate，`delivery_count` +1，不新建记录、不交给下游
- labels 顺序不同 -> 同一个 `label_hash`
- 同一告警 firing 和 resolved -> 两条不同的记录
- 乱序到达（后到的时间戳早几秒）不让时间倒退
- 时间戳在未来 -> `clock_suspect`，照常接收；resolved 按 `endsAt` 判断
- `startsAt` 在一小时以前的 firing / resolved 告警 -> 不打任何标记
- 空批量
- 守恒：received = accepted + duplicate + rejected
