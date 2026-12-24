#!/bin/bash
# 本地每日定时执行示例（Linux / macOS）
# 用法：
#   1) 给执行权限：chmod +x run_daily.sh
#   2) crontab -e 添加一行（每天北京时间 09:30 执行，日志追加到 data/cron.log）：
#      30 9 * * * /usr/bin/python3 /path/to/boc-networth/fetch_networth.py >> /path/to/boc-networth/data/cron.log 2>&1
#   3) 网页通过 `python3 app.py` 常驻运行，每天打开都会读到最新数据

cd "$(dirname "$0")"
python3 fetch_networth.py >> data/cron.log 2>&1
