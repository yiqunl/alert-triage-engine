# notify 模块

通知路由模拟：事件的每一次变化要不要通知、通知哪个团队、什么级别。输出到表和日志文件，
不接真实的通知渠道（根目录"项目是什么"）。根目录第 4、5、8c、8d 条最终在这里兑现。

## 设计（Colin 采纳的四条推荐）

- **通知来源 = 事件时间线，当作发件箱**：通知器（N2）维护一个游标，按 id 顺序读时间线的
  新条目，逐条调用 `route()`，在同一个事务里写通知记录、推进游标：崩溃时不重复也不漏。
  关联引擎不知道通知的存在，notify 也不改事件。在 `runner.step()` 里跑，drain、tick 之后。
- **路由策略**（`route.py`，纯函数，按事件**处理时的当前状态**判断）：
  级别 P1、P2 -> page；P3 -> ticket；P4 -> info（发到群里，不叫人）。

  | 时间线条目 | 决定 |
  |---|---|
  | `opened` | 按级别通知 owner；子事件只发 info；8b 因 hold 开的事件只发 ticket |
  | `escalated` | 通知渠道升了（info -> ticket -> page）才发；子事件、flapping 的事件抑制 |
  | `reopened` | 按级别重新通知；flapping 的抑制；子事件发 info |
  | `recovery_cleared` | 抑制（8c，静默期内再次 firing） |
  | `flapping_marked` | info："之后的变化不再通知" |
  | `flapping_persisting` | 按事件本身的级别再提醒一次（第 5 条）；子事件发 info |
  | `awaiting_manual_resolve` | ticket 给 owner 团队，消息里注明是谁 ack 的 |
  | `resolved` | info 给之前通知过的所有团队；谁都没通知过就不发 |
  | `suspected_upstream_root` | info 给这个组的根的 owner，请确认 |
  | `unlinked_from`（人工解除挂接） | 固定 ticket 给它自己的团队：不看级别、不受 flapping 抑制（Colin 的决定，api U1） |
  | 其余（`child_linked`、`child_unlinked`、`commented`、`possible_root_of`、`acked`、`alerts_attached`、`recovered`、人工操作……） | 不通知 |

  `child_linked` 不通知 = 父事件只 page 一次。`possible_root_of` 不通知：后开出的上游事件
  自己的 `opened` 已经通知过它的 owner，再发是重复（对 Colin 确认的表的补充说明）。
  "不通知"（None）和"抑制"（Suppress，带原因）不同：抑制的是本来会发的通知，按原因计数可见。
- **只通知到团队，不到个人**（Colin 的决定，替换了最初设计的按周轮换值班表）：团队里具体叫谁、
  轮换、调班替班是值班系统（如 PagerDuty）的事，本服务不重复实现。
  团队归属 `rules/teams.toml`（`teams.py`）：`[teams]` 下每个团队列出它的服务；没有归属的服务
  落到 `fallback_team`（必须是已定义的团队）；一个服务只属于一个团队。当作只有一条"规则"
  （id `teams`）的 RuleBook：版本号保护、`POST /rules/teams/reload`、/health 展示与其他规则文件共用。
- **N2 实现**（`notifier.py`、`storage/notifications.py`）：
  - 表 `notifications`：每个"发出"或"抑制"的决定一行，`timeline_id` 唯一（同一条变化不通知两次），
    记下收件团队和团队文件版本（第 13 条）。`notify_cursor` 只有一行，记读到哪条时间线。
  - `Notifier.run()`：读游标之后最多 `BATCH`（500）条，逐条取事件当前状态、调 `route()`；
    `resolved` 时传入之前通知过的团队，`awaiting_manual_resolve` 时传入最近 ack 的人。
    整批写记录 + 推进游标是**一个事务**；提交后才写 JSONL 文件（`ALERT_TRIAGE_NOTIFICATIONS`）
    和日志。表是真相，文件是输出：提交后、写文件前崩溃，文件会少几行。
  - 在 `runner.step()` 里跑，drain、tick 之后；出错记 `errors`、不让循环停下，下一片重做同一批。
    还有积压时 step 返回 True，循环不等待。
  - `/health` 的 `notify`：`sent_by_level`、`suppressed_by_reason`。`report` 命令列出每个事件的通知。
- **两个增量**：N1 团队归属 + 路由纯函数；N2 通知器（游标、`notifications` 表、JSONL 文件、
  接进 runner、/health 计数）+ 场景测试补通知断言 + `report` 输出通知。

## 不做

- 不改事件、不写时间线；不写 SQL（经 repository 层）。
- 不接真实渠道（邮件、短信、PagerDuty）；不做值班轮换、调班（只到团队）。

## 必测边界

- 级别映射 P1–P4；子事件 opened 只发 info；hold 开的事件是 ticket；没有归属的服务落到兜底团队
- 升级：ticket -> page 发、page -> page 不发、子事件 / flapping 抑制
- 重开：按级别、flapping 抑制、子事件 info；静默期内 flap 抑制
- flapping：标记发 info、持续提醒按事件级别、子事件 info
- 待人工确认关闭：ticket 给 owner 团队，消息里有 ack 的人
- resolved：给通知过的团队，没通知过不发；不通知的条目返回 None（不是抑制）
- 通知器：没有新条目什么都不做；每条时间线只处理一次（游标）；不需要通知的只推进游标；
  批中途失败什么都不留、重试后完整；重启后从游标继续；积压分批；文件只写发出的通知
- 场景：storm 只 page 一次；cascade 根因 page、子事件 info 给各自团队；反序 cascade 三次 page
  （不换根的代价）；flapping 只有开、标记、提醒、关闭四条，其余按原因抑制；
  slow-burn 先 ticket 后 page；症状挂到根因下后升级被抑制
- 团队归属：没有归属的服务落到兜底团队；每一种非法文件（未知 / 缺少字段、版本号、团队表为空、
  兜底团队不存在、服务属于两个团队、服务列表重复 / 为空 / 不是列表）；服务顺序不算改内容
