# 模块职责与调用关系

```text
run_sync.sh → sync_accounts.py → worker.py → sync/service.py
                   │                            ├─ sync/repository.py
                   ├─ account_config.py          ├─ garmin/client.py → com/ 或 cn/
                   └─ account_state.py           └─ sync/transfer.py
                                                       ├─ ArchiveCache
                                                       └─ coros/importer.py
                                                              ├─ oss/storage.py
                                                              └─ coros/coros_client.py
```

`run_sync.sh` 将项目根目录放在 `PYTHONPATH` 首位，用绝对路径启动调度器或 worker。
相对配置路径按调用方工作目录解析。调度器在项目根目录用 `-m scripts.worker` 启动账号子进程。
调度器读取多账号 JSON、校验所选账号、准备依赖，持有账号状态锁并启动独立 worker；凭据通过该组的子进程环境传递，日志统一脱敏。

`config.py` 在进程边界提供运行时环境变量工具和 `WorkerSettings`，包含 Garmin、COROS、同步选项和 `StatePaths`。
业务层接收配置对象，状态目录不依赖模块导入时的环境。
`worker.py` 负责同步模式、`--check-auth` 认证检查、`--refresh-token` 刷新、Garth 认证失败后的浏览器刷新及一次重试。
浏览器刷新完成后会重新载入内存会话，Personal API 不进入浏览器恢复流程。

`sync/service.py` 包含 `ScanState`，负责扫描、准备上传、提交有界并发任务、主线程记账和结果汇总。
`sync/transfer.py` 负责单条运动的下载与导入，单独限制下载并发；缓存经过 ZIP CRC 校验，
使用 `utils/common.py` 的原子替换写入。导入和数据库提交成功后才清理缓存，失败保留以供重试。
缓存校验通过不代表 COROS 已接受该运动，导入结果仍由 COROS 客户端判断。

`sync/repository.py` 使用显式数据库路径，集中处理建表、旧结构升级、去重和任务状态。
`activity_id` 有唯一索引，重复旧记录中成功状态优先；批次在新任务与到期重试之间分配额度，
连续失败指数退避，Garmin 认证恢复允许立即重试。扫描检查点与上传状态独立。
扫描周期、批次配额和退避时间见 [配置指南](configuration.md#扫描与启动)。

`garmin/client.py` 统一创建后端并负责公共分页，后端接口只涉及认证、列举和下载。
`com/personal_api.py` 使用 Personal API；`cn/` 使用 Garth，并兼容旧国际区 Garth 配置：
`browser_login.py`（页面交互）、`oauth.py`（参数获取与令牌交换）、`garth_auth.py`（域名、会话与加密 token 存储）
和 `token_generator.py`（密码/浏览器刷新流程）。

`coros/coros_client.py` 包含精简后的 `REGION_CONFIG` 与 COROS 登录/导入客户端。
`coros/importer.py` 封装 MD5 计算、对象存储上传与 COROS 导入。
`oss/storage.py` 管理上传客户端的公共生命周期，按 COROS 区域加载 `oss/aliyun.py` 或 `oss/aws.py`，
对应客户端初始化时才导入 `oss2` 或 `boto3`。`oss/sts.py` 请求、解码并校验临时凭据。
`oss/credentials.py` 的 `CredentialManager` 在明确的凭据过期错误后刷新一次并重试上传，刷新由锁串行化。
在途上传保留各自会话，阿里云使用线程独立客户端。刷新期间 bucket 改变会报错，避免导入错位。
普通网络错误、权限错误和导入拒绝不会被当作 STS 过期。

`utils/common.py` 提供代理读取、延迟加载的 HTTP 客户端、原子写、私密文件创建和 ZIP 校验；
`utils/sync_progress.py` 提供进度条、失败摘要和阶段耗时统计；`utils/sync_errors.py` 提供脱敏错误分类。
验证使用离线 mock 与临时数据库，不进行真实登录或上传。
