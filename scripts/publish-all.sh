#!/usr/bin/env bash
# 按可信 plan-manifest 把构建产物按项目归组并逐个发布。
#
# 安全与正确性约束：
#   - name / entry 只取可信 manifest（或经严格正则校验的值），绝不直接把 JSON 字段拼路径（防 ../ 目录穿越）；
#   - 同一项目的全部期望 entry 都必须存在 result.json 且 status=success，缺一不发布该项目；
#   - 每个 entry 目录只复制一次，按 entry 子目录隔离 image.tar / image-meta.json；
#   - 单个项目发布失败不阻断其余项目，所有项目处理完后汇总非零退出。
#
# 用法: publish-all.sh image|release
set -euo pipefail
source "$(dirname "$0")/lib.sh"

what="${1:?用法: publish-all.sh image|release}"
case "$what" in image|release) ;; *) die "未知发布类型: $what" ;; esac
: "${UB_ARTIFACTS:?UB_ARTIFACTS 未设置（actions/download-artifact 的输出目录）}"

SCRIPT_DIR_ABS="$(cd "$(dirname "$0")" && pwd)"
log "按项目归组 artifact（模式=$what）：$UB_ARTIFACTS"

python3 - "$what" "$SCRIPT_DIR_ABS" <<'PY'
import json, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path

what = sys.argv[1]
script_dir = sys.argv[2]
root = Path(os.environ["UB_ARTIFACTS"]).resolve()
manifest_file = os.environ.get("UB_PLAN_MANIFEST", "")
group_only = os.environ.get("UB_GROUP_ONLY", "") == "true"
allow_no_manifest = group_only or os.environ.get("UB_ALLOW_NO_MANIFEST", "") == "true"
name_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
entry_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

manifest_projects = {}
if manifest_file:
    mp = Path(manifest_file)
    if not mp.is_file():
        print(f"ERROR: 可信计划清单不存在: {manifest_file}", file=sys.stderr)
        sys.exit(1)
    doc = json.loads(mp.read_text(encoding="utf-8"))
    if isinstance(doc, dict) and isinstance(doc.get("projects"), dict):
        manifest_projects = doc["projects"]
elif not allow_no_manifest:
    print("ERROR: 未提供 UB_PLAN_MANIFEST（可信计划清单），拒绝发布", file=sys.stderr)
    sys.exit(1)

for k, spec in list(manifest_projects.items()):
    if not isinstance(k, str) or not name_re.match(k) or k in {".", ".."} or not isinstance(spec, dict):
        print(f"ERROR: 清单中存在非法项目名 {k!r}", file=sys.stderr)
        sys.exit(1)

# 索引构建产物：只接受 (name, entry) 均在期望集合内（无清单模式则严格正则）的结果
res_index = {}
dup_keys = set()
for p in sorted(root.rglob("result.json")):
    if not p.is_file():
        continue
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print(f"WARN: 无法解析的 result.json，跳过: {p}", file=sys.stderr)
        continue
    if not isinstance(d, dict):
        continue
    name, entry = d.get("name"), d.get("entry")
    if not isinstance(name, str) or not name_re.match(name) or name in {".", ".."}:
        print(f"WARN: 非法项目名 result.json 已忽略: {p} name={name!r}", file=sys.stderr)
        continue
    if not isinstance(entry, str) or not entry_re.match(entry) or entry in {".", ".."}:
        print(f"WARN: 非法 entry 名 result.json 已忽略: {p} entry={entry!r}", file=sys.stderr)
        continue
    if manifest_projects:
        spec = manifest_projects.get(name)
        allowed_entries = {e.get("entry") for e in (spec or {}).get("expected_entries", [])}
        if spec is None or entry not in allowed_entries:
            print(f"WARN: result.json 的 (name={name}, entry={entry}) 不在可信清单内，已忽略", file=sys.stderr)
            continue
    key = (name, entry)
    if key in res_index:
        dup_keys.add(key)
    res_index[key] = (p.parent, d)

# 兼容本地无清单调试：从发现到的 result.json 合成宽松 spec（name/entry 已过严格正则）
specs = dict(manifest_projects)
if not specs and not manifest_projects and (group_only or allow_no_manifest):
    for name in sorted({k[0] for k in res_index}):
        entries = []
        has_meta = False
        for (n, e), (edir, d) in sorted(res_index.items()):
            if n != name:
                continue
            is_docker = (edir / "image-meta.json").is_file() or bool(d.get("has_image"))
            has_meta = has_meta or is_docker
            entries.append({"entry": e, "docker": is_docker, "docker_targets": d.get("docker_targets") or []})
        specs[name] = {
            "name": name, "docker": has_meta, "release": True, "release_binary": True,
            "expected_entries": entries,
        }

# 选出该模式下有发布需求的项目
candidates = []
for name, spec in specs.items():
    exp_entries = spec.get("expected_entries") or []
    if what == "image":
        n_img = sum(1 for e in exp_entries if e.get("docker"))
        if spec.get("docker") and n_img > 0:
            candidates.append((name, spec, n_img))
    else:
        if spec.get("release_mode") == "mirror-assets":
            if spec.get("release"):
                candidates.append((name, spec, 0))
            continue
        rel_bin = spec.get("release_binary")
        if rel_bin is None:
            rel_bin = True
        if spec.get("release") and rel_bin:
            candidates.append((name, spec, 0))

if not candidates:
    print(f"{what} 模式：没有声明需要发布的项目，跳过")
    sys.exit(0)

group_root = Path(tempfile.mkdtemp(prefix="ub-group-"))
ok = 0
failed = 0
try:
    for name, spec, n_img in candidates:
        print(f"\n================ 处理项目: {name} ({what}) ================")
        exp_entries = spec.get("expected_entries") or []
        problems = []
        seen_entry_dirs = []
        for ee in exp_entries:
            ename = ee.get("entry") or name
            key = (name, ename)
            if key in dup_keys:
                problems.append(f"entry {ename} 存在多份 result.json")
                continue
            if key not in res_index:
                problems.append(f"缺少 entry {ename} 的 result.json（可能构建前就失败）")
                continue
            edir, r = res_index[key]
            if r.get("status") != "success":
                problems.append(f"entry {ename} 构建状态={r.get('status')}（{r.get('error') or '无错误说明'}）")
                continue
            seen_entry_dirs.append((ename, edir, ee))
            if what == "image" and ee.get("docker"):
                tar = edir / "image.tar"
                if not tar.is_file() or tar.stat().st_size == 0:
                    problems.append(f"entry {ename} 缺少非空 image.tar")

        if problems:
            for msg in problems:
                print(f"::error::[{name}] {msg}", file=sys.stderr)
            print(f"跳过 {name} 的 {what} 发布（构建结果不完整或未全部通过，绝不发布残缺镜像/资产）")
            failed += 1
            continue

        gdir = group_root / name
        for ename, edir, _ in seen_entry_dirs:
            shutil.copytree(edir, gdir / ename, dirs_exist_ok=True)

        if what == "release" and spec.get("release_mode") == "mirror-assets":
            expected_names = spec.get("release_assets") or []
            missing_assets = []
            for aname in expected_names:
                ok_found = any(
                    p.is_file() and p.stat().st_size > 0 and (p.parent / (p.name + ".sha256")).is_file()
                    for p in gdir.rglob(aname)
                )
                if not ok_found:
                    missing_assets.append(aname)
            if missing_assets:
                print(f"::error::[{name}] 缺少原样镜像资产或 .sha256 校验文件: {missing_assets}")
                failed += 1
                continue
        elif what == "release" and not any(gdir.rglob("*.tar.gz")):
            print(f"::error::[{name}] 没有打出任何 .tar.gz 二进制包，拒绝发布空 Release")
            failed += 1
            continue

        if group_only:
            print(f"[group-only] {name} 归组完成: {gdir}")
            ok += 1
            continue

        spec_path = group_root / f"{name}.{what}-spec.json"
        spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        env = dict(os.environ)
        env["UB_ARTIFACTS"] = str(gdir)
        env["UB_PUBLISH_SPEC"] = str(spec_path)
        rc = subprocess.run(["bash", str(Path(script_dir) / f"publish-{what}.sh")], env=env).returncode
        if rc == 0:
            ok += 1
            print(f"[OK] 项目 {name} {what} 发布成功")
        else:
            failed += 1
            print(f"::error::项目 {name} 的 {what} 发布失败 (rc={rc})，继续处理其余项目")
finally:
    shutil.rmtree(group_root, ignore_errors=True)

print(f"\n{what} 发布汇总：共 {len(candidates)} 个候选项目，成功 {ok}，失败 {failed}")
sys.exit(1 if failed > 0 else 0)
PY
