#!/usr/bin/env bash
# ============================================================
#  locust 一键压测脚本（Linux / macOS / CI）
#  用法:
#    ./run_load.sh [scenario] [users] [spawn_rate] [run_time]
#
#  示例:
#    ./run_load.sh                            # 默认: mixed, 50 users, 5/s, 30s
#    ./run_load.sh health 100 10 60s         # health 场景, 100 用户, 10/s, 60s
#    ./run_load.sh rag 30 3 120s              # RAG 链路, 30 用户, 3/s, 2 分钟
#
#  前提: app 已在 http://localhost:8000 跑起来
# ============================================================
set -euo pipefail

# ---- 参数解析 ----
SCENARIO="${1:-mixed}"
USERS="${2:-50}"
SPAWN_RATE="${3:-5}"
RUN_TIME="${4:-30s}"

# ---- 路径 ----
LOAD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$LOAD_DIR/../.." && pwd)"
REPORT_DIR="$REPO_ROOT/backend/reports"

# ---- 检查 locust ----
if ! command -v locust &> /dev/null; then
    # 尝试用 venv 的 locust
    VENV_LOCUST="$REPO_ROOT/venv/bin/locust"
    if [[ ! -x "$VENV_LOCUST" ]]; then
        # Windows venv 路径
        VENV_LOCUST_WIN="$REPO_ROOT/venv/Scripts/locust.exe"
        if [[ -f "$VENV_LOCUST_WIN" ]]; then
            VENV_LOCUST="$VENV_LOCUST_WIN"
        else
            echo "[ERROR] locust 未安装. 在 venv 里跑: pip install locust"
            exit 1
        fi
    fi
    LOCUST_CMD="$VENV_LOCUST"
else
    LOCUST_CMD="locust"
fi

# ---- 确保 reports 目录存在 ----
mkdir -p "$REPORT_DIR"

# ---- 时间戳 ----
TS=$(date +%Y%m%d_%H%M%S)
HTML_REPORT="$REPORT_DIR/locust_${SCENARIO}_${TS}.html"
CSV_PREFIX="$REPORT_DIR/locust_${SCENARIO}_${TS}"

# ---- 构造命令 ----
HOST="http://localhost:8000"
COMMON_ARGS="-f $LOAD_DIR/locustfile.py --host $HOST --headless"
LOAD_ARGS="--users $USERS --spawn-rate $SPAWN_RATE --run-time $RUN_TIME"

# --tags 处理（mixed 不传 --tags）
TAG_ARGS=""
if [[ "$SCENARIO" != "mixed" ]]; then
    TAG_ARGS="--tags $SCENARIO"
fi

echo "============================================================"
echo " locust 压测启动"
echo " 场景:      $SCENARIO"
echo " 并发用户:  $USERS"
echo " 启动速率:  $SPAWN_RATE/s"
echo " 持续时间:  $RUN_TIME"
echo " 目标:      $HOST"
echo " HTML 报告: $HTML_REPORT"
echo "============================================================"

$LOCUST_CMD $COMMON_ARGS $LOAD_ARGS $TAG_ARGS \
    --html "$HTML_REPORT" \
    --csv "$CSV_PREFIX" || {
    echo
    echo "[FAIL] locust 退出码 $?"
    echo "  常见原因:"
    echo "    1. app 未启动 - 检查 http://localhost:8000/health/liveness"
    echo "    2. DB/Redis 未就绪 - docker-compose up -d postgres redis"
    echo "    3. tag 不存在 - 检查 locustfile.py 和 scenarios/"
    exit 1
}

echo
echo "[OK] 压测完成"
echo "  HTML 报告: $HTML_REPORT"
echo "  CSV  文件: ${CSV_PREFIX}_stats.csv / _failures.csv / _stats_history.csv"
