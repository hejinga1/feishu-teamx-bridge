# 数字员工自助安装流程

本文面向 TeamX/Multica 中的安装引导数字员工，也适用于管理员手工安装。

## 0. 确定安装位置

不要把服务安装到 TeamX 临时任务工作目录。先询问用户要把服务安装到**其本人电脑**的哪个固定目录：

> 请告诉我一个固定安装目录。Windows 例如 `D:\apps\feishu-teamx`，Linux 例如 `/opt/feishu-teamx`。不要使用临时任务目录。

没有答复时，可以使用用户主目录下的 `feishu-teamx-bridge`，但必须说明这是默认位置。每个用户使用独立目录、独立 `.env`、独立数据库和附件目录。

## 1. 获取项目

如果项目作为 TeamX 任务附件上传，使用 TeamX CLI 下载真实附件：

```bash
multica attachment download <attachment-id> -o ./attachments
```

先确认附件 ID 来自当前任务，不能猜测。下载后检查 ZIP 成员，排除 `.env`、数据库、虚拟环境、缓存和密钥文件，再解压到安装目录。

## 2. 环境检查

在解压后的项目根目录执行：

```bash
python -m app.onboard doctor
```

检查项：

- Python 3.12+
- pip 或 venv 可用
- 当前目录可写
- 默认端口 8080 是否占用
- 数据库路径和附件目录
- Docker 是否存在（仅提示，不强制）

 doctor 不读取或输出 `.env` 中的密钥值。

## 3. 安装

```bash
python -m app.onboard install
```

命令会：

1. 创建 `.venv`（已存在则复用）；
2. 安装 `requirements.txt`；
3. 若 `.env` 不存在，生成随机 `BRIDGE_ENCRYPTION_KEY` 和 `BRIDGE_ADMIN_TOKEN`；
4. 创建数据和附件目录；
5. 输出管理令牌的**本机文件路径**，不在终端打印令牌本身。

重复执行安全：已有 `.env` 时跳过生成，不覆盖用户配置。

## 4. 启动

```bash
python -m app.onboard start
```

该命令在前台运行服务。数字员工应使用后台方式启动，并记录 PID：

```bash
python -m app.onboard start --background
```

健康检查：

```bash
python -m app.onboard status
```

停止：

```bash
python -m app.onboard stop
```

`stop` 通过带管理令牌的本机接口请求优雅关机：先停止接收新消息，再按顺序处理本地队列，消息收尾统一限时约 30 秒。认证失败或收尾超时会明确报告，不会强杀进程；超时后服务保留运行，在途回调和队列不会丢失，命令返回非零退出码，稍后重试会继续排空，排空成功前不退出。只有旧版服务没有关机接口时才使用兼容信号停止。

不要杀死用户已有的其他 Python 进程；只操作本项目记录的服务。

## 5. 引导用户配置

打开管理页：

```text
http://127.0.0.1:8080/admin/
```

让用户在**自己的浏览器**中输入 `.env` 文件里的 `BRIDGE_ADMIN_TOKEN`。数字员工不要索取或读取该令牌。

管理页填写顺序：

1. TeamX 地址、PAT、工作区 ID；
2. 默认数字员工或数字团队 ID；
3. 点击“测试连接并发现员工/团队”；
4. 展开“飞书应用”，选择“WebSocket 长连接”，填写 App ID 和 App Secret；
5. 获取机器人 `open_id`；
6. 保存连接，确认页面显示“飞书长连接：已连接”；
7. 飞书事件订阅选择“使用长连接接收事件”，添加 `im.message.receive_v1`；
8. 私聊发送“你好”，观察任务记录。

## 6. 飞书注册引导

数字员工应逐步解释，不要一次倾倒整份文档：

1. 用户登录 `https://open.feishu.cn/`。
2. 创建企业自建应用并开启机器人。
3. 开通消息接收、消息内容读取、文件读取、发送消息、上传文件权限。
4. 根据管理页模式选择：
   - 默认长连接：选择“使用长连接接收事件”；
   - 旧版 Webhook：填入管理页显示的地址。
5. 添加 `im.message.receive_v1`。
6. 长连接模式确认管理页显示已连接；旧版 Webhook 模式才需要填写 Verification Token、Encrypt Key 并完成 Challenge。
7. 发布应用版本，等待企业管理员审核。

飞书后台的 App Secret 只允许用户粘贴到本机管理页，不允许粘贴到 TeamX 聊天。

## 7. 联调

先做只读或无害测试：

- TeamX 员工/团队发现；
- 飞书长连接显示“已连接”；
- 机器人身份获取；
- 私聊发送“你好”，观察任务记录；
- 群里@机器人发送“你好”；
- 群里不@机器人，确认被忽略。

创建真实 Issue、上传业务附件前，再次向用户确认。

## 8. 网络边界

- 长连接模式：服务主动访问飞书，个人电脑无需公网 IP 或入站端口。
- `127.0.0.1` 只表示运行服务的这台机器。
- Webhook 模式下，飞书云平台通常无法访问用户电脑或纯内网服务器的回环地址，需要公司网关、VPN、专线或管理员批准的回调映射。
- 不要把管理页和 Webhook 直接暴露到公网。
- 如果 Webhook 部署在 Docker 中，地址应填写宿主机可达地址，而不是容器内的 `127.0.0.1`。

## 9. 诊断与回执

```bash
python -m app.onboard doctor
python -m app.onboard status
```

诊断输出不得包含密钥。完成后按 `ONBOARDING_FOR_AGENT.md` 的格式回执，只列安装目录、服务状态、管理页地址、长连接状态和下一步。
