# api 模块

事件的查询接口和人工操作接口。只做 HTTP 这一层：校验请求、调 incidents 的操作、把结果转成 JSON。
状态机、`manual_lock`、时间线都在 incidents；"什么时候自动做"在 correlate。

## 设计（Colin 采纳的四条推荐）

- **接口**：
  | 接口 | 作用 |
  |---|---|
  | `GET /incidents?status=&service=&limit=` | 列表，按开出先后倒序（默认 100 条，最多 1000） |
  | `GET /incidents/{id}` | 详情：事件、时间线、成员、子事件、通知记录 |
  | `POST /incidents/{id}/ack` / `resolve` / `reopen` | 人工 ack、关闭、手动重开（A1） |
  | `POST /incidents/{id}/split` | 拆分（A2） |
  | `POST /incidents/{id}/link` | 人工挂接，确认疑似根因（A3） |
  | `POST /incidents/{id}/unlink` | 解除挂接：子事件移出，重新独立（U1） |
  | `POST /incidents/{id}/comment` | 单独评论，不伴随任何操作（C1） |
  | `GET /incidents/{id}/rca` | RCA 草稿，模板生成，不调大模型（A4） |
  | `GET /notifications?limit=` | 最近的通知决定（发出和抑制），新的在前；演示页面的通知流用（demo D1） |
- 人工操作的请求体都带 `actor`（1–100 字符），记进时间线；可选的 `comment`（去首尾空白后
  最多 1000 字符，只有空白当作没写）记在这次操作的同一条时间线里（`detail.comment`），
  拆分、挂接两边都记。没写就没有这个键。**没有鉴权**：和规则重新加载
  接口一样是演示用，README 写明生产环境必须加。
- 错误码：事件不存在 404；状态转换不允许 409（请求本身没问题，和事件当前状态冲突）；
  请求体或查询参数不合法 422。被拒绝的操作什么都不改。
- 成员 = 同一来源 + 同一 `label_hash`（和 8c、8d 相同）。详情里列出每个成员最近一条告警的
  状态和 labels、告警条数：定位用（指纹管归类，明细管定位），也是拆分时选成员的依据。
- 和接入、关联跑在同一个事件循环线程、共用一个连接：接口是 async 的同步代码，执行中不会和
  关联交错，不需要额外加锁。人工操作写的时间线条目由通知器照常处理（路由表里人工操作本身不通知，
  人工关闭的 `resolved` 照常给通知过的团队发 info）。

## 增量

- A1：查询接口 + ack / resolve / reopen。
- A2：拆分（已完成）。`POST /incidents/{id}/split`，请求体 `actor` + `members`（source + label_hash）。
  - 规则在 `IncidentService.split()`：选中成员的告警移到新事件（同指纹、同父事件、`open`），
    新事件级别按移走成员最近一条告警重算；两个事件都加锁；新事件第一条时间线是 `split_from`
    （不是 `opened`，人工操作不通知），原事件记 `split`（成员数、告警数）；哪边已没有 firing 的
    成员就标记恢复。一个事务。守恒不变：告警仍是"归入事件"。
  - 之后的告警（correlate）：`match_fingerprint` 在同一指纹有多个未关闭事件时返回全部
    （`candidates`），默认是最早的（原事件）；engine 查这个成员最近一条已归入告警所在的事件，
    在候选里就归它。所以成员跟着自己走，新成员、所在事件已关闭的成员归原事件。
    只有拆分过的指纹才多查这一次，正常路径的查询数不变（`bench_correlate` 前后一样）。
  - 拒绝：已关闭的事件 409；没选、选了不属于它的、选了全部成员 422。
- A3：人工挂接（已完成）。`POST /incidents/{id}/link`，请求体 `actor` + `parent_id`。
  规则在 `IncidentService.manual_link()`：组的根挂到 parent 下，它的子事件直接挂到 parent 下
  （仍是一层）；被移动的事件都加锁，parent 不加锁；时间线：被挂的记 `linked_to_parent`
  （`manual`、`in_dependency_graph`、依赖图版本），被移动的子事件记 `via`，parent 记 `child_linked`
  （`moved_children`）；都带操作人，一个事务。不在依赖图上游也允许，只注明。人工操作不通知；
  挂上之后它就是子事件，之后的升级按路由表被抑制（父事件只 page 一次）。
  拒绝：挂到自己 422；child 或 parent 已关闭、child 已在别的组里、parent 本身是子事件 409。
  当初不做取消挂接（推荐被采纳）；之后 Colin 决定加上，见 U1。
- A4：RCA 草稿（已完成）。`GET /incidents/{id}/rca`，返回 Markdown（`text/markdown`）。
  组装在 `incidents/rca.py`（纯函数 `draft(RcaInput)`），api 只从各 repository 取数据传进去。
  节：概要、影响（成员、来源、子事件；成员多时只列告警最多的 10 个）、时间线（`alerts_attached`、
  `recovered`、`recovery_cleared` 只给条数）、根因线索、降噪（投递 -> 告警 -> 成员 -> 事件、
  按原因的被抑制通知）、发出的通知、命中的规则版本、留给人填的"根本原因""改进项"。
  每一句都来自已有数据，不推测；随时可取，只读。草稿是对外输出，用英文。

- U1：解除挂接（Colin 决定加上，2026-12-11）。`POST /incidents/{id}/unlink`，请求体 `actor` + 可选 `comment`。
  规则在 `IncidentService.unlink()`：子事件重新成为根、加锁（引擎只在新开事件时挂接，不会挂回去）；
  只移出这一个；引擎挂的和人挂的都能解除；父事件不变，不再等它关闭。时间线：子事件 `unlinked_from`、
  父事件 `child_unlinked`，同一事务，都带操作人和 comment。通知：`unlinked_from` 固定 ticket 给子事件
  自己的团队（不看级别、不受 flapping 抑制，Colin 的决定），`child_unlinked` 不通知。
  拒绝：不是子事件、已关闭 409；不存在 404；请求体不对 422。
- C1：单独评论（Colin 决定加上，2026-12-11）。`POST /incidents/{id}/comment`，请求体 `actor` + `comment`
  （必填，去首尾空白后不能为空，最多 1000 字符）。`IncidentService.comment()` 只追加一条 `commented` 时间线
  （`detail.comment`），不改事件：任何状态都可以，不加锁（锁表达归属和状态是人定的，评论两样都没改），
  不通知。操作带 comment 的用法保留：两种都可以。RCA 时间线里照常列出。

## 不做

- 不写 SQL（经 repository 层）；不做鉴权、合并事件、re-root。

## 必测边界

- 列表：空、倒序、按状态 / 服务过滤、limit、非法参数 422
- 详情：时间线、成员、子事件、通知；不存在 404
- 每个操作成功并记操作人；ack / 重开设锁；不允许的转换 409 且什么都不改；actor 缺失 / 为空 / 过长 422
- 人工关闭后通知照常按路由表发
- 挂接：组的根和它的子事件都挂到 parent 下、仍一层、加锁、两边时间线；之后的升级被抑制；
  不在依赖图上游也允许并注明；404（child、parent）/ 422（自己）/ 409（已在组里、parent 是子事件、
  parent 是 child 自己的子事件、已关闭）且什么都不改；缺字段 422
- 拆分：成员和告警移走、两边加锁和时间线、不通知、守恒；之后移走的成员（firing 和 resolved）
  跟着新事件，留下的和新成员归原事件；新事件关闭后它的成员回原事件；新事件按移走成员定级别；
  只剩 resolved 的一边开始恢复；保留父事件；404 / 409 / 三种 422 且什么都不改
- RCA：每一节都在；没关闭的写"到目前为止"；关闭的有结束时间和时长；重复投递计入投递数；
  成员多时只列前 10；`startsAt` 早于开事件时注明；ack 的人和时间；级联的根和子事件、反序级联的
  疑似根因和人工挂接、拆分两边都有线索；没有线索时明说；表格里的 `|` 和换行被转义；只读；404
- 解除挂接：只移出这一个、重新成为根并加锁、两边时间线和 comment、团队收到 ticket、之后的升级照常通知、
  引擎不会挂回去、父事件不再等它关闭、人工挂接也能解除；409（根、已关闭）且什么都不改；404；422
- 单独评论：一条 `commented`、带操作人和时间、去首尾空白；不改事件、不加锁（引擎照常恢复它）；open / ack / resolved
  都可以；多条按顺序；不通知；RCA 里有；404；六种 422 且什么都不加；1000 字符可以
