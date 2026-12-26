#!/usr/bin/env bash
# 可信发布 Job：把构建 Job 产出的 OCI archive 推到 GHCR，验证后晋升标签。
#
# 参数来源：优先使用可信 plan-manifest 派生的 UB_PUBLISH_SPEC（由 publish-all.sh 写入），
# 不盲信构建产物里的 image-meta.json 自报推送目标/标签/期望平台（构建 Job 执行过上游代码）。
#
# 顺序：staging 推送 -> 合成候选 manifest -> 严格架构清单校验 -> 写不可变 sha 标签 ->
#       按已验证 digest 晋升标签 -> 复核所有标签 digest 一致。任何一步失败都不写 published 成功元数据。
set -euo pipefail
source "$(dirname "$0")/lib.sh"

: "${UB_ARTIFACTS:?UB_ARTIFACTS 未设置（按项目归组后的 artifact 目录）}"

SPEC_FILE="${UB_PUBLISH_SPEC:-}"
meta_list_tmp="$(mktemp)"
find "$UB_ARTIFACTS" -name 'image-meta.json' -type f | sort > "$meta_list_tmp"
if [ ! -s "$meta_list_tmp" ]; then
  rm -f "$meta_list_tmp"
  log "没有找到 image-meta.json（未构建镜像的项目），跳过"
  exit 0
fi

# 若提供可信 spec：用它作为唯一推送参数来源，并校验 meta 与 archive 完整性
if [ -n "$SPEC_FILE" ]; then
  [ -f "$SPEC_FILE" ] || die "UB_PUBLISH_SPEC 文件不存在: $SPEC_FILE"
  spec_env_out="$(python3 - "$SPEC_FILE" "$meta_list_tmp" "$UB_ARTIFACTS" <<'PY'
import json, re, shlex, sys
from pathlib import Path

spec = json.load(open(sys.argv[1], encoding="utf-8"))
metas = [Path(x) for x in open(sys.argv[2]).read().splitlines() if x]
art_root = Path(sys.argv[3])

name = spec.get("name") or ""
image = spec.get("image") or ""
push_tag = spec.get("push_tag") or ""
sha = spec.get("sha") or ""
promote_tags = spec.get("promote_tags") or []
plats = spec.get("docker_targets") or []
exp_entries = spec.get("expected_entries") or []
exp_img_count = sum(1 for e in exp_entries if e.get("docker"))

tag_re = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
img_re = re.compile(r"^ghcr\.io/[a-z0-9._-]+/[a-z0-9._/-]+$")
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name) or name in {".", ".."}:
    raise SystemExit(f"非法项目名: {name!r}")
if not img_re.match(image) or "//" in image or image.endswith("/"):
    raise SystemExit(f"非法镜像名: {image!r}")
if not tag_re.match(push_tag):
    raise SystemExit(f"非法 push_tag: {push_tag!r}")
for t in promote_tags:
    if not isinstance(t, str) or not tag_re.match(t):
        raise SystemExit(f"非法晋升标签: {t!r}")
if not plats:
    raise SystemExit("可信清单 docker_targets 为空，拒绝发布")
if exp_img_count != len(metas):
    raise SystemExit(f"镜像 entry 数与 image-meta.json 数不符：期望 {exp_img_count}，实际 {len(metas)}")

for m in metas:
    d = json.loads(m.read_text(encoding="utf-8"))
    for k, expected in (("image", image), ("push_tag", push_tag), ("sha", sha)):
        if d.get(k) and expected and d[k] != expected:
            raise SystemExit(f"image-meta.json 的 {k}={d[k]!r} 与可信清单 {expected!r} 不一致，疑似篡改或串包")

archives = [p for p in art_root.rglob("image.tar") if p.is_file() and p.stat().st_size > 0]
if len(archives) != exp_img_count:
    raise SystemExit(f"有效 image.tar 数量不符：期望 {exp_img_count}，实际 {len(archives)}")

kv = {
    "UB_NAME": name, "UB_IMAGE": image, "UB_PUSH_TAG": push_tag,
    "UB_PROMOTE_TAGS": " ".join(promote_tags), "UB_DOCKER_TARGETS_ALL": " ".join(plats),
    "UB_SHA": sha, "UB_VERSION": spec.get("version") or "", "UB_SHORT_SHA": (sha[:7] if sha else "unknown"),
}
for k, v in kv.items():
    print(f"export {k}={shlex.quote(str(v))}")
PY
)"
  rm -f "$meta_list_tmp"
  eval "$spec_env_out"
else
  # 无 manifest 的本地调试兼容模式（仍需严格校验自报字段）
  meta="$(head -1 "$meta_list_tmp")"
  rm -f "$meta_list_tmp"
  eval "$(ub_python meta-env --meta "$meta")"
  : "${UB_NAME:?}" "${UB_IMAGE:?}" "${UB_PUSH_TAG:?}" "${UB_DOCKER_TARGETS_ALL:-${UB_DOCKER_TARGETS:-}}"
fi

for t in $UB_PUSH_TAG $UB_PROMOTE_TAGS; do
  python3 -c 'import re,sys; sys.exit(0 if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", sys.argv[1]) else 1)' "$t" \
    || die "非法 Docker tag: $t"
done

expected="$(printf '%s\n' $UB_DOCKER_TARGETS_ALL | sort -u | tr '\n' ' ' | sed 's/ $//')"
[ -n "$expected" ] || die "期望平台清单为空，拒绝发布"
log "发布 $UB_NAME ($UB_VERSION) -> $UB_IMAGE:$UB_PUSH_TAG；期望平台: [$expected]；晋升标签: [${UB_PROMOTE_TAGS}]"

need docker
need skopeo

[ -n "${GITHUB_TOKEN:-}" ] || die "缺少 GITHUB_TOKEN，无法推送 GHCR"
export REGISTRY_AUTH_FILE="${REGISTRY_AUTH_FILE:-$HOME/.config/containers/auth.json}"
mkdir -p "$(dirname "$REGISTRY_AUTH_FILE")"
log "登录 ghcr.io（actor=${GITHUB_ACTOR:-unknown}）"
printf '%s' "$GITHUB_TOKEN" | docker login ghcr.io -u "${GITHUB_ACTOR:-github-actions}" --password-stdin
printf '%s' "$GITHUB_TOKEN" | skopeo login ghcr.io -u "${GITHUB_ACTOR:-github-actions}" --password-stdin

mapfile -t archives < <(find "$UB_ARTIFACTS" -name 'image.tar' -type f -size +0c | sort)
[ "${#archives[@]}" -gt 0 ] || die "$UB_NAME 没有任何非空 OCI archive，发布失败"
log "找到 ${#archives[@]} 个 OCI archive"

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# 1) 先推 staging 标签并合成候选镜像（不触碰任何正式 sha / latest 标签）
run_tag="${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-0}-$$"
stage_refs=()
i=0
for a in "${archives[@]}"; do
  sr="$UB_IMAGE:stage-${UB_SHORT_SHA}-${run_tag}-${i}"
  log "推送候选分架构镜像 -> $sr"
  skopeo copy --all --retry-times 3 "oci-archive:${a}" "docker://$sr"
  stage_refs+=("$sr")
  i=$((i + 1))
done

if [ "${#archives[@]}" -gt 1 ]; then
  cand="$UB_IMAGE:verify-${UB_SHORT_SHA}-${run_tag}"
  log "合成候选 manifest list -> $cand"
  docker buildx imagetools create --tag "$cand" "${stage_refs[@]}"
else
  cand="${stage_refs[0]}"
fi

# 2) 读取候选 manifest 的真实平台清单（支持 index 与单平台 manifest 两种格式）
inspect_ok=0
for _ in 1 2 3 4 5; do
  if docker buildx imagetools inspect --raw "$cand" > "$workdir/manifest.json" 2>/dev/null; then
    inspect_ok=1
    break
  fi
  sleep 2
done
[ "$inspect_ok" = "1" ] || die "无法读取候选镜像 manifest: $cand"

python3 - "$workdir/manifest.json" "$workdir/plats.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
plats, unknown = [], 0
if isinstance(d, dict) and d.get("manifests"):
    for m in d.get("manifests") or []:
        p = (m or {}).get("platform") or {}
        os_, ar = p.get("os"), p.get("architecture")
        if not os_ or not ar:
            continue
        if os_ == "unknown" or ar == "unknown":
            unknown += 1
            continue
        plats.append(f"{os_}/{ar}")
    out = {"kind": "index", "platforms": sorted(set(plats)), "unknown": unknown}
else:
    out = {"kind": "single", "platforms": [], "unknown": 0}
json.dump(out, open(sys.argv[2], "w", encoding="utf-8"))
PY

kind="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["kind"])' "$workdir/plats.json")"
if [ "$kind" = "single" ]; then
  # 单平台 manifest 没有 manifests 数组：从镜像 config 读取真实 os/architecture，绝不 fail-open
  skopeo inspect --config "docker://$cand" > "$workdir/config.json"
  python3 - "$workdir/plats.json" "$workdir/config.json" <<'PY'
import json, sys
p = json.load(open(sys.argv[1], encoding="utf-8"))
cfg = json.load(open(sys.argv[2], encoding="utf-8"))
os_, ar = cfg.get("os"), cfg.get("architecture")
p["platforms"] = [f"{os_}/{ar}"] if (os_ and ar) else []
json.dump(p, open(sys.argv[1], "w", encoding="utf-8"))
PY
fi

actual="$(python3 -c 'import json,sys; print(" ".join(sorted(set(json.load(open(sys.argv[1]))["platforms"]))))' "$workdir/plats.json")"
unknown_count="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["unknown"])' "$workdir/plats.json")"
log "实际平台清单: [${actual:-<空>}]（unknown 条目: ${unknown_count}）"

if [ "${unknown_count:-0}" != "0" ]; then
  die "候选镜像 index 含 $unknown_count 个 unknown/unknown 条目（provenance/SBOM attestation 残留），拒绝发布。请将 docker.provenance 保持 false"
fi
if [ -z "$actual" ] || [ "$(printf '%s\n' $actual | sort -u | tr '\n' ' ' | sed 's/ $//')" != "$expected" ]; then
  die "候选镜像平台清单与期望不符：期望 [$expected]，实际 [$actual]。已拦截，未写 sha 标签、未移动 latest"
fi
log "平台清单硬校验通过"

# 3) 平台校验通过后才写不可变 push 标签，并按固定 digest 晋升标签
skopeo copy --all --retry-times 3 "docker://$cand" "docker://$UB_IMAGE:$UB_PUSH_TAG"
cand_digest="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$cand")"
skopeo copy --all --retry-times 3 "docker://$UB_IMAGE@$cand_digest" "docker://$UB_IMAGE:$UB_PUSH_TAG" >/dev/null
digest="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$UB_IMAGE:$UB_PUSH_TAG")"
[ -n "$digest" ] && [ "$digest" = "$cand_digest" ] || die "push 标签 $UB_PUSH_TAG digest=$digest 与已验证候选 $cand_digest 不一致"
log "已验证镜像摘要: $digest"

promo_failed=0
for t in $UB_PROMOTE_TAGS; do
  log "晋升 $UB_IMAGE:$t <- $digest"
  if ! skopeo copy --all --retry-times 3 "docker://$UB_IMAGE@$digest" "docker://$UB_IMAGE:$t"; then
    warn "晋升标签 $t 时 skopeo copy 失败"
    promo_failed=1
  fi
done

# 无论晋升中途是否出错，都把所有标签的 digest 复核完再统一结论
mismatch=0
for t in $UB_PROMOTE_TAGS; do
  d2="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$UB_IMAGE:$t" 2>/dev/null || echo none)"
  if [ "$d2" != "$digest" ]; then
    warn "标签 $UB_IMAGE:$t digest=$d2，期望 $digest"
    mismatch=1
  fi
done
[ "$promo_failed" = "0" ] && [ "$mismatch" = "0" ] || die "标签晋升失败或晋升后 digest 不一致（部分标签可能已移动，请查看上方明细）"
log "标签晋升完成，全部指向 $digest"

mkdir -p "${UB_OUT:-/tmp/ub-out}"
python3 - "${UB_OUT:-/tmp/ub-out}/published-${UB_NAME}.json" "$digest" <<'PY'
import json, os, sys
out = {
    "name": os.environ["UB_NAME"],
    "sha": os.environ["UB_SHA"],
    "version": os.environ["UB_VERSION"],
    "image": os.environ["UB_IMAGE"],
    "push_tag": os.environ["UB_PUSH_TAG"],
    "promoted_tags": os.environ.get("UB_PROMOTE_TAGS", "").split(),
    "digest": sys.argv[2],
    "platforms": os.environ.get("UB_DOCKER_TARGETS_ALL", "").split(),
    "status": "success",
}
json.dump(out, open(sys.argv[1], "w"), indent=2, ensure_ascii=False)
print(json.dumps(out, indent=2, ensure_ascii=False))
PY
