# 同步性能优化记录

评测窗口为 2026-12-26 11:33 至 12-27 11:33（上海时间）。以 `c424a8a` 为基线，
目标是在相同输入、相同结果和相同并发限制下，将核心同步耗时降到原来的 1/10。
按场景计算基线耗时除以本次耗时。单项结果分别报告，避免用最快的一项代表整体。

## 离线基准

在仓库根目录运行。以下命令从 Git 读取基线源码，在临时 ZIP 中导入，使用当前基准脚本评测两版。

```bash
.venv/bin/python - <<'PY'
import os, subprocess, sys, tempfile
with tempfile.TemporaryDirectory() as tmp:
    bundle = tmp + "/baseline.zip"
    subprocess.run(["git", "archive", "-o", bundle, "c424a8a", "scripts"], check=True)
    with open("scripts/benchmark_sync.py") as benchmark:
        subprocess.run([sys.executable, "-"], stdin=benchmark, check=True,
                       env={**os.environ, "PYTHONPATH": bundle + "/scripts"})
PY

.venv/bin/python scripts/benchmark_sync.py
```

使用 macOS arm64、Python 3.14.3、SQLite 3.54.1，每组 5 次取中位数。可用
`--history 10000 --repeat 9` 调整数据量和重复次数。每次在全新临时目录准备历史记录和检查点，
计时覆盖 `sync.service.main` 进入至返回，包含初始化、分页、队列、传输和清理。
测试替身提供即时的 Garmin 和 COROS 响应、对象存储及合成 ZIP（解压后 64 KiB）。
计时外核对退出码、分页次数、各状态条数、导入文件名与次数以及缓存清理。
进程冷启动、外部网络等待、限流和服务器处理耗时需要单独评估。

| 场景 | 已同步 | 新运动 | 基线中位数（毫秒） |
| --- | ---: | ---: | ---: |
| 增量 | 1,000 | 0 | 4.20 |
| 增量 | 100,000 | 0 | 34.50 |
| 增量 | 100,000 | 1 | 36.46 |
| 强制完整扫描 | 100,000 | 0 | 124.45 |
| 首批导入 | 0 | 100 | 92.57 |
| 上传准备失败 | 0 | 1,000 | 777.32 |

基线验证通过 259 个离线测试及 Shell 语法检查。复测命令如下。

```bash
.venv/bin/python -m unittest discover -s scripts/tests -t . -p 'test_*.py' -q
bash -n run_sync.sh
```

## 优化记录

首轮优先排查重复的历史查重、已知 ID 全量读取、重复写入和准备失败时的逐条提交。
再检查下载缓存、日志脱敏、认证与连接复用、启动和多账号调度。
每次修改在下方补充测量、原理、代价、验证与剩余问题。
