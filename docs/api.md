# API

除健康检查和飞书 Webhook 外，所有 `/admin/api/*` 接口均要求：

```text
Authorization: Bearer <BRIDGE_ADMIN_TOKEN>
```

## 健康检查

```http
GET /health
```

## 飞书消息接收

默认使用 WebSocket 长连接，不需要 HTTP 回调地址。连接使用官方 `lark-oapi` SDK，在独立子进程中运行，主服务通过本机管道接收事件。

```http
POST /webhook/feishu/{connection_id}
Content-Type: application/json
X-Lark-Request-Timestamp: ...
X-Lark-Request-Nonce: ...
X-Lark-Signature: ...
```

以上接口仅用于兼容旧版 Webhook 模式；当连接配置为 `websocket` 时返回 HTTP 409。

## 长连接状态

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/api/feishu/status` | 返回 `mode`、`ready`、`process_alive` 和错误原因 |
| POST | `/admin/api/feishu/restart` | 停止并重新启动当前长连接 |
| POST | `/admin/api/shutdown` | 仅本机、需管理令牌；排空已接收消息后请求优雅关机，未排空时返回 `409` 且不退出 |

## 连接

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/api/connections` | 连接列表，不返回密钥 |
| POST | `/admin/api/connections` | 创建唯一连接 |
| PATCH | `/admin/api/connections/{id}` | 更新配置；空密钥表示保持原值 |
| DELETE | `/admin/api/connections/{id}` | 删除无执行中任务的连接 |
| POST | `/admin/api/connections/{id}/test` | 验证 TeamX 并发现员工/团队 |
| POST | `/admin/api/connections/{id}/test-candidate` | 验证候选 TeamX 地址/凭证 |
| POST | `/admin/api/connections/{id}/discover-bot` | 获取并保存飞书机器人 open_id |

创建连接示例：

```json
{
  "name": "研发飞书机器人",
  "teamx_base_url": "https://teamx.example.com",
  "teamx_token": "<PAT>",
  "teamx_workspace_id": "<workspace UUID>",
  "feishu_app_id": "cli_xxx",
  "feishu_app_secret": "<secret>",
  "event_type": "websocket",
  "feishu_verification_token": "<only for legacy webhook>",
  "feishu_encrypt_key": "<key>",
  "feishu_bot_open_id": "ou_xxx",
  "default_agent_id": "<agent UUID>",
  "default_agent_name": "仿真工程师",
  "route_mode": "agent",
  "allowed_chat_ids": [],
  "allowed_open_ids": [],
  "is_active": true
}
```

团队路由将 `route_mode` 改为 `squad`，并填写 `default_squad_id`、`default_squad_name`。

## 任务

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/admin/api/tasks?limit=50&offset=0&status=` | 任务列表 |
| GET | `/admin/api/tasks/{id}` | 任务详情与附件元数据 |
| POST | `/admin/api/tasks/{id}/retry` | 重试失败任务；回传失败时仅重试回复 |
| POST | `/admin/api/tasks/{id}/retry-reply` | 仅重试飞书结果回传 |
| GET | `/admin/api/tasks/{id}/attachments/{attachmentId}` | 下载原始附件 |
| GET | `/admin/api/events?limit=100` | 审计日志 |

## 状态流转

```text
received → dispatching → running → completed
                  │          │
                  └────┬─────┘
                       ▼
              retry_wait / failed
```

`completed` 且 `error_code = REPLY_FAILED` 表示 TeamX 已执行成功，但飞书结果回传失败。此时重试回复不会重新创建 TeamX 任务。
