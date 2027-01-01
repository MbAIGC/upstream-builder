#!/usr/bin/env bash
# 打包独立二进制：每个目标一个 tar.gz + SHA256SUMS。
# 只处理 release.assets 里列出的目标（Docker-only 项目可以留空，不会被强制打包）。
set -euo pipefail
source "$(dirname "$0")/lib.sh"

: "${UB_SRC:?}" "${UB_DIST:?}" "${UB_OUT:?}"

# 预编译 Release 资产直搬模式：不编译、不重打包，原字节下载上游 Release 资产并附 .sha256
if [ "${UB_RELEASE_MODE:-build}" = "mirror-assets" ]; then
  is_true "${UB_RELEASE_ENABLED:-false}" || die "mirror-assets 需要 release.enabled=true"
  mkdir -p "$UB_OUT/release-assets"
  log "mirror-assets：原字节同步上游 Release $UB_VERSION 资产到 $UB_OUT/release-assets"
  ub_python mirror-assets --project "$UB_NAME" --tag "$UB_VERSION" --out "$UB_OUT/release-assets"
  exit 0
fi

is_true "${UB_RELEASE_ENABLED:-false}" || { log "release.enabled=false，跳过打包"; exit 0; }
is_true "${UB_RELEASE_BINARY:-false}" || { log "release.binary=false（Docker-only 项目），跳过打包"; exit 0; }

project_dist="$UB_DIST/$UB_NAME/$UB_VERSION"
[ -d "$project_dist" ] || die "没有编译产物目录: $project_dist"

assets="${UB_RELEASE_ASSETS:-}"
[ -n "${assets// /}" ] || { log "release.assets 为空，改用 build targets"; assets="$(asset_suffix_of_list "$UB_BUILD_TARGETS")"; }

mkdir -p "$UB_OUT/packages"
made=0
missing=0
for suffix in $assets; do
  suffix="$(asset_suffix_of "$suffix")"
  srcdir="$project_dist/$suffix"
  if [ ! -d "$srcdir" ]; then
    warn "缺少 release.assets 声明的目标产物目录: $srcdir"
    missing=$((missing + 1))
    continue
  fi

  ship="$(mktemp -d)"
  # 产物本体
  cp -a "$srcdir"/. "$ship"/
  # 许可证与说明：保留上游版权声明（计划 12.3），绝不删除
  for f in LICENSE LICENSE.md LICENSE.txt COPYING README.md README; do
    if [ -f "$UB_SRC/$f" ] && [ ! -f "$ship/$f" ]; then cp "$UB_SRC/$f" "$ship/"; fi
  done
  # 构建来源说明：可追溯到上游 commit
  cat > "$ship/SOURCE.txt" <<EOF
project:        $UB_NAME
upstream:       $UB_REPO
commit:         $UB_SHA
version:        $UB_VERSION
target:         $srcdir
built_at:       $(date -u +%Y-%m-%dT%H:%M:%SZ)
built_by:       upstream-builder (GitHub Actions)
EOF

  # 校验和（对包内所有文件）
  ( cd "$ship" && find . -type f ! -name SHA256SUMS -printf '%P\n' | sort | xargs -r sha256sum > SHA256SUMS )

  safe_ver="${UB_VERSION//\//_}"
  pkg="$UB_OUT/packages/${UB_NAME}-${safe_ver}-${suffix}.tar.gz"
  tar czf "$pkg" -C "$ship" .
  printf '%s  %s\n' "$(sha256_of "$pkg")" "$(basename "$pkg")" > "${pkg}.sha256"
  rm -rf "$ship"
  log "已打包 $pkg ($(du -h "$pkg" | cut -f1))"
  made=$((made + 1))
done

ls -la "$UB_OUT/packages"
[ "$missing" -eq 0 ] || die "有 $missing 个 release.assets 目标缺少编译产物，拒绝打出不完整 Release"
[ "$made" -gt 0 ] || die "release.binary=true 但未打出任何二进制包"
