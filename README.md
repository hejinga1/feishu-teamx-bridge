# 飞书—TeamX 数字员工桥接服务

个人本地运行的通用连接服务：每个用户在自己的电脑上启动一个独立实例，把飞书私聊消息、群聊 `@机器人` 消息及附件转交给 TeamX（Multica）中的数字员工或数字团队，并把执行结果和产物文件回传到原飞书会话。

> v0.3.4 起默认使用飞书 WebSocket 长连接。v0.3.0–v0.3.3 已作废；v0.2.0 仅支持 Webhook，不适合作为个人电脑本地接入版本。

## 已实现

- 飞书 Webhook：URL challenge、v1/v2 事件格式、签名校验、AES-CBC 加密事件、消息去重。
- **飞书 WebSocket 长连接（默认）**：本机主动连接飞书，无需公网 IP、端口映射或 Webhook 地址。
- 保留 Webhook 模式，仅用于兼容旧版部署，不是本机运行推荐方式。
- 私聊与群聊 `@机器人`；群聊按真实机器人 `open_id` 识别，不靠显示名称猜测。
- 文本、文件、图片、富文本消息解析；附件下载、大小/类型校验、SHA-256 记录。
- TeamX 单数字员工 Chat Session，以及数字团队 Issue 分派。
- 真实附件上传到 TeamX；部分上传失败后重试复用已上传附件 ID。
- 团队 Issue 响应丢失时，按任务标记找回已有 Issue，避免重复创建。
- 后台异步轮询、失败重试、飞书文本/文件结果回流。
- 管理 API 和中文管理页面：连接配置、员工/团队发现、任务记录、审计日志。
- SQLite 持久化；密钥使用 AES-GCM 加密保存；支持 Docker Compose 部署。

## 技术栈

Python 3.12 · FastAPI · httpx · SQLite · cryptography · lark-oapi · 原生 HTML/JavaScript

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

## 可选：本机 Docker

在有 Docker 的个人电脑上（可选）：

```bash
test -f .env || cp .env.docker.example .env
# 编辑 .env，填入 BRIDGE_ENCRYPTION_KEY、BRIDGE_ADMIN_TOKEN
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
3. 展开“飞书应用”，选择“WebSocket 长连接”，填写 App ID、App Secret；Verification Token、Encrypt Key 仅 Webhook 模式需要。
4. 勾选“测试连接时自动获取机器人身份”，服务会调用 `/bot/v3/info` 保存机器人 `open_id`。
5. 飞书事件订阅选择“使用长连接接收事件”，添加 `im.message.receive_v1`；保存后确认管理页显示“飞书长连接：已连接”。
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

- 每个实例只允许一个飞书—TeamX 连接；每个用户使用自己的凭证、数据库和附件目录，互不共享。
- 多人使用请分别安装，不要把本项目改成共享服务器或共用数据库。
- 每条飞书消息创建独立任务，避免不同飞书用户之间串上下文；连续多轮会话尚未实现。
- TeamX 产物文件回传依赖 Issue 响应中可下载的 `result_files` / `attachments` / `output_files` 字段；若部署版本不返回这些字段，仍会回传文本结果。
- 服务入口默认只监听 `127.0.0.1`，不直接暴露到公网。本机长连接只需主动访问飞书，无需入站端口。
- 停止服务时，先通过本机受控接口停止接收新消息，再按顺序排空已接收消息；收尾统一限时约 30 秒。超时后保留服务、在途回调和队列，`stop` 返回失败并非零退出码；稍后重试会继续排空，排空成功前不退出。认证失败不会强杀进程。Windows 强制结束主进程后，子进程通过父进程监控自动退出，已实测通过。
- Docker 镜像默认监听容器回环；Compose 在隔离容器内使用网桥监听，但只发布到宿主机 `127.0.0.1:8080`。
- 飞书 App Secret 通过本机专用管道传给 SDK 子进程，不出现在命令行参数中。
- SDK 首次连接失败或 30 秒内未就绪会显示明确错误；监督重连采用有上限的退避，启动失败不会留下无法恢复的失效实例。
- 自动化测试和真实子进程启动/错误上报已验证；真实飞书消息与 TeamX 任务联调仍需有效凭证和用户明确授权。

## 测试

```powershell
.venv\Scripts\python.exe -m pytest
```

当前覆盖：长连接子进程启动/停止/重启/错误回报、凭证管道传递、消息顺序收尾、队列上限、官方 SDK 事件转换、签名/解密、消息解析、连接配置与密钥隐藏、Webhook 去重与访问控制、群聊@识别、员工/团队路由、附件下载与上传、结果回传、Issue 幂等恢复、产物 URL 安全、重试与健康检查。
