# SLO 燃烧率：在上游计算，本服务只归并告警

## 边界（Colin 的决定）

本服务只接收告警，不接收指标或健康信号。燃烧率要在请求总量、错误数上计算，
这些数据大部分是"好"的信号，属于指标所在的系统（Prometheus）。原因：

- **职责单一**：告警降噪引擎一旦开始接收指标，就要处理存储、保留期、迟到数据，
  逐渐变成一个简陋的时序数据库。
- **规模不同**：指标量随流量增长，告警量随故障增长，不该压在同一个接入层上。
- **一份真相**：燃烧率只在一个地方算，看板和告警不会对不上。

Dead man's switch 是同一个道理：心跳也是健康信号，必须由外部监测。

## 燃烧率是什么

燃烧率 = 窗口内的错误率 ÷ 错误预算（1 − 目标）。目标 99.9% 时预算是 0.1%；
1 小时内错误率 1.44%，燃烧率就是 14.4：按这个速度，30 天的预算 50 小时左右烧完
（30 天 × 24 小时 ÷ 14.4），1 小时就烧掉 2%。

## 多窗口 + 短窗口确认（SRE Workbook 的做法）

| 窗口 | 短窗口 | 燃烧率阈值 | 一个窗口烧掉的预算 | 级别 |
|---|---|---|---|---|
| 1h | 5m | 14.4 | 2% | page |
| 6h | 30m | 6 | 5% | ticket |

- **长窗口**决定"值不值得叫人"：快燃短时间内烧掉大量预算，要立刻处理；慢燃烧得慢但持续，
  工作时间处理就够。
- **短窗口确认**解决"恢复后告警还挂很久"：只看 1h 窗口的话，一次 10 分钟的全挂会让 1h 的
  燃烧率在恢复后将近一个小时内仍高于 14.4。要求 5 分钟窗口同时超过阈值，故障一恢复，
  几分钟内告警就 resolved。短窗口默认取长窗口的 1/12。
- **最小样本门槛**：请求很少时（比如 10 个请求错 1 个，错误率 10%）燃烧率没有意义，
  窗口内请求数不够就不触发。

## 示例规则（Prometheus）

> 示例，未在本项目中执行（本项目没有 Prometheus）。指标名按常见的 `http_requests_total` 写法。

```yaml
groups:
  - name: slo-checkout-availability
    rules:
      # 各窗口的错误率（recording rules，每个窗口一条；这里只写 5m，其余把 [5m] 换成 30m / 1h / 6h）
      - record: slo:error_ratio:rate5m
        expr: |
          sum(rate(http_requests_total{service="checkout-api", code=~"5.."}[5m]))
          /
          sum(rate(http_requests_total{service="checkout-api"}[5m]))
        labels: {service: checkout-api, slo: checkout-availability}
      # 窗口内的请求数，用于最小样本门槛
      - record: slo:requests:increase1h
        expr: sum(increase(http_requests_total{service="checkout-api"}[1h]))
        labels: {service: checkout-api, slo: checkout-availability}
      - record: slo:requests:increase6h
        expr: sum(increase(http_requests_total{service="checkout-api"}[6h]))
        labels: {service: checkout-api, slo: checkout-availability}

      # 快燃：1h 和 5m 都超过 14.4 倍预算，且 1h 内至少 1000 个请求
      - alert: ErrorBudgetBurn
        expr: |
          slo:error_ratio:rate1h{slo="checkout-availability"} > (14.4 * 0.001)
          and slo:error_ratio:rate5m{slo="checkout-availability"} > (14.4 * 0.001)
          and slo:requests:increase1h{slo="checkout-availability"} >= 1000
        labels: {severity: page, long: 1h, short: 5m}
        annotations: {summary: "checkout-availability is burning error budget 14.4x over 1h"}

      # 慢燃：6h 和 30m 都超过 6 倍预算，且 6h 内至少 5000 个请求
      - alert: ErrorBudgetBurn
        expr: |
          slo:error_ratio:rate6h{slo="checkout-availability"} > (6 * 0.001)
          and slo:error_ratio:rate30m{slo="checkout-availability"} > (6 * 0.001)
          and slo:requests:increase6h{slo="checkout-availability"} >= 5000
        labels: {severity: ticket, long: 6h, short: 30m}
        annotations: {summary: "checkout-availability is burning error budget 6x over 6h"}
```

实际项目里通常不手写这些规则，而是用 Sloth、Pyrra 之类的工具从 SLO 定义生成。

## 本服务做什么

告警约定参考 Pyrra：`alertname = ErrorBudgetBurn`，labels 带 `service`、`slo`、
`long` / `short`（窗口）、`severity = page / ticket`。

1. **不同窗口归入同一个事件**：默认指纹规则（第 3 版）去掉 `long`、`short`，和去掉 `severity`
   同理：同一个 SLO 的不同窗口是同一个问题。两个窗口仍是事件里的两个成员（`label_hash` 不同），
   各自 firing / resolved，全部恢复后事件才进入静默期。
2. **级别映射**：`page` -> P1，`ticket` -> P3（`incidents/model.py` 的级别规范化）。
   慢燃先到时开 P3 事件，快燃来了升到 P1，只升不降。
3. **和级联打通**：燃烧率告警的 service 是用户可感知的症状。如果依赖链更底层的服务
   有未关闭的事件，它按依赖图挂到那个根因下。

场景 `slow-burn` 和 `slow-burn-cascade` 覆盖这三点（`tests/scenario/test_slow_burn.py`）。

## 代价

- 样本门槛、窗口、阈值由上游保证，本服务无法校验，只能信任上游规则。
- 本服务的 `/health` 看不到剩余错误预算；那属于上游的看板。
