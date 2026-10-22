# Garmin → COROS 本地同步

将 Garmin 运动同步到 COROS，支持国际区 Personal API、国区 Garth、多账号隔离、并发处理和失败重试。
在 macOS 或 Linux 上通过 `run_sync.sh` 运行。

## 安装与配置

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
./run_sync.sh --init-config
```

编辑生成的 `config.local.json`，按模板填写账号并启用需要同步的组。
国际区模板使用 `personal_api`，国区模板使用 `garth`。Personal API Key 直接填写到本组
`garmin.api_key`，与其他凭据一起保存在已忽略的本地配置中，`config.example.json` 保持为空凭据模板。
字段说明及旧账号迁移见 [配置指南](docs/configuration.md)。

国际区在 [Garmin Connect](https://connect.garmin.com/app/settings/personalApiToken) 创建个人 Key，
填入 `config.local.json` 的 `garmin.api_key`，然后检查认证：

```bash
./run_sync.sh --account account_a --check-auth
```

无需设置环境变量、Garmin 密码或 token 盐；`garmin.email` 用于关联现有同步进度。
核对检查输出的最近运动 ID 确实属于目标账号后再同步。
国区和兼容旧配置的 Garth 依赖可单独安装：

```bash
.venv/bin/python -m pip install -r requirements-garmin-legacy.txt
```

## 同步

```bash
./run_sync.sh --list
./run_sync.sh
./run_sync.sh --account account_a --headless-only
```

Personal API 直接使用 Key 换令牌，同步期间按需更新令牌；Key 失效时提示更换。
Garth 默认先尝试无头同步；认证失败时打开浏览器刷新 token，再重试当前组。
`--headless-only` 适合不弹浏览器的运行方式。
需要浏览器登录时自动检查并安装 Playwright 和 Chromium；验证码或 MFA 在浏览器中手工完成。

每组的数据库和运动文件保存在 `db/accounts/ID/`。Garth 还保存加密 token；
Personal API 访问令牌只存于当前进程内存中。
失败记录会在后续运行中重试；新任务与失败重试共享批次额度，连续失败会延后重试。
下载缓存校验后可供失败任务复用，导入和进度记账成功后删除；不要删除进度目录。
并发、完整扫描、代理、token 刷新及账号变更规则见 [配置指南](docs/configuration.md)。

登录、网络和上传问题见 [排障指南](docs/troubleshooting.md)。

## 参与开发

项目结构、离线测试命令、代码风格与提交要求见 [仓库贡献指南](AGENTS.md)。
模块职责与调用关系见 [架构说明](docs/architecture.md)。

## 致谢

Garmin 模块源自 [yihong0618/running_page](https://github.com/yihong0618/running_page)。
