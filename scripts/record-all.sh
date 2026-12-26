#!/usr/bin/env bash
# 汇总记录 Job：聚合每个项目全部 matrix entry 的构建结果 + 发布证明，一次性写 state 和报告。
# 核心逻辑在 `ub.py record-all`（纯 Python 易测试，避免 shell 逐 entry 覆盖同一份结果文件）。
set -euo pipefail
source "$(dirname "$0")/lib.sh"

: "${UB_ARTIFACTS:?UB_ARTIFACTS 未设置}"

args=(
  record-all
  --results-dir "${UB_RESULTS_DIR:-reports/run-results}"
  --out "${UB_REPORT_OUT:-reports/build-report.json}"
  --run-id "${UB_RUN_ID:-local}"
)
[ -n "${UB_PLAN_MANIFEST:-}" ] && args+=(--manifest "$UB_PLAN_MANIFEST")
[ -n "${UB_BUILD_ARTIFACTS:-}" ] && args+=(--build-artifacts "$UB_BUILD_ARTIFACTS")
[ -n "${UB_PUBLISHED_ARTIFACTS:-}" ] && args+=(--published-artifacts "$UB_PUBLISHED_ARTIFACTS")
[ -n "${UB_RELEASED_ARTIFACTS:-}" ] && args+=(--released-artifacts "$UB_RELEASED_ARTIFACTS")
if is_true "${UB_PUBLISH_EXPECTED:-false}"; then
  args+=(--publish-expected)
fi

exec python3 "$UB_REPO_ROOT/scripts/ub.py" "${args[@]}"
