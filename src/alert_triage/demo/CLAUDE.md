# demo 模块

服务自带的演示页面：在浏览器里发场景、手动发单条告警、实时看事件 / 守恒 / 通知，
并做人工操作。给 demo 和评审用，让人不读测试也能"摸到"引擎的行为（协作记录第 26 条）。

## 设计（Colin 采纳的推荐）

- **页面**：`GET /demo`，一个 HTML 文件（`static/index.html`），原生 JavaScript，不用框架、
  不从 CDN 加载任何东西：没有构建步骤、没有新依赖、断网也能演示。随包打包（pyproject 的
  package-data），Docker 里也能用。**页面没有业务逻辑**，只调现有接口、展示结果。
- **场景怎么发**：服务端排时间表，浏览器按时发。
  - `GET /demo/scenarios`：可选场景（名字、说明、请求数、时长）。
  - `GET /demo/scenarios/{name}?speed=20`：用生成器和 `scaled()`（和 `send --speed` 同一套）、
    以"现在"（注入的 Clock）为起点渲染每一步：`at_seconds`（相对开始）、接入路径、请求体。
  - 浏览器按 `at_seconds` 把请求逐条 POST 到真实的接入接口：告警走完整链路（接入、幂等、指纹、
    关联、通知），页面只是代替了 `send` 命令。
  - 可选场景：storm、cascade、cascade-reversed（演示人工挂接）、cascade-storm（全链路风暴，最复杂）、slow-burn。flapping 不做实时
    （要 90 分钟），用 `report` 展示（Colin 的决定）。速度默认 20，范围 1–100。
- **手动发单条告警**：表单按 generic 格式 POST 到 `/alerts/generic?source=demo-form`。
- **实时面板**（每秒轮询）：事件列表（`GET /incidents`）、`/health` 的守恒等式、队列深度、
  按原因的抑制数、通知流（`GET /notifications`，api 模块新增的只读接口，按时间倒序）。
- **清空数据**：当初不做（没有鉴权的删除接口风险太大），之后 Colin 决定加上，用开关关住，见 R1。
- 和其他接口一样没有鉴权，只用于本地演示（README 写明）。

## 增量

- D1：页面骨架、场景按钮和速度、手动告警表单、实时面板（事件、守恒、抑制、通知）；
  接口 `/demo`、`/demo/scenarios`、`/demo/scenarios/{name}`、`/notifications`。
- D2（已完成）：点事件行打开详情（时间线、成员、子事件）；按钮 ack、resolve、手动重开、RCA 草稿；
  人工挂接（候选 = 其他没关闭的根；时间线里有"疑似更上游根因"时预选最近的那个）；拆分（勾选成员，
  最多显示 200 个）。操作人取页头的 "Acting as"。
  - 按钮只按状态开关，最终是否允许由服务端判断：409 / 422 的原因原样显示，页面不复制规则。
  - 详情每秒刷新，但成员表和挂接下拉框只在内容变化时重画：否则勾选和打开的下拉框会被刷新打断。
- comment：详情里一个输入框，下一次人工操作时一起发出，成功后清空；时间线单独一列 Comment。
  之后加了 "Add comment" 按钮（api C1）：单独提交，输入框为空时不可用；两种用法都保留（Colin 的决定）。
- 场景说明（Colin 要求，给评审看）：每个场景下面两行，"Tests"（测的是哪条设计）和 "Look for"（在页面上看哪里），
  在 `routes.py` 的 `PURPOSES` 里，由 `/demo/scenarios` 一起返回。每一句都和 `tests/scenario` 的断言核对过，
  不能比引擎实际做的多（反序级联写明三个事件各 page 一次）。列表下面一行说明 flapping 为什么不在这里、怎么看。
- Group 列（Colin 要求）：子事件 "child of INC-x"、有子事件的根 "root of N"、其余 "standalone"，不留空白。
  N 按列表里拿到的事件数（`GET /incidents` 默认最新 100 个）；演示的数据量下就是全部。
- U1 解除挂接：子事件详情里一个 "Unlink from INC-x" 按钮（api U1）。
- R1 清空演示数据（Colin 决定加上，2026-12-11）：`POST /demo/reset`，请求体 `actor`。
  - 开关 `ALERT_TRIAGE_DEMO_RESET`（1 / true / yes），默认关闭：关着时接口 404、按钮不显示
    （`/demo/scenarios` 返回 `reset_enabled`）。`docker-compose.yml` 里打开，Compose 是演示部署。
  - 库（`storage/demo.py`）：一个事务清空告警、事件、时间线、通知、通知游标、接入计数，自增序号归零
    （又从 INC-1 开始）。**规则版本历史保留**：它保证同一个版本号永远指同一份规则（根目录第 13 条）。
  - 内存：关联队列和待定指纹（`engine.forget()`）、接入速率、错误计数一起清零；/health 归零且守恒成立。
    和关联循环同一个线程，不会清到一半又处理告警。
  - 通知输出文件是追加写的日志，不动；清空本身记一条日志（谁清的、每张表删了多少行）。
  - 页面：先 confirm，再停掉还没发完的场景（否则旧场景的请求会发进新库），再清空、关掉详情。

## 不做

- 不写 SQL、不改事件（人工操作调 api 模块的接口）；页面里不复制任何关联 / 路由规则。
- 不做登录、不做 flapping 实时演示；清空数据只在开关打开时存在，生产环境绝不能打开。

## 必测边界

- 时间表：偏移按速度缩放、请求体时间从"现在"开始、按 `at_seconds` 排序；速度边界（0、101 -> 422）；
  未知场景 404；flapping 不在列表里
- `/notifications`：空、倒序、limit、非法 limit 422
- `/demo` 返回 HTML，页面引用的接口都存在
- 页面的 JavaScript 没有自动化测试：每个增量用浏览器实际跑 storm 和 cascade，截图确认
- 清空数据：开关关着 404 且什么都不删；开关取值；各表清空、/health 归零且守恒、下一个事件是 INC-1 且照常通知、
  队列里的告警一起丢掉且不报错、规则历史保留；422 且什么都不删；按钮先确认、先停发送；Compose 打开开关
