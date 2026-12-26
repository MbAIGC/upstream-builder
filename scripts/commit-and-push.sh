#!/usr/bin/env bash
# 提交并推送（带 rebase 重试）。
#
# 为什么需要重试：sync 提交源码快照、build 的 record Job 提交构建状态，
# 两者可能同时在写 main，直接 push 会有一个被拒。
#
# 用法: commit-and-push.sh "<commit message>" [pathspec...]
#       不给 pathspec 时默认提交 upstream.json 里配置的 upstream_dir 与 state_file。
#       注意 pathspec 的 upstream.json 指仓库根目录的配置文件，与 upstream/ 源码目录同名但不同物。
set -euo pipefail
source "$(dirname "$0")/lib.sh"
# 只解析仓库根目录：本脚本不碰源码路径，不能调 ub_init_paths（它需要 UB_NAME，
# 而 sync / record 的提交步骤里并没有 UB_NAME）。
export UB_REPO_ROOT="${UB_REPO_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"

msg="${1:?用法: commit-and-push.sh <message> [pathspec...]}"
shift || true

if [ "$#" -eq 0 ]; then
  # 不传 pathspec 时按配置取默认值（供 sync / record 使用）。
  # 注意：这只会提交这两条路径，工作区里其它改动不会被带上 —— 必须显式提醒，
  # 否则很容易出现「提交了 A，以为 B 也一起进去了」。
  mapfile -t paths < <(python3 - "$UB_REPO_ROOT/upstream.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
s = d.get("sync") or {}
print(s.get("upstream_dir", "upstream"))
print(s.get("state_file", "reports/upstream-state.json"))
PY
)
  set -- "${paths[@]}"
  warn "未指定 pathspec，只提交配置里的默认路径：$*"
  others="$(python3 - "$@" <<'PY'
import subprocess, sys
paths = set(sys.argv[1:])
out = []
for line in subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout.splitlines():
    p = line[3:].strip('"')
    if p not in paths and not any(p.startswith(x.rstrip("/") + "/") for x in paths):
        out.append(line)
print("\n".join(out))
PY
)"
  if [ -n "$others" ]; then
    warn "以下改动不会被提交（如需包含请显式传 pathspec）："
    printf '%s\n' "$others" | sed 's/^/    /' >&2
  fi
fi

git config user.name  "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"

branch="${GITHUB_REF_NAME:-main}"
if [ "${GITHUB_REF_TYPE:-branch}" = "tag" ]; then
  die "当前 ref 是 tag（$branch），拒绝提交并推成同名分支"
fi

# -f 强制纳入：快照的语义是「上游 tar.gz 的内容」，不能受上游 .gitignore 影响
# （实测会被丢掉的是 *_test.go 这类文件）
git add -A -f -- "$@"
if git diff --cached --quiet; then
  log "没有需要提交的变更（$*）"
  exit 0
fi
git commit -q -m "$msg" -- "$@"
log "已提交：$msg"
for i in 1 2 3 4 5; do
  push_out="$(git push origin "HEAD:$branch" 2>&1)" && {
    printf '%s\n' "$push_out"
    log "已推送到 $branch（第 $i 次尝试）"
    exit 0
  }
  printf '%s\n' "$push_out"
  if printf '%s' "$push_out" | grep -qE 'GH013|repository rule violations|Push Protection|secret-scanning'; then
    die "推送被 GitHub Push Protection / 仓库规则拦截（非并发冲突，不再重试）。若上游源码含 OAuth Client Secret 等内置常量，可将该项目配置为 sync.layout: none（构建时按固定 SHA 现场拉取源码，不提交进本仓库）。"
  fi
  log "推送被拒（可能另一条 workflow 同时在写），rebase 后重试 #$i"
  if ! git pull --rebase origin "$branch"; then
    git rebase --abort >/dev/null 2>&1 || true
    log "rebase 与远端并发改动冲突，已回滚 rebase，稍后重试 #$i"
    sleep 3
    continue
  fi
  if [ -n "$(git ls-files -u)" ]; then
    die "工作区存在未解决冲突（git ls-files -u 非空），拒绝继续推送"
  fi
  sleep 2
done
die "推送失败（重试 5 次）"
