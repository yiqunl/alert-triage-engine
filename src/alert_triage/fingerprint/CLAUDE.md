# fingerprint 模块

回答"是不是同一类问题"：按规则从告警的 labels 里挑出一部分，算出关联指纹，交给
correlate 聚合。指纹管归类，明细管定位（根目录第 1 条）。与 `label_hash` 的区别见
`docs/design-journal.md`。

## 职责

- **规则文件** `rules/fingerprint.toml`（标准库 `tomllib`，不加依赖）。每条规则有
  `id`、`version`、`priority`、`scope`，以及 `include_labels` 或 `exclude_labels`（二选一）。
  团队提需求调粗（加 exclude）或调细（改 include），只改配置，不改代码。
- **scope** 只有三种（根目录第 13 条）：
  `{ global = true }`（必须显式标记）、`{ service = "x" }`、
  `{ service = "x", alertname = "y" }`（同一服务按告警名细分）。
- **选规则**：在 scope 匹配的规则里，统一取 `priority` 最大的一条，不区分层级。
  全局规则的 priority 必须低于所有服务规则（加载时校验），所以它只做兜底。
- **默认规则**（全局，第 3 版）去掉高基数标签：`instance`、`pod`、`container`、`host`、`ip`、
  `request_id`、`trace_id`，以及 `severity`（同一告警按阈值分 warning / critical 两条，
  是同一类问题，进同一个事件、由更严重的升级，Colin 的决定），以及 `long`、`short`
  （上游燃烧率告警 `ErrorBudgetBurn` 的窗口标签，同一 SLO 的不同窗口是同一个问题，
  根目录第 6 条，见 `docs/slo-burn-rate.md`）。服务需要时可以在自己的规则里
  用 include 加回来。
- **算指纹**：`fingerprint(alert, rules) -> FingerprintResult(fingerprint, rule_id, rule_version)`。
  选中的 labels 按 key 排序后做 SHA-256；`service` 和 `alertname` 无论规则怎么写都参与，
  指纹不会跨服务、跨告警名合并。
- **规则的公共部分**（scope、priority、规则集校验、选规则、版本号保护、重新加载）在
  `alert_triage/rulebase.py`，和关联规则共用；本模块只定义 include / exclude 字段。
- **重新加载**：先完整校验新文件，通过才整体替换；失败则保留旧规则并报出原因。
- **版本号保护**：同一个 `(id, version)` 一旦加载过，内容就不能再变（priority、scope、
  include/exclude 都算内容），要改必须升版本号；版本号只能往上走，删掉的规则加回来也不能
  用旧版本号。加载过的版本记在数据库 `rule_versions` 表里，重启后照样检查，RCA 时也能查到
  某个版本当时的内容。违规时：启动直接失败，重新加载返回 422、旧规则保持生效。

## 不做

- 不判重、不聚合、不开事件；不改写标签值（规范化已在 ingest 完成），只做挑选。
- 不写 SQL；规则历史的读写在 `storage/rules.py`，指纹通过 repository 层和告警一起保存。
- 不做规则管理界面，不监听文件自动热更新（只做手动重新加载）。

## 关键约定

- 规则文件是系统边界，加载时严格校验：未知字段、include/exclude 同时出现或都没有、
  缺字段、id 重复、全局 priority 不低于服务规则、同一服务内 priority 重复（会让选择有歧义）。
- 规则变更不改写历史：只影响之后进来的告警。代价是改规则那一刻，同一故障可能暂时分成
  新旧两个事件（旧事件静默期满后自然关闭）。这是有意接受的。
- 结果带 `rule_id` 和 `rule_version`，事件据此记录"按哪条规则归类"。纯函数，不需要 Clock。

## 必测边界

- 同一服务多个 pod / host 的同名告警 -> 同一个指纹
- 同一 SLO 不同窗口的 `ErrorBudgetBurn` -> 同一个指纹、不同 `label_hash`；不同 SLO -> 不同指纹
- 不同服务、相同 alertname -> 不同指纹，即使规则排除了 `service`
- labels 顺序不同 -> 同一个指纹；include 的标签告警里没有 -> 当作不存在，不报错
- 服务 + alertname 规则、服务规则、全局规则同时匹配 -> 取 priority 最大的
- 规则文件非法的每一种情况 -> 加载报错；重新加载失败时旧规则仍然生效
- 改内容不升版本 -> 拒绝；版本号回退 -> 拒绝；同样内容重新加载 -> 允许；
  标签顺序不同不算改内容；重启后历史仍然生效
- 默认规则文件本身能通过校验
