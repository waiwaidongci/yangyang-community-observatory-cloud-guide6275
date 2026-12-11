# 东台讲解课讲义批次（Lecture Handout Batches）

引文服务在原有天气观测引文能力之上，新增“讲义批次”编排：教务在**已经可以签发的开放答复**
（`find-observatory-deck-guide` 中 `decision.issuable=true` 的答复，或直接提供带档号与原话的
引文）上，为一批场次编制讲义；每场按固定的讲解员出场次序领取属于自己的讲稿，并可凭签发号
回读领走时的整份快照。

所有新动作都注册在 `service/domain/workflow.py` 的 `ACTIONS` 中，与既有动作一样经
`POST /v1/actions/{action}`、`python3 -m service {action}` 或
`Application.dispatch(...)` 调用；请求/响应均为 JSON，错误仍为
`{"error":{"code","message"}}` 与既有 HTTP 状态约定。

## 领域规则

- 一场有 `n` 位讲解员，就有 `n` 个点位；讲解员次序固定，每人讲一个自己会讲的点位，
  每个点位恰好出现一次。一种可行的“排法”就是一个完美匹配；任意一位讲解员换点位，
  即算另一种排法。
- 同一批的人员、能力与引文相同，场次编号由 `sessions`（整数或字符串均可，如
  `[1..24]`）或 `session_count` 给出。
- 每种可行排法在本批出现的场数必须相同：`session_count = arrangement_count * share`。
  - 没有任何完美匹配 → `422 lecture_no_arrangement`（预览返回
    `feasible:false` 与 `reason`，含无人可讲的人、未覆盖点位、Hall 违例子集）。
  - 场数不能被排法数整除 → `422 lecture_balance_indivisible`（预览给出
    `remainder`）。
- 版本（`version`）保存当时的能力图、排法目录、均衡分配与引文快照；已签发的讲稿
  快照不受后续换版或引文重发影响。

## 主要动作

| 动作（主名；另有别名） | 用途 |
| --- | --- |
| `preview-lecture-batch` | 只计算不落库：排法清单、均衡分配、可分性原因、引文覆盖 |
| `create-lecture-batch` | 建批并签发第一版（默认 `v1`），预生成每场当前稿；同 `batch` 同内容重放，不同内容 `409 batch_conflict` |
| `read-lecture-session` | 按**场号**读**当前稿**（换版或应用换稿方案后即最新） |
| `issue-lecture-script` | 领稿/签发；返回 `issue_no`（签发号）与整份讲稿；支持 `order`（原单）或 `issue`（指定签发号）幂等重试；声明了框架 `Idempotency-Key` 重放 |
| `read-lecture-issue` | 凭**签发号**回读领走的那一份（场号、版本、每人点位、观测原话、档号） |
| `list-lecture-issues` / `list-lecture-batches` / `read-lecture-version` | 审计与浏览 |
| `revise-lecture-version` | 彩排后提交新能力，切新版；再次强制排法可分与均衡，清空当前换稿方案指针 |
| `analyze-lecture-replan` | 对 `max_changes=k`（0..人数）逐档求“最少换稿场数 + 具体场次”，返回完整曲线与 Pareto 前沿 |
| `optimize-lecture-replan` | 交两个承受上限 `max_changed_sessions`（剧务，C）与 `max_changes_per_session`（老师，D）；返回两全方案或按 `priority`（`crew`/`teachers`/`service`）保一头，附 `improvements` 改进余地与逐场新稿，落库 `plan_id` |
| `apply-lecture-replan` | 采纳某 `plan_id` 为该批当前稿；此后场号读取与无显式 `plan` 的领稿都走该方案 |

常用别名包括 `plan-lecture-batch`、`get-lecture-script`、`pickup-lecture-script`、
`get-lecture-issue`、`create-lecture-version`、`query-lecture-replan`、
`plan-lecture-replan`、`adopt-lecture-replan` 以及中文动作名
`创建讲义批次`、`按场号读讲稿`、`签发讲义`、`凭签发号回读`、`更新讲义版本`、
`分析换稿方案`、`优化换稿方案`、`应用换稿方案`。

## 输入形状

```json
{
  "batch": "dongtai-winter-24",
  "sessions": [1, 2, 3, 4],
  "people": ["甲", "乙", "丙", "丁"],
  "points": ["东", "西", "南", "北"],
  "capabilities": {
    "甲": ["东", "西", "北"], "乙": ["东", "南"],
    "丙": ["东", "西"], "丁": ["东", "南", "北"]
  },
  "quotes": {"东": "……观测原话……", "西": "……", "南": "……", "北": "……"}
}
```

引文也可以用 `citations`（点位→引文对象或原话字符串）、`observations`
（含 `point/checkpoint`、`quotation`、`archive/document/档号` 的列表）、
`answer`（`find-observatory-deck-guide` 的答复对象）或 `citation_source`
（完整检索请求，`query.words` 允许为空串；服务会调用既有引文服务并要求
`decision.issuable=true`，再按观测记录的 `checkpoint` 与 `(document,digest)`
把档号、标题、原话、`reference` 钉到点位）提供。人员/点位也支持
`{"id":"jia","name":"甲"}` 对象形式，能力可用 id 或显示名引用。

讲稿响应的核心形状：

```json
{
  "batch": "example-four", "version": "v2", "session": 3,
  "arrangement_id": "m3",
  "lines": [
    {"order": 1, "person": "甲", "point": "西", "archive": "bulletin-2",
     "heading": "……", "quotation": "……观测原话……",
     "reference": "……", "citation": {}}
  ],
  "assignments": [{"person": "甲", "point": "西", "quotation": "……"}],
  "schedule": {"甲": {"point": "西", "quotation": "……"}},
  "proof": "sha256……"
}
```

领稿响应额外含 `issue_no` / `issue_id` / `签发号`、`replayed`、`receipt`；
签发号回读返回领稿时的整份快照（`read_kind:"issued_snapshot"`）。

## 四场甲乙丙丁算例的标准答案

初始能力（甲东西北、乙东南、丙东西、丁东南北）按“讲解员固定次序 × 点位目录次序”
DFS 得到 4 种排法，四场各一种，场 1..4 的旧排法依次为：

1. 场1 `(甲东,乙南,丙西,丁北)`
2. 场2 `(甲西,乙南,丙东,丁北)`
3. 场3 `(甲北,乙东,丙西,丁南)`
4. 场4 `(甲北,乙南,丙西,丁东)`

彩排后能力（甲东西南、乙南北、丙东西北、丁南北）仍有 4 种排法，均衡为每场一种。
逐档换稿分析（每档都强制每种新排法恰好使用一次）：

| 每场最多改几人 k | 是否可行 | 最少换稿场数 C | 最大单场改动 D | 必须换稿的场次 |
| --- | --- | --- | --- | --- |
| 0 | 否（只有两对旧排法仍是新排法） | — | — | — |
| 1 | 否（不存在距离为 1 的边） | — | — | — |
| 2 | 是 | 4 | 2 | 1,2,3,4（每场恰好 2 人改） |
| 3 | 是 | 2 | 3 | 3,4（场1、场2保留原排法） |
| 4 | 是 | 2 | 3（最优 tie-break） | 3,4 |

Pareto 前沿为 `(C=2,D=3)` 与 `(C=4,D=2)`。若教务给出的双上限落在两者之间且无法同时
满足（例如 C≤3 且 D≤2），`priority:"crew"` 保 `(2,3)`，`priority:"teachers"`
保 `(4,2)`，默认 `service` 先保换稿场数；返回的 `improvements` 按题面两条判据
（能再少换一场且最大改动不增；或能减轻最大改动且换稿场数不增）给出改进余地。

## 24 场 / 两位讲解员算例与性能

两位讲解员都能读两个点位时恰有 2 种排法；24 场均分即每种 12 场（规范分配按
场号排序后轮转：奇数场 `m0`、偶数场 `m1`）。场号读取与领稿都是预生成 JSON 的
主键读取 + 一次审计写入，本机 HTTP 顺序调用最大约 7 ms，直接分发约 2–5 ms，
满足逐场领稿 150 ms 上限；规划（最小费用流）只在建版/分析时运行，不在回读路径。

## 并发与幂等

- 每次 `dispatch` 在 `BEGIN IMMEDIATE` 事务内完成读版本指针、组装快照与写入，
  SQLite WAL + busy timeout 使并发领稿串行化；两位老师同场并发领稿各自得到
  完整且属于单一版本的整份稿。
- 同一 `order`（原单）重试只产生一个 `issue_no`、一条 `lecture_issues` 记录；
  同 `issue` 签发号重试返回同一快照，内容不同返回 `409 issue_conflict`。
- HTTP 客户端也可使用 `Idempotency-Key`（`issue-lecture-script` 及其别名已声明
  可重放）；键相同而请求体不同返回 `409 request_conflict`。

## 数据边界与测试

表结构见 `service/domain/lecture.py::configure`
（`lecture_batches / lecture_versions / lecture_scripts / lecture_issues /
lecture_replans`）。领域引擎为纯函数，可直接 `from service.domain.lecture import
enumerate_arrangements, replan_curve, optimize...` 调用；`service.domain.lectures`、
`handout`、`courses`、`dongtai` 为同名再导出兼容模块。

回归测试：`tests/test_lecture.py`（20 个用例，覆盖上述算例、150 ms、并发、
幂等、版本快照，以及用 `fixtures/intake.json` 真实引文服务复现
“24 次空词查询首条观测为公园边；互换两份观测档号后首条变为山脊”的故事）。
运行：`python3 -m unittest` 或 `pytest -q`。
