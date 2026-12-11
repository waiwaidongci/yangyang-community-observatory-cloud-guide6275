# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

业务动作以 `GET /v1/actions` 的清单为准。除既有天文台引文动作外，服务内置东台讲解课
讲义批次动作（`create-lecture-batch`、`preview-lecture-batch`、
`read-lecture-session`、`issue-lecture-script`、`read-lecture-issue`、
`revise-lecture-version`、`analyze-lecture-replan`、`optimize-lecture-replan`、
`apply-lecture-replan` 及别名），输入输出与算例见 [LECTURE.md](LECTURE.md)。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。
