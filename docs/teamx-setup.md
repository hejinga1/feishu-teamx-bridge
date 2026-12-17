# TeamX 配置

## 1. 访问材料

需要：

- TeamX 服务地址，例如 `https://teamx.example.com`；
- PAT（Settings → API Token）；
- 工作区 UUID；
- 默认数字员工 UUID，或默认数字团队 UUID。

服务地址与 Token 都在管理页填写。非本机地址强制 HTTPS；Token 与飞书回调凭证均加密保存，不会通过状态接口返回。

## 2. 账号与权限

当前 TeamX PAT 按账号级凭证处理，未确认存在仅聊天/仅 Issue 的细粒度权限。建议：

- 使用专门的服务账号；
- 只加入必要工作区；
- 使用短期 Token；
- 联调完成后吊销。

空的工作区/员工/团队列表不是有效配置。先确认账号确实能看到目标资源。

## 3. 单数字员工模式

`route_mode = agent`：

1. `POST /api/chat/sessions`
2. 附件逐个 `POST /api/upload-file`
3. `POST /api/chat/sessions/{id}/messages`
4. 轮询 `GET /api/chat/sessions/{id}/messages`
5. 只取当前 `task_id` 的 assistant 消息作为结果

每条飞书消息创建独立任务，避免不同发送人串上下文。

## 4. 数字团队模式

`route_mode = squad`：

1. 附件逐个上传；
2. `POST /api/issues`，携带：
   - `assignee_type: "squad"`
   - `assignee_id: <squad UUID>`
   - `attachment_ids: [...]`
3. 轮询 `GET /api/issues/{id}`
4. 完成后回传结果文本

Issue 描述带 `BRIDGE_TASK_V1:<任务ID>` 标记。如果创建成功但响应丢失，重试会按工作区查询并复用已有 Issue，避免重复创建团队任务。产物下载地址只允许与所配置 TeamX 服务同源、同端口的 HTTPS 地址，防止 SSRF。

数字团队内部的继续分派由 TeamX 负责，连接服务不复制或模拟其调度逻辑。

## 5. 附件限制

- TeamX 单文件上限按已核实契约为 100 MiB。
- 本服务默认最多 10 个附件、单文件 100 MiB。
- 可通过环境变量调整，但不应超过 TeamX 实际限制。
- 文件类型白名单在 `.env` 中配置。

## 6. 验证

管理页“测试连接并发现员工/团队”会调用：

```text
GET /api/me
GET /api/agents?workspace_id=...
GET /api/squads
```

只有返回真实账号、工作区资源和目标 ID 匹配，才视为连接可用。
