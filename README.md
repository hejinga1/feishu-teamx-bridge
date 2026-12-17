# 飞书—TeamX 数字员工桥接服务

公司内网自托管的通用连接服务：把飞书私聊消息、群聊 `@机器人` 消息及附件，转交给 TeamX（Multica）中的数字员工或数字团队，并把执行结果和产物文件回传到原飞书会话。

## 已实现

- 飞书 Webhook：URL challenge、v1/v2 事件格式、签名校验、AES-CBC 加密事件、消息去重。
- 私聊与群聊 `@机器人`；群聊按真实机器人 `open_id` 识别，不靠显示名称猜测。
- 文本、文件、图片、富文本消息解析；附件下载、大小/类型校验、SHA-256 记录。
- TeamX 单数字员工 Chat Session，以及数字团队 Issue 分派。
- 真实附件上传到 TeamX；部分上传失败后重试复用已上传附件 ID。
- 团队 Issue 响应丢失时，按任务标记找回已有 Issue，避免重复创建。
- 后台异步轮询、失败重试、飞书文本/文件结果回流。
- 管理 API 和中文管理页面：连接配置、员工/团队发现、任务记录、审计日志。
- SQLite 持久化；密钥使用 AES-GCM 加密保存；支持 Docker Compose 部署。

## 技术栈

Python 3.12 · FastAPI · httpx · SQLite · cryptography · 原生 HTML/JavaScript

## 本地运行（Windows PowerShell）

在项目目录 `D:\feishu-teamx` 中执行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run_dev.ps1
```

脚本会创建 `.venv`、安装依赖、生成 `.env` 并启动 `http://127.0.0.1:8080`。

然后打开管理页：

```text
http://127.0.0.1:8080/admin/
```

登录令牌位于本地 `.env` 的 `BRIDGE_ADMIN_TOKEN`，不要把该文件发给他人。

## Docker 内网部署

在有 Docker 的服务器上：

```bash
cp .env.docker.example .env
# 编辑 .env，填入 BRIDGE_ENCRYPTION_KEY、BRIDGE_ADMIN_TOKEN、BRIDGE_PUBLIC_BASE_URL
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8080/health
```

密钥可用以下命令在本机生成：

```bash
python scripts/generate_key.py --output .env
```

**注意**：`BRIDGE_ENCRYPTION_KEY` 一旦开始使用，不要随意更换，否则无法解密数据库里的飞书/TeamX 凭证。请随数据库一起备份并妥善保管。

## 使用前配置

1. 在管理页填写 TeamX 服务地址、工作区 ID、PAT，以及默认数字员工或数字团队 ID。
2. 点击“测试连接并发现员工/团队”，确认 PAT 可访问目标工作区。
3. 展开“飞书应用”，填写 App ID、App Secret、Verification Token、Encrypt Key。
4. 勾选“测试连接时自动获取机器人身份”，服务会调用 `/bot/v3/info` 保存机器人 `open_id`。
5. 保存后，把管理页显示的 Webhook 地址填入飞书事件订阅。
6. 在飞书开发者后台开通消息接收、消息内容读取和文件读取相关权限，发布应用版本。

详细步骤见：

- `docs/feishu-setup.md`
- `docs/teamx-setup.md`
- `docs/api.md`

## 数字员工自助安装

把项目 ZIP 发给 TeamX 数字员工后，它会读取 `ONBOARDING_FOR_AGENT.md` 并执行：

```bash
python -m app.onboard doctor
python -m app.onboard install
python -m app.onboard start --background
python -m app.onboard status
```

这些命令跨 Windows、macOS、Linux。数字员工可以自动检查环境、创建虚拟环境、安装依赖、生成本机密钥、启动服务并诊断问题；飞书应用注册、授权和密钥填写仍由用户在本机浏览器完成。

详细边界见 `AGENTS.md`、`ONBOARDING_FOR_AGENT.md` 和 `docs/agent-onboarding.md`。

## 当前边界

- 单公司内网版只允许一个飞书—TeamX 连接；不同公司使用独立实例。
- 多会话连续对话尚未复用 TeamX Session：当前每条飞书消息创建独立任务，避免不同飞书用户之间串上下文。
- TeamX 产物文件回传依赖 Issue 响应中可下载的 `result_files` / `attachments` / `output_files` 字段；若部署版本不返回这些字段，仍会回传文本结果。
- 服务仅监听内网。不要直接暴露到公网；需要外部访问时应经公司 VPN、反向代理或堡垒机。
- 当前测试均为模拟服务验证；真实飞书与 TeamX 联调需要有效凭证和用户明确授权。

## 测试

```powershell
.venv\Scripts\python.exe -m pytest
```

当前覆盖：签名/解密、消息解析、连接配置与密钥隐藏、Webhook 去重与访问控制、群聊@识别、员工/团队路由、附件下载与上传、结果回传、Issue 幂等恢复、产物 URL 安全、重试与健康检查。
