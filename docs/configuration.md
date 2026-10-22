# 配置与运行参考

只维护一套多账号 JSON：单账号也是 `accounts` 中的一组。
空凭据模板 `config.example.json` 可提交；本地 `config.local.json` 已忽略。
初始化创建的配置文件权限为 `0600`；读取时不检查或修正权限，自行复制或创建的文件需自行确认权限。
普通运行不读取旧 `.env` 或单账号登录环境变量；Personal API Key 默认直接填写在 JSON 中。
配置缺失、损坏或凭据不完整时直接报错，不自动回退。

首次安装和初始化见 [README](../README.md)。初始化不覆盖已有文件；
填写账号后，只启用需要运行的组。不要通过命令行传入密码或提交本地 JSON。

## 已有账号迁移

先停止使用旧 `db/` 的其他进程，再执行一次：

```bash
./run_sync.sh --migrate-legacy account_a
```

迁移读取原 `.env.garmin.local`，将账号、区域、token 盐、代理及浏览器参数写入 JSON，
并将旧数据库与加密 token 复制到指定组。原数据库不修改，不触发登录或上传。
旧凭据文件退出仓库，私有归档到仓库父目录下的 `.garmin-sync-coros-config-backup-*`。
备份目录权限为 `0700`、凭据文件权限为 `0600`，仅用于回滚，不参与运行。

已有 JSON 时，目标组必须存在且身份匹配；目标状态目录有数据时拒绝覆盖。
复制 token 时必须沿用旧盐且能够解密。失败时保留旧配置，不留下部分新配置。
没有旧数据库时只迁移账号配置，并创建身份绑定。

迁移前确认旧进度确实属于原配置的这对账号。不要先修改旧邮箱以绕过身份检查。
可用 `--legacy-config PATH` 显式指定待迁移旧文件；旧格式解析器只服务迁移命令。
不迁移而直接使用空进度，可能重新处理全部历史运动。

## JSON 字段

- `accounts`：至少一个账号组，可复制模板添加更多组。
- `id`：稳定标识，1–64 位字母、数字、下划线或连字符，首位为字母或数字。
  不允许重复（不区分大小写）；已有登录或运动数据时，邮箱和区域更换需使用新 id。
- `enabled`：布尔值，默认 `true`；停用组可保留空凭据，不可被单独运行。
- `garmin.domain`：`COM` 或 `CN`。
- `garmin.backend`：`personal_api` 或 `garth`；旧配置缺省时使用 `garth`，不会自动切换认证方式。
- `garmin.email`：Garmin 账号邮箱，参与进度绑定；Personal API 不使用它登录或验证 Key 归属。
- `personal_api`：当前仅支持 `COM`，将 Key 填入本组 `garmin.api_key`，无需 `password` 或 `token_salt`。
  Key 必须是无空白字符的字符串，不能放入 `defaults` / `options`。
- `garmin.api_key_env`：可选的兼容方式，从指定环境变量读取 Key，不能与非空 `api_key` 同时填写。
  环境变量名必须以 `GARMIN_` 开头、以 `API_KEY` 结尾，且仅包含大写字母、数字和下划线，
  例如 `GARMIN_ACCOUNT_A_API_KEY`。使用 `api_key` 时无需设置环境变量。
- `garth`：填写 `password`、`token_salt`，保留现有 `COM` / `CN` 支持。
- `coros`：`email`、`password`。
- `defaults` / 每组 `options`：公共与组内参数；配置合并时组内值优先，不允许放账号密码。
  支持的参数如下，浏览器布尔参数还受运行模式控制。

| 参数 | 类型与作用 |
| --- | --- |
| `GARMIN_NEWEST_NUM` | 非负整数，默认 0；0 不限制扫描数量，正整数限制扫描窗口；`--full-scan` 忽略此限制 |
| `GARMIN_LOGIN_MODE` | `browser`（默认）或 `password`；Garth 无可用会话或 token 时的登录方式；兼容空字符串，按密码方式处理 |
| `GARMIN_BROWSER_TIMEOUT_SECONDS` | 正整数，默认 180；浏览器登录超时秒数 |
| `GARMIN_BROWSER_HEADLESS` | 布尔值，控制浏览器是否无头运行；覆盖规则见下文 |
| `GARMIN_BROWSER_CI_MODE` | 布尔值，控制遇到验证码或 MFA 时是否直接失败、不等待人工接管；覆盖规则见下文 |
| `SYNC_UPLOAD_WORKERS` | 1–8 的整数，默认 4；同时处理的活动数 |
| `SYNC_DOWNLOAD_WORKERS` | 1–8 的整数，默认 4；限制上述活动中的下载并发数 |
| `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` | 字符串，也接受对应的小写名称；覆盖系统代理，空字符串取消对应变量的继承 |

扫描数量限制不影响数据库中已发现的待同步和失败记录，具体见下文扫描与批次规则。
同步 worker 在同步阶段将两个浏览器布尔参数均设为 `true`；默认模式认证失败后的可见浏览器恢复，
以及 `--browser-only` 的前置刷新，均设为 `false`。
`--refresh-token browser` 默认也将两者设为 `false`，组合 `--headless-only` 时设为 `true`。
`--check-auth` 沿用合并后的浏览器配置；组合的 `--headless-only` 不会改写这两个值。

固定从 Garmin 同步到 COROS，无需配置方向。现有 JSON 中的 `direction: "garmin_to_coros"`
仍可读取，其他方向值会报错，需先确认配置。

JSON 中双引号与反斜杠按 JSON 规则转义，不执行 shell 展开。
系统代理可以沿用，也可在 `defaults` / `options` 中覆盖或用空字符串取消。
组内凭据不能被旧系统账号变量覆盖，子进程不继承全局 `GARTH_TOKEN` / `GARTH_HOME`。
Personal API 子进程只接收本组 Key；其他 `GARMIN_*API_KEY` 环境变量会被移除。
`--list` 不输出 Key；运行或认证检查时，所选启用账号缺少 Key 会在启动前报错。

## 国际区切换到 Personal API

保留原账号组 `id`、Garmin 邮箱和区域、COROS 邮箱，将本组 `garmin` 改为：

```json
{
  "domain": "COM",
  "backend": "personal_api",
  "email": "your-account@example.invalid",
  "api_key": ""
}
```

将示例邮箱替换为原配置邮箱。在国际区 [Garmin Connect 设置](https://connect.garmin.com/app/settings/personalApiToken)
创建 Key，将其填入本地 JSON 的 `api_key`，然后运行：

```bash
./run_sync.sh --account account_a --check-auth
```

检查会读取一条运动并显示 ID，不下载、不上传，也不写入同步进度。
在 Garmin Connect 核对 ID 后运行 `./run_sync.sh --account account_a`。
直接填写 `api_key` 时，终端和定时任务都读取同一份本地 JSON，无需额外导出 Key。
若继续使用 `api_key_env`，则需要在终端或定时任务的环境中设置对应变量。

同一账号切换后沿用数据库、失败记录及扫描检查点，原 `garth_token.enc` 保留但不再读取。
轮换同账号 Key 或修改其环境变量名不改变进度绑定。不要用别人的 Key 复用原进度：
配置邮箱只是绑定标识，当前 Personal API 文档没有承诺返回可用于核验邮箱的稳定账号 ID。
没有运动的账号无法通过活动 ID 核对身份。

每次启动取得一个访问令牌，仅保存在内存中。令牌最长有效 24 小时，长任务提前更新，
数据请求遇到 401 时最多重新获取并重试一次；并发请求共享更新结果。
Key 自身到期或撤销后需要在 Connect 中重新创建；不会回退到密码或浏览器登录。
官方认证说明见 [Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-api/)
和 [FAQ](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)。

## 运行与 token

基础运行命令见 [README](../README.md)，下列参数可按需组合：

| 参数 | 用途 |
| --- | --- |
| `--account ID` | 只处理指定的已启用账号组 |
| `--jobs N` | 账号组并发数，默认 4；设为 1 时逐组处理 |
| `--headless-only` | 同步或刷新 token 时不打开可见浏览器，仍可运行无头浏览器；认证检查的覆盖规则见上文 |
| `--browser-only` | 仅 Garth：先使用可见浏览器刷新 token，再同步 |
| `--refresh-token browser` / `password` | 仅 Garth：刷新 token，不同步运动 |
| `--check-auth` | 检查 Garmin 认证和最近一条运动，不执行同步 |
| `--full-scan` | 完整扫描历史运动，忽略增量边界和数量限制 |
| `--config PATH` | 指定账号 JSON 文件 |
| `--list` | 只列组 id、启停状态和固定同步方向，不输出凭据 |

`--headless-only` 与 `--browser-only` 互斥。Garth 默认先恢复会话或加密 token；不可用时按
`GARMIN_LOGIN_MODE` 登录，浏览器方式在同步阶段使用无头 Chromium。
默认模式仍发生 Garmin 认证失败时，worker 打开可见浏览器刷新并重试一次；`--headless-only` 禁用该恢复。
网络、OSS 或 COROS 错误直接返回失败并保留进度，不触发 Garmin 浏览器恢复。
Personal API 不执行浏览器回退。所选账号中包含 Personal API 时，`--browser-only` 或
`--refresh-token` 会在启动前报错；请用 `--account` 单独选择 Garth 账号。
`--check-auth` 不能与 `--browser-only`、刷新 token、初始化、迁移或 `--list` 同时使用。
仅刷新登录状态的示例：

```bash
./run_sync.sh --account account_a --refresh-token browser
./run_sync.sh --account account_a --refresh-token password
```

`--refresh-token` 可组合 `--headless-only`，不能与 `--list`、初始化或迁移操作同时使用。
配置文件也可通过 `SYNC_ACCOUNTS_FILE` 指定；读取优先级为显式 `--config` >
`SYNC_ACCOUNTS_JSON` > 配置文件。

## 扫描与启动

首次运行、没有扫描记录或距上次完整扫描满 7 天时扫描全部历史运动。
日常增量扫描在连续两页全部属于已知活动时停止；异常或损坏的扫描记录触发完整扫描。
旧日期补录的活动可能在增量窗口之外，会在下一次完整扫描时被发现；
需要立即同步时运行 `./run_sync.sh --headless-only --full-scan`。
设置 `GARMIN_NEWEST_NUM` 为正数时主动限制扫描窗口，需用 `--full-scan` 补齐较早的历史记录。
扫描与上传进度独立；未上传和失败记录仍从数据库读取，每批最多处理 1000 条。
新任务与到期的失败重试各预留半批额度，一方不足时另一方补足，旧失败记录不会占满新任务额度。
首次失败可在下次运行立即重试；再次失败后分别等待 60、120、240 秒，以此翻倍，最长 24 小时。
Garmin 认证失败允许浏览器恢复后立即重试；`--full-scan` 只扩大扫描范围，不绕过普通失败的等待时间。
本批未包含的记录数量会显示在日志中；达到 100% 表示本批次结束。
旧数据库首次使用时自动升级，重复运动合并为一条，已有成功状态优先保留。
有效 ZIP 缓存在失败时保留，下次校验后复用；导入和数据库记账成功后删除，损坏缓存重新下载。

启动时按所选账号的后端集中检查 Python 包。`requirements.txt` 是公共依赖，
`requirements-garmin-legacy.txt` 包含公共依赖及 Garth 专用依赖。
纯 Personal API 运行不导入或安装 Garth、requests-oauthlib、Playwright 或 Chromium。
调度器启动时不检查 Chromium；Garth 实际进入浏览器登录时才检查 Playwright 和 Chromium，缺失时安装。
因此普通同步或 `--headless-only` 在没有可用会话或 token、且登录方式为 `browser` 时也会准备浏览器。
密码方式刷新 token 不检查或启动 Chromium。
有待同步记录时才加载 COROS 所在地区的上传 SDK。

日志显示准备、模块加载、各账号及同步阶段耗时。并发阶段的“累计”是各任务耗时之和，
可能超过实际经过时间；模块加载耗时单独报告。网络与认证失败的处理见 [排障指南](troubleshooting.md)。

## 并发与进度

不同账号组默认多进程并行，最多同时运行 4 组；一组结束后立即启动下一组。
用 `--jobs N` 指定账号组并发数（正整数），`--jobs 1` 恢复逐组串行。
每组保持独立登录会话、数据库和上传凭据，运动同步及 token 刷新都使用此调度方式。
按 Ctrl+C 会终止正在运行的账号进程组（包括浏览器子进程），释放状态锁，
不再启动等待中的组，退出状态为 130。

每组默认并行处理 4 条活动。在 `defaults` 统一设置，或在单组 `options` 中覆盖：

```json
{"SYNC_UPLOAD_WORKERS": 4, "SYNC_DOWNLOAD_WORKERS": 4}
```

`SYNC_UPLOAD_WORKERS` 设为 1 恢复组内串行处理，与 `--jobs` 控制的账号组并发数独立。
实际下载并发不超过两个并发参数中的较小值。将 `SYNC_DOWNLOAD_WORKERS` 设为 1
可串行下载并保留上传并发。下载会话彼此独立，数据库写入由主线程串行处理。
带宽或服务端限流可能限制实际速度；失败记录仍会保留供后续重试。

同步时显示类似下面的进度：

```text
[account_b] 同步进度：[########------------] 40/100 (40%) 成功 39 失败 1
```

只运行一组或使用 `--jobs 1` 时，终端原地刷新同一行，最多每 0.2 秒更新一次；
多组并行时，每跨过 5% 按行输出带账号前缀的快照，避免互相覆盖。
重定向到文件或管道时同样每跨过 5% 输出一个快照，避免刷屏。
“完成”包括已记录状态的成功和失败，100% 不代表全部成功；最后显示成功/失败汇总，
失败原因以分类摘要显示。

## 状态与安全

每组使用独立进程与 `db/accounts/ID/`，隔离数据库、加密 token、
`garmin-fit/`。组目录为 `0700`，子进程采用私有文件权限。
`binding.json` 仅保存组 id、邮箱与区域的身份摘要，不保存明文凭据。
同组有并发锁；有数据却没有绑定记录时拒绝运行。
只有绑定格式有效、数据库从未写入运动记录、没有 token、下载文件或未知状态文件时，
修改账号或区域后才会自动重新绑定；这适用于首次登录前留下的空状态。
已有记录（包括删除记录后留下的序号）、token、下载文件，或无法确认状态为空时，
身份不一致仍拒绝运行，必须使用新 id；损坏的绑定不会自动覆盖。
更换密码不影响进度；更换盐后需要重新登录。
认证方式与 Personal API Key 不参与绑定摘要，同账号切换后端或轮换 Key 保留进度。
一组失败后继续其他组，任何失败返回非零状态；失败记录可重试。

`config.local.*`、`.env`、`.env.*`、`*.env`、整个 `db/`、运动下载目录、
虚拟环境、字节码、缓存、日志和构建产物不进入 Git。
