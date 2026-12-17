# 交付说明

## 给 TeamX 数字员工

把 `feishu-teamx-bridge-v0.2.0.zip` 作为附件发送，并说：

> 请读取 ONBOARDING_FOR_AGENT.md，先询问我要把服务安装到什么固定目录，再执行环境检查、安装、启动和健康检查。不要读取或展示我的 .env，不要索要密钥，不要创建真实 TeamX Issue。完成后给我管理页和 Webhook 地址，并引导我注册飞书应用。

## 交付包内容

- 完整服务源码和测试
- `AGENTS.md`：数字员工行为边界
- `ONBOARDING_FOR_AGENT.md`：数字员工安装入口
- `docs/agent-onboarding.md`：详细自助安装流程
- 跨平台命令：`python -m app.onboard doctor|install|start|status|stop`
- Docker Compose 配置与部署文档

## 不包含

- `.env` 或任何真实密钥
- SQLite 数据库和附件
- Python 虚拟环境
- Git 历史
- 测试缓存和构建缓存

## 安装后需要用户完成

1. 在本机浏览器打开管理页；
2. 使用 `.env` 中的 `BRIDGE_ADMIN_TOKEN` 登录；
3. 填写 TeamX 服务地址、PAT、工作区和员工/团队 ID；
4. 创建飞书自建应用并填写应用凭证；
5. 把管理页显示的 Webhook 地址填入飞书事件订阅；
6. 完成 Challenge 验证；
7. 经用户确认后，再做真实任务联调。

## 验证

- 31 项自动化测试通过；
- Ruff 静态检查通过；
- Windows 独立目录安装、首次配置生成、重复安装保留配置、后台启动、健康检查、管理页访问和停止服务已实际跑通；
- 真实飞书/TeamX 联调仍需有效凭证和用户授权。
