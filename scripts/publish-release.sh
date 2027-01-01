#!/usr/bin/env bash
# 可信发布 Job：发布 GitHub Release（独立二进制）。
# 参数来源：优先使用可信 UB_PUBLISH_SPEC（由 publish-all.sh 写入），本地调试时回退构建元数据。
# 幂等：同名 Release 已存在时按 tag_strategy 决定「补齐缺失资产」或「滚动更新资产」。
set -euo pipefail
source "$(dirname "$0")/lib.sh"

: "${UB_ARTIFACTS:?UB_ARTIFACTS 未设置}"

if [ -n "${UB_PUBLISH_SPEC:-}" ]; then
  [ -f "$UB_PUBLISH_SPEC" ] || die "UB_PUBLISH_SPEC 不存在: $UB_PUBLISH_SPEC"
  spec_env_out="$(python3 - "$UB_PUBLISH_SPEC" <<'PY'
import json, re, shlex, sys
s = json.load(open(sys.argv[1], encoding="utf-8"))
name = s.get("name") or ""
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name) or name in {".", ".."}:
    raise SystemExit(f"非法项目名: {name!r}")
kv = {
    "UB_NAME": name,
    "UB_REPO": s.get("repo") or "",
    "UB_VERSION": s.get("version") or "",
    "UB_SHA": s.get("sha") or "",
    "UB_LANGUAGE": s.get("language") or "",
    "UB_METHOD": s.get("method") or "",
    "UB_RELEASE_ENABLED": "true" if s.get("release") else "false",
    "UB_RELEASE_BINARY": "true" if s.get("release_binary") else "false",
    "UB_RELEASE_MODE": s.get("release_mode") or "build",
    "UB_RELEASE_ASSETS": " ".join(s.get("release_assets") or []),
    "UB_RELEASE_TAG": s.get("release_tag") or "",
    "UB_RELEASE_TAG_STRATEGY": s.get("release_tag_strategy") or "sha",
}
for k, v in kv.items():
    print(f"export {k}={shlex.quote(str(v))}")
PY
)"
  eval "$spec_env_out"
else
  meta="$(find "$UB_ARTIFACTS" -name 'image-meta.json' -type f | sort | head -1)"
  [ -n "$meta" ] && eval "$(ub_python meta-env --meta "$meta")"
  if [ -z "${UB_RELEASE_TAG:-}" ]; then
    res="$(find "$UB_ARTIFACTS" -name 'result.json' -type f | sort | head -1)"
    [ -n "$res" ] || { log "没有找到构建元数据，跳过 Release"; exit 0; }
    eval "$(ub_python meta-env --meta "$res")"
  fi
fi

release_mode="${UB_RELEASE_MODE:-build}"
if ! is_true "${UB_RELEASE_ENABLED:-false}"; then
  log "项目未启用 Release（release.enabled=${UB_RELEASE_ENABLED:-false}），跳过"
  exit 0
fi
if [ "$release_mode" != "mirror-assets" ] && ! is_true "${UB_RELEASE_BINARY:-false}"; then
  log "项目未启用二进制 Release（release.binary=${UB_RELEASE_BINARY:-false}），跳过"
  exit 0
fi

declare -a assets=()
if [ "$release_mode" = "mirror-assets" ]; then
  for aname in ${UB_RELEASE_ASSETS:-}; do
    f="$(find "$UB_ARTIFACTS" -type f -name "$aname" | sort | head -1)"
    [ -n "$f" ] || die "镜像资产缺失：未找到 $aname"
    [ -s "$f" ] || die "镜像资产为空文件：$f"
    assets+=("$f")
    [ -f "${f}.sha256" ] && assets+=("${f}.sha256")
  done
  [ "${#assets[@]}" -gt 0 ] || die "mirror-assets 未收集到任何待上传资产"
else
  mapfile -t pkgs < <(find "$UB_ARTIFACTS" -name '*.tar.gz' -type f | sort)
  [ "${#pkgs[@]}" -gt 0 ] || die "项目声明了 release.binary=true，但没有任何 .tar.gz 二进制包"
  for p in "${pkgs[@]}"; do
    assets+=("$p")
    [ -f "${p}.sha256" ] && assets+=("${p}.sha256")
  done
fi

need gh

strategy="${UB_RELEASE_TAG_STRATEGY:-sha}"
tag="${UB_RELEASE_TAG:-}"
[ -n "$tag" ] || die "发布参数里没有 release_tag"
repo="${UB_REPO:-unknown}"
version="${UB_VERSION:-unknown}"
sha="${UB_SHA:-unknown}"
language="${UB_LANGUAGE:-unknown}"
method="${UB_METHOD:-unknown}"
name="$UB_NAME"
python3 -c 'import re,sys; sys.exit(0 if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", sys.argv[1]) else 1)' "$name" \
  || die "非法 UB_NAME: $name"
log "Release tag=$tag  策略=$strategy"

src_json="$(find "$UB_ARTIFACTS" -name '*.source.json' -type f | sort | head -1)"
tree_sha="unknown"
[ -n "$src_json" ] && tree_sha="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("tree_sha256","unknown"))' "$src_json")"

notes="$(mktemp)"
trap 'rm -f "$notes"' EXIT
cat > "$notes" <<EOF
由 upstream-builder 自动构建并发布。

| 项目 | 值 |
|---|---|
| 上游仓库 | $repo |
| 上游版本 | $version |
| 上游 Commit | \`$sha\` |
| 源码树摘要 | \`$tree_sha\` |
| 构建时间 | $(date -u +%Y-%m-%dT%H:%M:%SZ) |
| 构建方式 | ${language}/${method} |

校验：同名 \`.sha256\` 文件为对应资产文件的 SHA-256 摘要（二进制 tar.gz 包内另附 \`SHA256SUMS\`）。
许可证与版权声明随包分发，未做任何修改。
EOF

exists=0
view_err="$(gh release view "$tag" 2>&1)" && exists=1 || true
if [ "$exists" -ne 1 ] && ! printf '%s' "$view_err" | grep -qi "release not found"; then
  die "查询 Release $tag 失败（非 404）：$view_err"
fi

if [ "$exists" -eq 1 ]; then
  if [ "$strategy" = "rolling-prerelease" ]; then
    log "Release $tag 已存在，按 rolling-prerelease 滚动更新资产"
    gh release upload "$tag" "${assets[@]}" --clobber
  else
    existing="$(gh release view "$tag" --json assets --jq '.assets[].name')"
    missing=()
    for a in "${assets[@]}"; do
      if printf '%s\n' "$existing" | grep -qxF "$(basename "$a")"; then
        log "已存在，跳过（不覆盖正式版本）: $(basename "$a")"
      else
        # 同批内按 basename 去重，避免重复资产导致 upload 冲突
        if [ -n "${missing[*]:-}" ] && printf '%s\n' "${missing[@]}" | xargs -n1 basename 2>/dev/null | grep -qxF "$(basename "$a")"; then
          continue
        fi
        missing+=("$a")
      fi
    done
    if [ "${#missing[@]}" -gt 0 ]; then
      log "补齐缺失资产：${#missing[@]} 个"
      gh release upload "$tag" "${missing[@]}"
    else
      log "Release $tag 资产已齐全，无需改动（仍写成功元数据供状态记录核对）"
    fi
  fi
else
  flags=(--title "$name $version" --notes-file "$notes")
  # 只有 upstream-tag（上游有正式版本依据）才发正式 Release，其余一律预发布
  if [ "$strategy" != "upstream-tag" ]; then flags+=(--prerelease); fi
  gh release create "$tag" "${assets[@]}" "${flags[@]}"
fi

mkdir -p "${UB_OUT:-/tmp/ub-out}"
python3 - "${UB_OUT:-/tmp/ub-out}/released-${name}.json" "$tag" <<'PY'
import json, os, sys
json.dump({"name": os.environ.get("UB_NAME", ""), "release_tag": sys.argv[2],
           "status": "success"}, open(sys.argv[1], "w"), indent=2, ensure_ascii=False)
PY
log "Release $tag 发布完成"
