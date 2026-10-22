# 模块职责与调用关系

```text
run_sync.sh → sync_accounts.py → worker.py → sync/service.py
                   │                            ├─ sync/repository.py
                   ├─ account_config.py          ├─ GarminClient → com/ 或 cn/
                   └─ account_state.py           └─ sync/transfer.py
                                                       ├─ ArchiveCache
                                                       └─ coros/importer.py
                                                              ├─ oss/factory.py
                                                              └─ CorosClient
```

`run_sync.sh` 只选择解释器并转发参数。调度器读取多账号 JSON、校验所选账号、准备依赖，
持有账号状态锁并启动独立 worker；凭据通过该组的子进程环境传递，日志统一脱敏。
API Key 可直接填写在本地 JSON，环境变量引用只是兼容选项。

`worker_config.py` 在进程边界将传入值转换为 `WorkerSettings`，包含 Garmin、COROS、
同步选项和 `StatePaths`。业务层接收配置对象，状态目录不依赖模块导入时的环境。
`worker.py` 负责运行模式、Garth 认证失败后的浏览器刷新及一次重试。
浏览器刷新完成后会重新载入内存会话，Personal API 不进入浏览器恢复流程。

`sync/service.py` 负责扫描、准备上传、提交有界并发任务、主线程记账和结果汇总。
`sync/transfer.py` 负责单条运动的下载与导入，单独限制下载并发；缓存经过 ZIP CRC 校验，
使用临时文件原子替换。导入和数据库提交成功后才清理缓存，失败保留以供重试。
缓存校验通过不代表 COROS 已接受该运动，导入结果仍由 COROS 客户端判断。

`sync/repository.py` 使用显式数据库路径，集中处理建表、旧结构升级、去重和任务状态。
`activity_id` 有唯一索引，重复旧记录中成功状态优先；新任务与到期重试各保留半批额度。
单次最多处理 1000 条，首次失败允许立即重试，连续失败指数退避，最长 24 小时。
认证恢复可立即重试；扫描检查点与上传状态独立。

Garmin 工厂统一创建后端，`GarminClient` 负责公共分页，后端接口只涉及认证、列举和下载。
`com/` 使用 Personal API；`cn/` 使用 Garth，并兼容旧国际区 Garth 配置。
国区浏览器逻辑拆为 `browser_login.py`（页面交互）、`oauth.py`（参数获取与令牌交换）
和 `generate_garth_token_browser.py`（流程与加密落盘）。

`coros/importer.py` 封装对象存储上传与 COROS 导入，`oss/factory.py` 按 COROS 区域选择 SDK。
两种存储共用 `CredentialManager`：明确的过期错误触发一次刷新及上传重试，刷新由锁串行化；
在途上传保留各自会话，阿里云使用线程独立客户端。刷新期间 bucket 改变会报错，避免导入错位。
普通网络错误、权限错误和导入拒绝不会被当作 STS 过期。

原 Garmin 同步与 token 命令路径保留为兼容入口，`garmin_db.py` 保留旧方法名适配。
新增业务应放在对应职责模块中；验证使用离线 mock 与临时数据库，不进行真实登录或上传。
