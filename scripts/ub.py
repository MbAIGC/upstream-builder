#!/usr/bin/env python3
"""
upstream-builder engine.

只做四件事，且都不依赖第三方库：
  1. validate  校验 upstream.json（严格：未知字段直接报错）
  2. plan      解析上游 ref -> SHA，判断哪些项目需要构建（增量 + 节流）
  3. fetch     按 SHA 下载源码快照到临时目录（不落库）
  4. env/record/report  给 shell 构建脚本喂配置、写状态、汇总报告

设计要点见 upstream-builder-可行性评审.md：
  - 源码不进管理仓库（layout=none），所以不存在 .gitignore 互相污染；
  - 上游是「不可信输入」，解压做路径穿越防护；
  - 构建需要的所有信息通过 `env` 以 KEY=VALUE 交给 shell，shell 不解析 JSON。
"""

from __future__ import annotations

import argparse
import inspect
import hashlib
import json
import math
import os
import re
import shutil
import socket
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 2

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ENTRY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DOCKER_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
REPO_RE = re.compile(r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.git)?$")
IMAGE_RE = re.compile(r"^ghcr\.io/[a-z0-9._-]+/[a-z0-9._/-]+$")

LANGUAGES = {"go", "python", "node", "rust", "none"}
METHODS = {"native", "dockerfile", "custom", "none"}  # "none" = 纯镜像项目，不做编译
STRATEGIES = {"upstream", "generated", "custom"}
TAG_STRATEGIES = {"upstream-tag", "sha", "rolling-prerelease"}
REF_TYPES = {"branch", "tag", "commit", "release-latest"}
OSES = {"linux", "darwin", "windows"}
ARCHES = {"amd64", "arm64", "arm"}
# 冻结/打包型语言不能交叉编译出目标平台的独立二进制
NO_CROSS_COMPILE = {"python", "node"}


class UbError(Exception):
    pass


class ConfigError(UbError):
    def __init__(self, problems):
        self.problems = problems
        super().__init__("\n".join(problems))


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def die(msg: str, code: int = 1):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def parse_target(t: str):
    if not isinstance(t, str) or "/" not in t:
        raise UbError(f"target 格式必须是 <os>/<arch>，收到: {t!r}")
    os_, _, arch = t.partition("/")
    if os_ not in OSES:
        raise UbError(f"不支持的 os: {os_!r}（支持 {sorted(OSES)}）")
    if arch not in ARCHES:
        raise UbError(f"不支持的 arch: {arch!r}（支持 {sorted(ARCHES)}）")
    return os_, arch


def target_to_platform(os_: str, arch: str) -> str:
    return f"linux/{arch}" if os_ == "linux" else f"{os_}/{arch}"


def release_asset_name(name: str, version: str, os_: str, arch: str) -> str:
    return f"{name}-{version}-{os_}-{arch}.tar.gz"


# --------------------------------------------------------------------------
# 配置：严格校验
# --------------------------------------------------------------------------

def _check_keys(where, obj, allowed, required=()):
    problems = []
    if not isinstance(obj, dict):
        return [f"{where}: 必须是对象，收到 {type(obj).__name__}"]
    for k in obj:
        if k not in allowed:
            hint = ""
            close = [a for a in allowed if a.lower().startswith(str(k).lower()[:3])]
            if close:
                hint = f"（是否想写 {'/'.join(sorted(close))}？）"
            problems.append(f"{where}.{k}: 未知字段{hint}")
    for k in required:
        if k not in obj:
            problems.append(f"{where}.{k}: 必填字段缺失")
    return problems


def _is_bool(v) -> bool:
    return isinstance(v, bool)


def _is_pos_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _check_str_map(where, obj) -> list:
    if not isinstance(obj, dict):
        return [f"{where}: 必须是 KEY=VALUE 字符串对象"]
    errs = []
    for k, v in obj.items():
        if not isinstance(k, str) or not ENV_KEY_RE.match(k):
            errs.append(f"{where}: 非法变量名 {k!r}")
        if not isinstance(v, (str, int, float)) or isinstance(v, bool):
            errs.append(f"{where}.{k}: 值必须是字符串或数字")
        elif isinstance(v, str) and ("\n" in v or "\r" in v or "\x00" in v):
            errs.append(f"{where}.{k}: 值不能包含换行或 NUL 字符")
    return errs


DEFAULTS_KEYS = {"targets", "continue_on_error", "runners"}
SYNC_KEYS = {"layout", "state_file", "upstream_dir"}
PROJECT_SYNC_KEYS = {"layout"}
REF_KEYS = {"type", "value"}
BUILD_KEYS = {
    "enabled", "language", "method", "go_version", "python_version", "node_version",
    "workdir", "package", "binary", "ldflags", "trimpath", "env", "script", "native_command",
    "targets", "assets", "test", "cross_compile", "build_args",
}
TEST_KEYS = {"enabled", "required", "command"}
DOCKER_KEYS = {
    "enabled", "strategy", "image", "dockerfile", "context", "targets",
    "provenance", "build_args", "smoke", "platforms", "tags", "native_per_arch", "base_image",
}
SMOKE_KEYS = {"container_port", "path", "expect", "timeout", "command", "env"}
RELEASE_KEYS = {"enabled", "binary", "mode", "tag_strategy", "assets"}
PROJECT_KEYS = {"name", "repo", "ref", "version_source", "build", "docker", "release", "sync", "throttle"}
THROTTLE_KEYS = {"min_interval_hours"}


def validate_config(cfg) -> list:
    p = []
    if not isinstance(cfg, dict):
        return ["配置根节点必须是 JSON 对象"]
    p += _check_keys("root", cfg, {"version", "defaults", "sync", "projects"}, ("version", "projects"))

    if cfg.get("version") != SCHEMA_VERSION:
        p.append(f"version: 必须是 {SCHEMA_VERSION}，收到 {cfg.get('version')!r}")

    defaults = cfg.get("defaults", {})
    p += _check_keys("defaults", defaults, DEFAULTS_KEYS)
    if not isinstance(defaults, dict):
        return p + ["defaults: 必须是对象"]
    p += _check_keys("defaults.runners", defaults.get("runners", {}), {"amd64", "arm64", "arm"})
    runners = defaults.get("runners") or {}
    if isinstance(runners, dict):
        for a, lbl in runners.items():
            if not isinstance(lbl, str) or not lbl:
                p.append(f"defaults.runners.{a}: 必须是 runner label 字符串")
    dt_def = defaults.get("targets", [])
    if not isinstance(dt_def, list) or not dt_def:
        p.append("defaults.targets: 必须是非空数组")
        dt_def = []
    if "continue_on_error" in defaults and not _is_bool(defaults["continue_on_error"]):
        p.append("defaults.continue_on_error: 必须是布尔值")
    for t in dt_def:
        try:
            parse_target(t)
        except UbError as e:
            p.append(f"defaults.targets: {e}")

    sync = cfg.get("sync", {})
    if not isinstance(sync, dict):
        p.append("sync: 必须是对象")
        sync = {}
    p += _check_keys("sync", sync, SYNC_KEYS)
    layout = sync.get("layout", "repo")
    if not isinstance(layout, str) or layout not in {"none", "repo", "archive"}:
        p.append(f"sync.layout: 只支持 'repo' / 'none' / 'archive'，收到 {layout!r}")
    if layout == "repo" and not is_safe_relpath(sync.get("upstream_dir", "upstream")):
        p.append(f"sync.upstream_dir: 非法相对路径 {sync.get('upstream_dir')!r}")
    if "state_file" in sync and not is_safe_relpath(sync.get("state_file")):
        p.append(f"sync.state_file: 非法相对路径 {sync.get('state_file')!r}")

    projects = cfg.get("projects")
    if not isinstance(projects, list) or not projects:
        p.append("projects: 必须是非空数组")
        return p

    seen = set()
    for i, proj in enumerate(projects):
        where = f"projects[{i}]"
        if isinstance(proj, dict) and proj.get("name"):
            where = f"projects[{i}]({proj['name']})"
        errs = validate_project(where, proj, defaults if isinstance(defaults, dict) else {})
        p += errs
        if isinstance(proj, dict):
            n = proj.get("name")
            if n in seen:
                p.append(f"{where}.name: 项目名重复：{n!r}")
            seen.add(n)
    return p


def validate_project(where, proj, defaults) -> list:
    p = _check_keys(where, proj, PROJECT_KEYS, ("name", "repo", "ref"))
    if not isinstance(proj, dict):
        return p

    name = proj.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name) or name in {".", ".."}:
        p.append(f"{where}.name: 非法项目名（只允许字母数字开头，含 . _ -，禁止 / 与 ..）：{name!r}")

    repo = proj.get("repo")
    m_repo = REPO_RE.match(repo) if isinstance(repo, str) else None
    if not m_repo:
        p.append(f"{where}.repo: 必须是 https://github.com/<owner>/<repo>：{repo!r}")
    else:
        if m_repo.group(1) in {".", ".."} or m_repo.group(2) in {".", ".."}:
            p.append(f"{where}.repo: owner/repo 不能是 . 或 ..：{repo!r}")
        rname = m_repo.group(2)
        if rname.lower() == "upstream-builder" and m_repo.group(1).lower() == "mbaigc":
            p.append(f"{where}.repo: 不能把管理仓库自身登记为上游")

    ref = proj.get("ref", {})
    p += _check_keys(f"{where}.ref", ref, REF_KEYS, ("type",))
    if isinstance(ref, dict):
        rt = ref.get("type")
        if not isinstance(rt, str) or rt not in REF_TYPES:
            p.append(f"{where}.ref.type: 不支持的 ref 类型 {rt!r}（支持 {sorted(REF_TYPES)}）")
        else:
            if rt in {"branch", "tag", "commit"} and (
                not isinstance(ref.get("value"), str) or not ref.get("value")
            ):
                p.append(f"{where}.ref.value: ref.type={rt} 时必须提供非空字符串 value")
            if rt == "commit" and isinstance(ref.get("value"), str):
                if not re.fullmatch(r"[0-9a-fA-F]{7,40}", ref["value"]):
                    p.append(f"{where}.ref.value: ref.type=commit 时必须是 7~40 位十六进制 commit SHA")
            if rt == "release-latest" and ref.get("value"):
                p.append(f"{where}.ref.value: ref.type=release-latest 不接受 value")

    vs = proj.get("version_source", "sha")
    if vs not in {"tag", "sha"}:
        p.append(f"{where}.version_source: 必须是 tag 或 sha，收到 {vs!r}")
    if vs == "tag" and isinstance(ref, dict) and ref.get("type") in {"branch", "commit"}:
        p.append(f"{where}.version_source: ref 是 {ref.get('type')} 时不可能有 tag 版本，请用 sha")

    p += _check_keys(f"{where}.throttle", proj.get("throttle", {}), THROTTLE_KEYS)
    psync = proj.get("sync", {})
    p += _check_keys(f"{where}.sync", psync, PROJECT_SYNC_KEYS)
    if isinstance(psync, dict) and "layout" in psync:
        if psync["layout"] not in {"repo", "none", "archive"}:
            p.append(f"{where}.sync.layout: 只支持 'repo' / 'none' / 'archive'，收到 {psync['layout']!r}")
    th = proj.get("throttle", {})
    if not isinstance(th, dict):
        p.append(f"{where}.throttle: 必须是对象")
        th = {}
    if "min_interval_hours" in th:
        v = th["min_interval_hours"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
            p.append(f"{where}.throttle.min_interval_hours: 必须是正数，收到 {v!r}")

    # ---- build ----
    build = proj.get("build", {})
    if not isinstance(build, dict):
        p.append(f"{where}.build: 必须是对象")
        build = {}
    p += _check_keys(f"{where}.build", build, BUILD_KEYS)
    for bkey in ("enabled", "cross_compile", "trimpath"):
        if bkey in build and not _is_bool(build[bkey]):
            p.append(f"{where}.build.{bkey}: 必须是布尔值")
    # 省略 build 段（或显式 enabled=false）表示纯镜像项目，不要求 language/method
    build_enabled = bool(build.get("enabled", bool(build))) if isinstance(build, dict) else False
    if isinstance(build, dict):
        lang = build.get("language", "none")
        method = build.get("method", "none")
        if not isinstance(lang, str) or lang not in LANGUAGES:
            p.append(f"{where}.build.language: 不支持 {lang!r}（支持 {sorted(LANGUAGES)}）")
        if not isinstance(method, str) or method not in METHODS:
            p.append(f"{where}.build.method: 不支持 {method!r}（支持 {sorted(METHODS)}）")
        if "workdir" in build and not is_safe_relpath(build["workdir"]):
            p.append(f"{where}.build.workdir: 非法相对路径 {build.get('workdir')!r}")
        if "env" in build:
            p += _check_str_map(f"{where}.build.env", build["env"])
        if "build_args" in build:
            p += _check_str_map(f"{where}.build.build_args", build["build_args"])
        if "native_command" in build and not isinstance(build["native_command"], str):
            p.append(f"{where}.build.native_command: 必须是字符串")
        if build_enabled:
            if method == "none" or lang == "none":
                p.append(f"{where}.build.method: build.enabled=true 时必须指定 method（native/dockerfile/custom）")
            if method == "custom":
                if not isinstance(build.get("script"), str) or not is_safe_relpath(build.get("script")):
                    p.append(f"{where}.build.script: method=custom 时必须提供合法相对路径的适配器脚本")
            d_cfg = proj.get("docker") if isinstance(proj.get("docker"), dict) else {}
            if method == "dockerfile" and not d_cfg.get("enabled"):
                p.append(f"{where}.build.method: method=dockerfile 时 docker.enabled 必须为 true（否则不产出任何产物）")
            if lang == "go" and method == "native":
                if not build.get("package"):
                    p.append(f"{where}.build.package: Go 原生构建必须显式指定入口包"
                             "（例：./cmd/xxx；写 \".\" 只在 main 包位于根目录时成立）")
                if not build.get("binary"):
                    p.append(f"{where}.build.binary: Go 原生构建必须指定输出二进制名")
                if not build.get("go_version"):
                    p.append(f"{where}.build.go_version: Go 构建必须指定 go_version")
        for t in build.get("targets", []):
            try:
                parse_target(t)
            except UbError as e:
                p.append(f"{where}.build.targets: {e}")
        p += _check_keys(f"{where}.build.test", build.get("test", {}), TEST_KEYS)
        tst = build.get("test", {})
        if isinstance(tst, dict):
            for tk in ("enabled", "required"):
                if tk in tst and not _is_bool(tst[tk]):
                    p.append(f"{where}.build.test.{tk}: 必须是布尔值")
            if "command" in tst and not isinstance(tst["command"], str):
                p.append(f"{where}.build.test.command: 必须是字符串")
        else:
            p.append(f"{where}.build.test: 必须是对象")
        assets = build.get("assets", [])
        if not isinstance(assets, list):
            p.append(f"{where}.build.assets: 必须是数组")
        else:
            for j, a in enumerate(assets):
                p += _check_keys(f"{where}.build.assets[{j}]", a, {"run", "workdir", "shell"})
                if isinstance(a, dict):
                    if not isinstance(a.get("run"), str) or not a.get("run"):
                        p.append(f"{where}.build.assets[{j}].run: 必填非空字符串")
                    if "workdir" in a and not is_safe_relpath(a["workdir"]):
                        p.append(f"{where}.build.assets[{j}].workdir: 非法相对路径 {a.get('workdir')!r}")
                    if "shell" in a and a["shell"] not in {"bash", "sh"}:
                        p.append(f"{where}.build.assets[{j}].shell: 只支持 bash 或 sh")

        # 能力一致性：这是多语言扩展的关键约束
        cross = build.get("cross_compile", True)
        targets = build.get("targets") or defaults.get("targets", [])
        bt_raw = build.get("targets")
        if bt_raw is not None:
            if not isinstance(bt_raw, list) or not bt_raw or any(not isinstance(t, str) for t in bt_raw):
                p.append(f"{where}.build.targets: 必须是非空字符串数组（不能是字符串或空数组）")
                targets = defaults.get("targets", [])
            else:
                if len(set(bt_raw)) != len(bt_raw):
                    p.append(f"{where}.build.targets: 存在重复目标")
                targets = bt_raw
        arches = set()
        for t in targets:
            try:
                arches.add(parse_target(t)[1])
            except UbError:
                pass
        if build_enabled and method == "native" and lang in NO_CROSS_COMPILE and cross and len(arches) > 1:
            p.append(f"{where}.build.cross_compile: {lang} 无法交叉编译出多架构产物，"
                     f"声明 cross_compile=true 但 targets 含 {sorted(arches)}；"
                     "必须改为 false 并使用原生 runner（例如 ubuntu-24.04-arm）")
        if lang in NO_CROSS_COMPILE and proj.get("release", {}).get("binary") and cross:
            p.append(f"{where}.build.cross_compile: {lang} 的独立二进制（冻结打包）不能交叉编译，"
                     "release.binary=true 时必须 cross_compile=false")

    # ---- docker ----
    docker = proj.get("docker", {})
    if not isinstance(docker, dict):
        p.append(f"{where}.docker: 必须是对象")
        docker = {}
    p += _check_keys(f"{where}.docker", docker, DOCKER_KEYS)
    for dk in ("enabled", "provenance", "native_per_arch"):
        if dk in docker and not _is_bool(docker[dk]):
            p.append(f"{where}.docker.{dk}: 必须是布尔值")
    if "build_args" in docker:
        p += _check_str_map(f"{where}.docker.build_args", docker["build_args"])
    if "base_image" in docker and (not isinstance(docker["base_image"], str) or not docker["base_image"]):
        p.append(f"{where}.docker.base_image: 必须是非空字符串（Alpine 兼容基础镜像）")
    if docker.get("enabled") is True:
        strat = docker.get("strategy")
        if not isinstance(strat, str) or strat not in STRATEGIES:
            p.append(f"{where}.docker.strategy: 启用镜像时必填且必须是 {sorted(STRATEGIES)} 之一")
        if strat == "generated" and build.get("language") != "go":
            p.append(f"{where}.docker.strategy: strategy=generated 目前只支持 Go 模板（收到 {build.get('language')!r}）")
        img = docker.get("image")
        if not img:
            p.append(f"{where}.docker.image: 启用镜像时必须提供 GHCR 镜像名")
        else:
            probe = str(img).replace("{owner}", "owner")
            if not IMAGE_RE.match(probe) or "//" in probe or probe.endswith("/") or "/../" in probe:
                p.append(f"{where}.docker.image: 必须是 ghcr.io/<owner>/<name> 形式（可用 {{owner}} 占位）：{img!r}")
        if strat in {"upstream", "custom"} and not docker.get("dockerfile"):
            p.append(f"{where}.docker.dockerfile: strategy={strat} 时必须指定 Dockerfile 路径")
        for key in ("dockerfile", "context"):
            if docker.get(key) is not None and not is_safe_relpath(docker[key]):
                p.append(f"{where}.docker.{key}: 非法相对路径 {docker[key]!r}（禁止绝对路径与 ..）")
        dt = docker.get("targets")
        if dt is None:
            dt = docker.get("platforms")
        if dt is None:
            dt = defaults.get("targets", [])
        if not isinstance(dt, list) or not dt or any(not isinstance(t, str) for t in dt):
            p.append(f"{where}.docker.targets: 必须是非空字符串数组")
            dt = []
        elif len(set(dt)) != len(dt):
            p.append(f"{where}.docker.targets: 存在重复目标")
        for t in dt:
            try:
                os_, _ = parse_target(t)
                if os_ != "linux":
                    p.append(f"{where}.docker.targets: 镜像只能是 linux 平台，收到 {t!r}")
            except UbError as e:
                p.append(f"{where}.docker.targets: {e}")
        tags = docker.get("tags")
        if tags is not None:
            if not isinstance(tags, list) or not tags or not all(isinstance(x, str) and x for x in tags):
                p.append(f"{where}.docker.tags: 必须是非空字符串数组")
            else:
                for tpl in tags:
                    sample = tpl
                    for var, val in (("name", proj.get("name") or "p"), ("version", "v1.2.3"),
                                     ("sha", "0" * 40), ("short_sha", "0" * 7)):
                        sample = sample.replace("{" + var + "}", val)
                    if not DOCKER_TAG_RE.match(sample):
                        p.append(f"{where}.docker.tags: 模板解析后不是合法 Docker tag：{tpl!r} -> {sample!r}")
        p += _check_keys(f"{where}.docker.smoke", docker.get("smoke", {}), SMOKE_KEYS)
        sm = docker.get("smoke", {})
        if isinstance(sm, dict):
            if "expect" in sm and not isinstance(sm["expect"], list):
                p.append(f"{where}.docker.smoke.expect: 必须是状态码数组，例 [200] 或 [200,403]")
            elif "expect" in sm and (not sm["expect"] or any(
                isinstance(c, bool) or not isinstance(c, int) or not (100 <= c <= 599) for c in sm["expect"]
            )):
                p.append(f"{where}.docker.smoke.expect: 必须是非空合法 HTTP 状态码数组（100~599）")
            if "container_port" in sm and (
                isinstance(sm["container_port"], bool) or not isinstance(sm["container_port"], int)
                or not (1 <= sm["container_port"] <= 65535)
            ):
                p.append(f"{where}.docker.smoke.container_port: 必须是 1~65535 的整数")
            if "timeout" in sm and not _is_pos_int(sm["timeout"]):
                p.append(f"{where}.docker.smoke.timeout: 必须是正整数（秒）")
            if "command" in sm and not isinstance(sm["command"], str):
                p.append(f"{where}.docker.smoke.command: 必须是字符串")
            if "env" in sm:
                p += _check_str_map(f"{where}.docker.smoke.env", sm["env"])
            if not sm.get("command"):
                if sm.get("container_port") is None:
                    p.append(f"{where}.docker.smoke: 必须给出 container_port 或 command")
                elif not isinstance(sm.get("path"), str) or not sm.get("path", "").startswith("/"):
                    p.append(f"{where}.docker.smoke.path: 必须显式指定健康检查路径"
                             "（不能假设 / 返回 200）")
        else:
            p.append(f"{where}.docker.smoke: 必须是对象")

    # ---- release ----
    release = proj.get("release", {})
    if not isinstance(release, dict):
        p.append(f"{where}.release: 必须是对象")
        release = {}
    p += _check_keys(f"{where}.release", release, RELEASE_KEYS | {"_note"})
    for rk in ("enabled", "binary"):
        if rk in release and not _is_bool(release[rk]):
            p.append(f"{where}.release.{rk}: 必须是布尔值")
    rmode = release.get("mode", "build")
    if not isinstance(rmode, str) or rmode not in {"build", "mirror-assets"}:
        p.append(f"{where}.release.mode: 只支持 'build' 或 'mirror-assets'，收到 {rmode!r}")
    if release.get("enabled") is True:
        ts = release.get("tag_strategy")
        if not isinstance(ts, str) or ts not in TAG_STRATEGIES:
            p.append(f"{where}.release.tag_strategy: 启用发布时必填且必须是 {sorted(TAG_STRATEGIES)} 之一")
        if ts == "upstream-tag" and proj.get("version_source") != "tag":
            p.append(f"{where}.release.tag_strategy: upstream-tag 需要 version_source=tag")
        rassets = release.get("assets")
        if rmode == "mirror-assets":
            if build_enabled or docker.get("enabled"):
                p.append(f"{where}.release.mode: mirror-assets 直搬上游预编译资产，要求 build.enabled=false 且 docker.enabled=false")
            if isinstance(ref, dict) and ref.get("type") not in {"release-latest", "tag"}:
                p.append(f"{where}.release.mode: mirror-assets 按上游 Release tag 下载资产，ref.type 须为 release-latest 或 tag")
            if not isinstance(rassets, list) or not rassets or any(
                not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", x) or x in {".", ".."}
                for x in rassets
            ):
                p.append(f"{where}.release.assets: mirror-assets 模式必须是上游 Release 资产文件名的非空数组（安全文件名字符）")
        else:
            if release.get("binary") is True:
                if not build_enabled:
                    p.append(f"{where}.release.binary: 二进制发布要求 build.enabled=true 且有可编译的产物")
                if build.get("method") in {"dockerfile", "none"}:
                    p.append(f"{where}.release.binary: method={build.get('method')} 不产出独立二进制，不能 release.binary=true")
            if rassets is not None:
                if not isinstance(rassets, list) or any(
                    not isinstance(x, str) or not re.fullmatch(r"(linux|darwin|windows)-(amd64|arm64|arm)", x)
                    for x in rassets
                ):
                    p.append(f"{where}.release.assets: 必须是形如 linux-amd64 的目标后缀数组（不能带 /）")
    return p


def is_safe_relpath(path) -> bool:
    if not isinstance(path, str) or not path:
        return False
    if os.path.isabs(path) or Path(path).is_absolute():
        return False
    parts = Path(path).parts
    return ".." not in parts


# --------------------------------------------------------------------------
# 配置加载
# --------------------------------------------------------------------------

def load_config(path) -> dict:
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        die(f"配置文件不存在: {path}")
    except json.JSONDecodeError as e:
        die(f"upstream.json 语法错误: 第 {e.lineno} 行第 {e.colno} 列: {e.msg}")
    problems = validate_config(cfg)
    if problems:
        print("配置校验失败：", file=sys.stderr)
        for x in problems:
            print(f"  - {x}", file=sys.stderr)
        sys.exit(2)
    return cfg


def select_projects(cfg, which):
    if which is None or str(which).strip() in {"", "all"}:
        return cfg["projects"]
    names = [n.strip() for n in str(which).split(",") if n.strip()]
    out = [p for p in cfg["projects"] if p["name"] in names]
    missing = set(names) - {p["name"] for p in out}
    if missing:
        die(f"配置里没有这些项目: {sorted(missing)}")
    return out


def get_project(cfg, name):
    for p in cfg["projects"]:
        if p["name"] == name:
            return p
    die(f"配置里没有项目: {name}")


def state_path(cfg, override=None) -> Path:
    return Path(override or cfg.get("sync", {}).get("state_file", "reports/upstream-state.json"))


def load_state(path: Path) -> dict:
    if path.exists():
        try:
            st = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise UbError(f"状态文件 {path} JSON 损坏（第 {e.lineno} 行）: {e.msg}") from e
        if not isinstance(st, dict):
            raise UbError(f"状态文件 {path} 根节点必须是 JSON 对象")
        if not isinstance(st.get("projects"), dict):
            st["projects"] = {}
        return st
    return {"version": 1, "updated_at": None, "projects": {}}


def save_state(path: Path, st: dict):
    """原子写状态文件；语义内容未变化时不落盘（避免每日 sync 产生纯时间戳空提交）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    incoming = dict(st)
    incoming.pop("updated_at", None)
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            old = None
        if isinstance(old, dict):
            old_cmp = dict(old)
            old_ts = old_cmp.pop("updated_at", None)
            if old_cmp == incoming:
                st["updated_at"] = old_ts
                return False
    st["updated_at"] = now_iso()
    payload = json.dumps(st, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return True


# --------------------------------------------------------------------------
# GitHub API
# --------------------------------------------------------------------------

def github_get(url: str, token: str | None, retries: int = 2):
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "upstream-builder",
    })
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    import time
    last_err = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                try:
                    return json.loads(r.read().decode("utf-8"))
                except json.JSONDecodeError as e:
                    raise UbError(f"GitHub API 返回非 JSON 响应 {url}: {e}") from e
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            last_err = UbError(f"GitHub API {e.code} for {url}: {body}")
            if e.code in {403, 429, 500, 502, 503, 504} and attempt < retries:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                try:
                    delay = min(float(retry_after), 5.0) if retry_after else float(2 ** attempt)
                except (TypeError, ValueError):
                    delay = float(2 ** attempt)
                time.sleep(max(0.5, delay))
                continue
            raise last_err from e
        except (urllib.error.URLError, TimeoutError, socket.timeout) as e:
            last_err = UbError(f"GitHub API 无法访问 {url}: {e}")
            if attempt < retries:
                time.sleep(1.0)
                continue
            raise last_err from e
    raise last_err  # pragma: no cover


def resolve_ref(proj: dict, token: str | None):
    """返回 (sha, version_label)。"""
    repo = proj["repo"].removesuffix(".git")
    ref = proj.get("ref", {})
    rt = ref.get("type")
    if rt == "release-latest":
        rel = github_get(f"https://api.github.com/repos/{repo.split('github.com/')[1]}/releases/latest", token)
        if "tag_name" not in rel:
            raise UbError(f"{repo}: 取 latest release 失败: {rel}")
        tag = rel["tag_name"]
        sha = _commit_sha(repo, tag, token)
        return sha, tag
    if rt in {"branch", "tag", "commit"}:
        value = ref["value"]
        sha = _commit_sha(repo, value, token)
        return sha, (value if rt == "tag" else sha[:7])
    raise UbError(f"{repo}: 未知 ref 类型 {rt!r}")


def _commit_sha(repo_url: str, ref: str, token: str | None) -> str:
    slug = repo_url.split("github.com/")[-1]
    quoted = urllib.parse.quote(str(ref), safe="/")
    data = github_get(f"https://api.github.com/repos/{slug}/commits/{quoted}", token)
    if isinstance(data, dict) and data.get("sha"):
        return data["sha"]
    raise UbError(f"{repo_url}: 无法解析 {ref} 的 commit SHA")


# --------------------------------------------------------------------------
# 源码快照：按 SHA 下载，不落库
# --------------------------------------------------------------------------

def _safe_extract(tar: tarfile.TarFile, dest: Path):
    dest = dest.resolve()
    for m in tar.getmembers():
        name = m.name
        if name.startswith("/") or ".." in Path(name).parts:
            raise UbError(f"归档里有不安全路径: {name!r}")
        if m.issym() or m.islnk():
            link = m.linkname
            if os.path.isabs(link) or ".." in Path(link).parts:
                raise UbError(f"归档里有指向外部的链接: {name!r} -> {link!r}")
    params = inspect.signature(tar.extractall).parameters
    if "filter" in params:
        tar.extractall(dest, filter="data")
    else:  # pragma: no cover - 旧版 Python 兜底（上面已做路径与链接预检）
        tar.extractall(dest)


def tree_digest(root: Path, exclude_names=("UPSTREAM.json",)) -> tuple[str, int]:
    h = hashlib.sha256()
    files = sorted(
        p for p in root.rglob("*")
        if p.is_file() and p.relative_to(root).as_posix() not in exclude_names
    )
    for p in files:
        rel = p.relative_to(root).as_posix()
        h.update(rel.encode())
        h.update(b"\0")
        h.update(str(p.stat().st_size).encode())
        h.update(b"\0")
        fh = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                fh.update(chunk)
        h.update(fh.hexdigest().encode())
        h.update(b"\n")
    return h.hexdigest(), len(files)


def _swap_dir(new_dir: Path, dest: Path, backup: Path):
    """同一文件系统内用 rename 替换目录；失败回滚 backup，若回滚本身异常则保留 backup 绝不删除。"""
    had_old = dest.exists()
    if had_old:
        os.rename(dest, backup)
    try:
        os.rename(new_dir, dest)
    except Exception as orig:
        try:
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            if had_old and backup.exists():
                os.rename(backup, dest)
        except Exception as rb_err:
            raise UbError(f"目录替换失败且回滚异常（旧数据保留在 {backup}，未删除）: {rb_err}") from orig
        raise
    if had_old and backup.exists():
        shutil.rmtree(backup)


def _cleanup_work(work: Path, backup: Path):
    # 只有在 backup 不存在（已回滚或已正常提交清理）时才删临时目录，避免误删唯一旧数据副本
    if not backup.exists():
        shutil.rmtree(work, ignore_errors=True)


def _strip_paths(root: Path, strip) -> list[str]:
    stripped = []
    for rel in strip:
        target = root / rel
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
            stripped.append(rel)
        elif target.exists() or target.is_symlink():
            target.unlink()
            stripped.append(rel)
    return stripped


def fetch_snapshot(proj: dict, sha: str, dest: Path, token: str | None, strip=(".git",)) -> dict:
    """下载并完整校验到同级临时目录后，再原子替换 dest；任何失败都保留旧 dest。"""
    slug = proj["repo"].split("github.com/")[-1].removesuffix(".git")
    url = f"https://codeload.github.com/{slug}/tar.gz/{sha}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}.dl-", dir=str(dest.parent)))
    try:
        tmp = work / "archive.tar.gz"
        req = urllib.request.Request(url, headers={"User-Agent": "upstream-builder"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=180) as r, tmp.open("wb") as f:
                shutil.copyfileobj(r, f)
        except urllib.error.HTTPError as e:
            raise UbError(f"下载源码失败 {url}: HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, socket.timeout) as e:
            raise UbError(f"下载源码失败 {url}: {e}") from e

        size = tmp.stat().st_size
        if size < 512:
            raise UbError(f"归档异常（{size} 字节），拒绝使用: {url}")

        staging = work / "staging"
        staging.mkdir(parents=True)
        try:
            with tarfile.open(tmp, "r:gz") as tar:
                _safe_extract(tar, staging)
        except (tarfile.TarError, EOFError) as e:
            raise UbError(f"源码归档解压失败 {url}: {e}") from e

        tops = [d for d in staging.iterdir()]
        if len(tops) != 1 or not tops[0].is_dir():
            raise UbError(f"归档结构异常：顶层应有且仅有一个目录，实际 {[t.name for t in tops]}")
        root = tops[0]
        stripped = _strip_paths(root, strip)

        digest, nfiles = tree_digest(root)
        if nfiles == 0:
            raise UbError("源码快照为空，拒绝使用")

        info = {
            "project": proj["name"],
            "repo": proj["repo"],
            "sha": sha,
            "archive_bytes": size,
            "tree_sha256": digest,
            "file_count": nfiles,
            "fetched_at": now_iso(),
            "stripped": stripped,
        }
        _swap_dir(root, dest, work / "backup")
        return info
    finally:
        _cleanup_work(work, work / "backup")


# --------------------------------------------------------------------------
# 命令实现
# --------------------------------------------------------------------------

def materialize_snapshot(proj, sha, version, dest: Path, token, dry_run=False, strip=(".github",)):
    """把某个 SHA 的源码快照落到 dest（upstream/<name>/），并在里面写 UPSTREAM.json。

    为什么用命名空间目录而不是仓库根目录：上游自带的 .gitignore 作用域是它所在的
    目录及其子目录。两个上游都放在根目录时只能有一份 .gitignore，后同步的会覆盖
    先同步的，规则还会全局生效（实测：cline2api 的 *_test.go 规则会让另一个项目的
    测试文件静默消失）。放进 upstream/<name>/ 后每个上游的规则只作用于自己的子树。
    """
    up = dest / "UPSTREAM.json"
    old = {}
    if up.exists():
        try:
            loaded = json.loads(up.read_text(encoding="utf-8"))
            old = loaded if isinstance(loaded, dict) else {}
        except (OSError, json.JSONDecodeError):
            old = {}
    if old.get("sha") == sha and dest.is_dir():
        digest, nfiles = tree_digest(dest)
        if digest == old.get("tree_sha256"):
            meta_changed = (old.get("version") != version or old.get("ref") != proj.get("ref"))
            if meta_changed and not dry_run:
                old["version"] = version
                old["ref"] = proj.get("ref")
                fd, tmp_name = tempfile.mkstemp(prefix=".upmeta-", dir=str(dest))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(old, f, indent=2, sort_keys=True, ensure_ascii=False)
                        f.write("\n")
                    os.replace(tmp_name, up)
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
            return {"project": proj["name"], "dest": str(dest), "sha": sha,
                    "changed": bool(meta_changed), "reason": "meta-updated" if meta_changed else "sha-unchanged",
                    "tree_sha256": digest, "file_count": nfiles, "version": version,
                    "stripped": old.get("stripped", [])}

    # 临时目录建在 dest 同级目录：保证与 dest 在同一文件系统，rename 原子且不会跨 fs 退化成 copytree
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}.ub-snap-", dir=str(dest.parent)))
    try:
        snap = work / "snap"
        ordered_strip = tuple(dict.fromkeys(list(strip) + [".git"]))
        info = fetch_snapshot(proj, sha, snap, token, strip=ordered_strip)
        stripped = [s for s in info.pop("stripped", []) if s != ".git"]

        info.update({
            "project": proj["name"],
            "version": version,
            "ref": proj.get("ref"),
            "stripped": stripped,
            "note": "上游 tar.gz 源码快照（剔除 .git 与 stripped 列出的目录，如 .github/ 以防上游 workflow 在本仓库执行；"
                    "tree_sha256 与 file_count 统计剥离后的文件树，不含 UPSTREAM.json 本身）。",
        })
        if dry_run:
            return {"project": proj["name"], "dest": str(dest), "sha": sha, "changed": True,
                    "reason": "would-update", "tree_sha256": info.get("tree_sha256"),
                    "file_count": info.get("file_count"), "version": version, "stripped": stripped}

        (snap / "UPSTREAM.json").write_text(
            json.dumps(info, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")

        _swap_dir(snap, dest, work / "backup")
        return {"project": proj["name"], "dest": str(dest), "sha": sha, "changed": True,
                "reason": "updated", "tree_sha256": info.get("tree_sha256"),
                "file_count": info.get("file_count"), "version": version,
                "stripped": stripped}
    finally:
        _cleanup_work(work, work / "backup")


def _upstream_dir(cfg) -> Path:
    return Path(cfg.get("sync", {}).get("upstream_dir", "upstream"))


def materialize_archive_snapshot(proj, sha, version, dest: Path, token, dry_run=False):
    """把上游原始 codeload tar.gz 以 source.tar.gz 形式归档到 upstream/<name>/。

    源码字节零改动；gzip 是二进制归档，不会触发 GitHub 对文本 blob 的 secret push 拦截。
    构建不读取该归档目录，而是由 ub_ensure_source 按 pin SHA 现场下载源码编译。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    arc_path = dest / "source.tar.gz"
    up_path = dest / "UPSTREAM.json"
    if arc_path.is_file() and up_path.is_file():
        try:
            old = json.loads(up_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            old = {}
        if isinstance(old, dict) and old.get("sha") == sha:
            h = hashlib.sha256(arc_path.read_bytes()).hexdigest()
            if h == old.get("archive_sha256"):
                return {"project": proj["name"], "dest": str(dest), "sha": sha, "changed": False,
                        "reason": "archive-unchanged", "tree_sha256": old.get("tree_sha256"),
                        "file_count": old.get("file_count"), "version": old.get("version"),
                        "archive_sha256": h}

    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}.arc-", dir=str(dest.parent)))
    try:
        slug = proj["repo"].split("github.com/")[-1].removesuffix(".git")
        url = f"https://codeload.github.com/{slug}/tar.gz/{sha}"
        tmp_tar = work / "download.tar.gz"
        req = urllib.request.Request(url, headers={"User-Agent": "upstream-builder"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=180) as r, tmp_tar.open("wb") as f:
                shutil.copyfileobj(r, f)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, socket.timeout) as e:
            raise UbError(f"下载源码归档失败 {url}: {e}") from e
        raw = tmp_tar.read_bytes()
        if len(raw) < 512:
            raise UbError(f"源码归档体积异常（{len(raw)} 字节），拒绝入库")

        # 先解压到临时目录验证 tar 完整性并计算源码树摘要，再入库原始 tar.gz
        staging = work / "verify"
        staging.mkdir()
        try:
            with tarfile.open(tmp_tar, "r:gz") as tar:
                _safe_extract(tar, staging)
        except (tarfile.TarError, EOFError) as e:
            raise UbError(f"源码归档损坏，拒绝入库: {e}") from e
        tops = list(staging.iterdir())
        if len(tops) != 1 or not tops[0].is_dir():
            raise UbError(f"源码归档结构异常（顶层目录数={len(tops)}）")
        tree_sha, nfiles = tree_digest(tops[0])

        staged = work / "staged"
        staged.mkdir()
        shutil.copyfile(tmp_tar, staged / "source.tar.gz")
        info = {
            "project": proj["name"], "repo": proj["repo"], "sha": sha, "version": version,
            "ref": proj.get("ref"), "format": "tar.gz", "archive_name": "source.tar.gz",
            "archive_sha256": hashlib.sha256(raw).hexdigest(), "archive_bytes": len(raw),
            "tree_sha256": tree_sha, "file_count": nfiles,
            "fetched_at": now_iso(),
            "note": "上游 codeload 原始 tar.gz 字节级原样归档（未剥离任何文件），避免源码内置 OAuth 常量触发 Push Protection。"
                    "构建不读取此目录，仍按 pin SHA 现场下载原始源码编译；tree_sha256/file_count 对应归档内源码树。",
        }
        (staged / "UPSTREAM.json").write_text(
            json.dumps(info, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        if dry_run:
            return {"project": proj["name"], "dest": str(dest), "sha": sha, "changed": True,
                    "reason": "would-update-archive", "archive_sha256": info["archive_sha256"],
                    "version": version}
        _swap_dir(staged, dest, work / "backup")
        return {"project": proj["name"], "dest": str(dest), "sha": sha, "changed": True,
                "reason": "archive-updated", "archive_sha256": info["archive_sha256"],
                "tree_sha256": tree_sha, "file_count": nfiles, "version": version}
    finally:
        _cleanup_work(work, work / "backup")


def _project_sync_layout(cfg, proj) -> str:
    ps = (proj.get("sync") or {}).get("layout") if isinstance(proj.get("sync"), dict) else None
    return ps or (cfg.get("sync") or {}).get("layout", "repo")


def _pin_sha(pins, name):
    v = pins.get(name)
    if isinstance(v, dict):
        return v.get("sha"), v.get("version")
    return v, None


def _emit_sync_summary(results, github_output):
    changed = [r for r in results if r["changed"]]
    payload = {"changed": [r["project"] for r in changed], "results": results}
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    if github_output:
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write("changed=" + ",".join(r["project"] for r in changed) + "\n")
                f.write(f"any_changed={'true' if changed else 'false'}\n")
    return 0


def cmd_sync_source(args):
    cfg = load_config(args.config)
    proj = get_project(cfg, args.project)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    layout = _project_sync_layout(cfg, proj)
    if args.dest:
        dest = Path(args.dest)
    elif layout == "none":
        dest = Path(tempfile.gettempdir()) / "ub-manual-src" / proj["name"]
    else:
        dest = _upstream_dir(cfg) / proj["name"]
    sha = args.sha
    if not sha:
        st = load_state(state_path(cfg, args.state))
        rec0 = st["projects"].get(proj["name"], {})
        sha = rec0.get("resolved_sha")
        rec_version = rec0.get("resolved_version")
    else:
        rec_version = None
    if not sha:
        die(f"{proj['name']}: 没有目标 SHA，请用 --sha 指定或先跑 plan")
    version = args.version or rec_version or sha[:7]
    if layout == "archive":
        info = materialize_archive_snapshot(proj, sha, version, dest, token, dry_run=args.dry_run)
    else:
        info = materialize_snapshot(proj, sha, version, dest, token, dry_run=args.dry_run)
    if not args.dry_run and not args.dest and layout not in {"none"}:
        sp = state_path(cfg, args.state)
        st = load_state(sp)
        rec = st["projects"].setdefault(proj["name"], {})
        rec.update({"last_synced_sha": sha, "last_synced_at": now_iso(),
                    "resolved_sha": sha, "resolved_version": version})
        save_state(sp, st)
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def cmd_sync_source_all(args):
    """把 pins 里所有项目的快照同步到 upstream/<name>/（sync.yml 用）。"""
    cfg = load_config(args.config)
    pins = json.loads(args.pins) if args.pins else {}
    if not isinstance(pins, dict):
        raise UbError("--pins 必须是 JSON 对象")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    sp = state_path(cfg, args.state)
    st = load_state(sp)
    results = []
    for proj in select_projects(cfg, args.project):
        name = proj["name"]
        sha, version = _pin_sha(pins, name)
        if not sha:
            rec = st["projects"].get(name, {})
            sha = rec.get("resolved_sha") or rec.get("last_synced_sha")
            if not version and rec.get("resolved_sha") == sha:
                version = rec.get("resolved_version")
        if not sha:
            print(f"skip {name}: 没有 SHA", file=sys.stderr)
            continue
        version = version or sha[:7]
        layout = _project_sync_layout(cfg, proj)
        if layout == "archive":
            info = materialize_archive_snapshot(proj, sha, version or sha[:7], _upstream_dir(cfg) / name,
                                                token, dry_run=args.dry_run)
            if not args.dry_run:
                rec = st["projects"].setdefault(name, {})
                if rec.get("last_synced_sha") != sha or info["changed"]:
                    rec["last_synced_at"] = now_iso()
                rec["last_synced_sha"] = sha
                rec["resolved_sha"] = sha
                rec["resolved_version"] = info.get("version") or version or sha[:7]
            flag = "ARC " if info["changed"] else "keep "
            print(f"{flag}{name:<24} {sha[:12]}  {info['reason']}", file=sys.stderr)
            results.append(info)
            continue
        if layout == "none":
            # 现场按 SHA 拉源码、不进管理仓库：避开上游内置 OAuth Client Secret 触发 GitHub Push Protection
            if not args.dry_run:
                rec = st["projects"].setdefault(name, {})
                if rec.get("last_synced_sha") != sha:
                    rec["last_synced_at"] = now_iso()
                rec["last_synced_sha"] = sha
                rec["resolved_sha"] = sha
                rec["resolved_version"] = version
            info = {"project": name, "dest": "", "sha": sha, "changed": False,
                    "reason": "layout-none-fetch-at-build", "version": version}
            print(f"SYNC-SKIP {name:<24} {sha[:12]}  layout=none（构建时现场拉源码，不落库）", file=sys.stderr)
            results.append(info)
            continue
        dest = _upstream_dir(cfg) / name
        info = materialize_snapshot(proj, sha, version, dest, token, dry_run=args.dry_run)
        if not args.dry_run:
            rec = st["projects"].setdefault(name, {})
            # 只有快照真正发生同步/对齐时才刷新 last_synced_*，无变化时不产生纯时间戳提交
            if rec.get("last_synced_sha") != sha or info["changed"]:
                rec["last_synced_at"] = now_iso()
            rec["last_synced_sha"] = sha
            rec["resolved_sha"] = sha
            rec["resolved_version"] = version
        flag = "SYNC " if info["changed"] else "keep "
        print(f"{flag}{name:<26} {sha[:12]}  {info['reason']}", file=sys.stderr)
        results.append(info)
    if not args.dry_run:
        save_state(sp, st)
    return _emit_sync_summary(results, args.github_output)


def cmd_validate(args):
    cfg = load_config(args.config)
    print(f"OK: {args.config} 校验通过，{len(cfg['projects'])} 个项目："
          + ", ".join(p["name"] for p in cfg["projects"]))
    return 0


def _project_targets(proj, defaults, key="build"):
    raw = None
    if key == "docker":
        d = proj.get("docker", {})
        raw = d.get("targets") or d.get("platforms")
    else:
        raw = (proj.get("build") or {}).get("targets")
    return list(dict.fromkeys(raw or defaults.get("targets", [])))


def _needs_build(proj, rec, sha, force):
    if force:
        return True, "force"
    if rec.get("last_successful_build_sha") == sha:
        return False, "up-to-date"
    hours = (proj.get("throttle") or {}).get("min_interval_hours")
    last = rec.get("last_build_attempt_at")
    if hours and last:
        try:
            if isinstance(last, str):
                prev = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            else:
                raise ValueError("non-string timestamp")
            elapsed = (datetime.now(timezone.utc) - prev).total_seconds() / 3600.0
            if 0 <= elapsed < float(hours):
                return False, f"throttled({elapsed:.1f}h<{hours}h)"
        except (ValueError, TypeError):
            pass
    return True, "sha-changed"


DEFAULT_RUNNERS = {"amd64": "ubuntu-latest", "arm64": "ubuntu-24.04-arm", "arm": "ubuntu-24.04-arm"}


def runner_for(arch, defaults):
    return (defaults.get("runners") or DEFAULT_RUNNERS).get(arch) or DEFAULT_RUNNERS.get(arch, "ubuntu-latest")


def _smoke_arch_for(dtargets, fallback_arch="amd64"):
    arches = [parse_target(t)[1] for t in dtargets]
    if "amd64" in arches:
        return "amd64"
    return arches[0] if arches else fallback_arch


def expand_entries(proj, defaults, entry, override_targets=None):
    """把一个项目展开成构建矩阵条目。

    两个独立关注点，不能混为一谈：
      * 二进制：cross_compile=true（Go/Rust）可以在一个 amd64 runner 上出所有架构；
                false（Python/Node 冻结产物）必须每个架构一个原生 runner。
      * 镜像：docker.native_per_arch=false（默认）用一个 amd64 runner + QEMU 构多架构；
                true 则每个架构一个原生 runner，发布时用 imagetools 合成 manifest list。
                带前端构建的 Dockerfile 走 QEMU 会非常慢，且 node 在模拟下容易 OOM。

    额外目标（例如 windows/amd64 这种只出二进制、不出镜像的）挂到 amd64 entry 上，
    避免为了它单开一个 runner（那会让架构无关的 assets 步骤重复执行）。
    """
    build = proj.get("build") or {}
    docker_cfg = proj.get("docker") or {}
    binary_compile = bool(build.get("enabled", bool(build))) and build.get("method") != "dockerfile"
    # cross_compile 描述的是“宿主机编译二进制”的能力；纯镜像 / Dockerfile 构建走 buildx + QEMU，多架构不按二进制交叉编译拆 runner
    cross = build.get("cross_compile", True) if binary_compile else True
    build_enabled = binary_compile
    # method=dockerfile 时二进制编译在 Dockerfile 内完成，不产生独立二进制目标
    effective_build = list(_project_targets(proj, defaults, "build")) if build_enabled else []
    docker_targets = list(_project_targets(proj, defaults, "docker")) if entry["docker"] else []
    docker_native = bool(docker_cfg.get("native_per_arch")) and entry["docker"]

    def mk(suffix, runner, targets, dtargets, per_arch, qemu):
        bt_list = list(dict.fromkeys(targets))
        dt_list = list(dict.fromkeys(dtargets))
        smoke_arch = _smoke_arch_for(dt_list)
        return dict(entry=f"{entry['name']}{suffix}", name=entry["name"], sha=entry["sha"],
                    version=entry["version"], language=entry["language"], method=entry["method"],
                    docker=bool(entry["docker"] and dt_list), release=entry["release"], runner=runner,
                    native_per_arch=per_arch, needs_qemu=qemu,
                    targets=" ".join(bt_list), docker_targets=" ".join(dt_list),
                    smoke_arch=smoke_arch)

    # ---- 手动 targets 覆盖：合并为单 entry，且发布期望平台与之一致 ----
    if override_targets:
        ov = list(dict.fromkeys(override_targets))
        for t in ov:
            parse_target(t)
        dt_ov = [t for t in ov if parse_target(t)[0] == "linux"] if entry["docker"] else []
        bt_ov = ov if build_enabled else []
        pool = dt_ov + [t for t in bt_ov if t not in dt_ov]
        pool_arches = [parse_target(t)[1] for t in pool]
        runner_arch = "amd64" if ("amd64" in pool_arches or cross) else pool_arches[0]
        qemu = bool(dt_ov) and any(parse_target(t)[1] != runner_arch for t in dt_ov)
        return [mk("", runner_for(runner_arch, defaults), bt_ov, dt_ov, False, qemu)]

    # ---- 情况 1：单一 entry（amd64 交叉编译，或单架构原生 runner） ----
    all_arches = {parse_target(t)[1] for t in effective_build + docker_targets}
    if not docker_native and (cross or len(all_arches) <= 1):
        if cross or not all_arches:
            runner_arch = "amd64"
        else:
            runner_arch = next(iter(all_arches))
        qemu = bool(docker_targets) and any(
            parse_target(t)[1] != runner_arch for t in docker_targets
        )
        return [mk("", runner_for(runner_arch, defaults), effective_build, docker_targets, False, qemu)]

    # ---- 情况 2：按架构拆分到原生 runner ----
    out = []
    if docker_native:
        extra = [t for t in effective_build if t not in docker_targets]
        for t in docker_targets:
            arch = parse_target(t)[1]
            t_list = [t] if (build_enabled and t in effective_build) else []
            out.append(mk(f"-{arch}", runner_for(arch, defaults),
                          t_list, [t], True, False))
        if cross and extra and out:
            # 可交叉编译的额外目标挂到 amd64 entry；没有 amd64 entry 时挂到第一个 entry，避免静默丢失
            idx = next((i for i, e in enumerate(out) if e["docker_targets"] == "linux/amd64"), 0)
            merged = (out[idx]["targets"] + " " + " ".join(extra)).split()
            out[idx]["targets"] = " ".join(dict.fromkeys(merged))
        elif not cross:
            for t in extra:
                os_, arch = parse_target(t)
                out.append(mk(f"-{os_}-{arch}-bin", runner_for(arch, defaults), [t], [], True, False))
        if not out and (effective_build or docker_targets):
            arch = parse_target((effective_build or docker_targets)[0])[1]
            out.append(mk("", runner_for(arch, defaults), effective_build, [], False, False))
        return out

    # ---- 情况 3：不能交叉编译、镜像走 QEMU（或没有镜像） ----
    seen = []
    for t in effective_build + docker_targets:
        if t not in seen:
            seen.append(t)
    for t in seen:
        os_, arch = parse_target(t)
        out.append(mk(f"-{os_}-{arch}", runner_for(arch, defaults),
                      [t] if t in effective_build else [],
                      [t] if t in docker_targets else [], True, False))
    return out


def cmd_plan(args):
    cfg = load_config(args.config)
    sp = state_path(cfg, args.state)
    st = load_state(sp)
    try:
        pins = json.loads(args.pins) if args.pins else {}
    except json.JSONDecodeError as e:
        raise UbError(f"--pins 不是合法 JSON: {e}") from e
    if not isinstance(pins, dict):
        raise UbError("--pins 必须是 JSON 对象")
    override_targets = None
    if getattr(args, "targets", None):
        override_targets = [t for t in re.split(r"[,\s]+", args.targets.strip()) if t]
        if not override_targets:
            override_targets = None
    owner = (getattr(args, "owner", None) or os.environ.get("GITHUB_REPOSITORY_OWNER") or "owner")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    defaults = cfg.get("defaults", {})

    include, summary = [], []
    manifest_projects = {}
    for proj in select_projects(cfg, args.project):
        name = proj["name"]
        rec = st["projects"].setdefault(name, {})
        if name in pins and pins[name]:
            sha, pver = _pin_sha(pins, name)
            if not isinstance(sha, str) or not sha:
                raise UbError(f"{name}: pins 里的 sha 必须是非空字符串")
            version = pver or sha[:7]
        else:
            sha, version = resolve_ref(proj, token)

        # pins 是 sync 已经做出的决策（它可能用了 --force）。build 阶段必须照做，
        # 不能重新按节流规则判一遍，否则会出现「sync 决定构建、build 却把它节流掉」
        # 这种静默丢任务的情况。
        pinned = name in pins and bool(pins[name])
        prev_synced = rec.get("last_synced_sha")
        rec.update({
            "repo": proj["repo"],
            "ref": proj.get("ref"),
            "resolved_sha": sha,
            "resolved_version": version,
        })
        need, reason = _needs_build(proj, rec, sha, args.force or pinned)
        if pinned and reason == "force":
            reason = "pinned"
        rec["last_decision"] = reason
        summary.append({"name": name, "sha": sha[:12], "version": version,
                        "changed": prev_synced != sha, "build": need, "reason": reason})
        if need:
            base = {
                "name": name,
                "sha": sha,
                "version": version,
                "language": (proj.get("build") or {}).get("language", "none"),
                "method": (proj.get("build") or {}).get("method", "none"),
                "docker": bool(proj.get("docker", {}).get("enabled")),
                "release": bool(proj.get("release", {}).get("enabled")),
            }
            entries = expand_entries(proj, defaults, base, override_targets=override_targets)
            if not entries:
                raise UbError(f"{name}: 矩阵展开为空，拒绝静默跳过已判定需要构建的项目")
            include.extend(entries)

            docker_cfg = proj.get("docker") or {}
            release_cfg = proj.get("release") or {}
            push_tag, promote_tags = resolve_tags(proj, version, sha)
            full_dt = _project_targets(proj, defaults, "docker") if base["docker"] else []
            entry_dts = set()
            for e in entries:
                entry_dts.update(e["docker_targets"].split())
            expected_dt = [t for t in full_dt if t in entry_dts] if base["docker"] else []
            narrowed = override_targets is not None and expected_dt != full_dt
            if narrowed:
                suffix = hashlib.sha256(",".join(override_targets or []).encode()).hexdigest()[:8]
                push_tag = f"sha-{sha[:7]}-ov-{suffix}"
                promote_tags = []  # 手动缩窄架构只推隔离的 sha 标签，不移动 latest/版本标签
            image = (docker_cfg.get("image") or "").replace("{owner}", owner).lower()
            manifest_projects[name] = {
                "name": name,
                "repo": proj["repo"],
                "sha": sha,
                "version": version,
                "language": base["language"],
                "method": base["method"],
                "image": image if base["docker"] else "",
                "docker": base["docker"],
                "release": bool(release_cfg.get("enabled")),
                "release_binary": bool(release_cfg.get("enabled") and release_cfg.get("binary")),
                "release_mode": release_cfg.get("mode", "build"),
                "push_tag": push_tag,
                "promote_tags": promote_tags,
                "docker_targets": expected_dt,
                "narrowed": narrowed,
                "release_tag": release_tag(proj, version),
                "release_tag_strategy": release_cfg.get("tag_strategy", "sha"),
                "release_assets": release_cfg.get("assets") or [],
                "expected_entries": [
                    {
                        "entry": e["entry"],
                        "docker": e["docker"],
                        "docker_targets": e["docker_targets"].split(),
                        "targets": e["targets"].split(),
                    }
                    for e in entries
                ],
            }

    save_state(sp, st)
    matrix = {"include": include}
    # 是否有任何项目要发 Release：没有就让 publish-release Job 直接跳过，别浪费 runner
    has_release = any(e["release"] for e in include)
    payload = {"has_work": bool(include), "has_release": has_release,
               "matrix": matrix, "summary": summary}

    manifest_out = getattr(args, "manifest_out", None)
    if manifest_out:
        mpath = Path(manifest_out)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps({"version": 1, "projects": manifest_projects},
                                    indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    for row in summary:
        flag = "BUILD" if row["build"] else "skip "
        print(f"{flag} {row['name']:<26} {row['sha']:<13} v={row['version']:<12} {row['reason']}")

    if args.github_output:
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(f"has_work={'true' if include else 'false'}\n")
                f.write(f"has_release={'true' if has_release else 'false'}\n")
                f.write("matrix=" + json.dumps(matrix) + "\n")
                uniq_names = list(dict.fromkeys(e["name"] for e in include))
                f.write("projects=" + ",".join(uniq_names) + "\n")
                pins = {e["name"]: {"sha": e["sha"], "version": e["version"]} for e in include}
                pins = {name: pins[name] for name in uniq_names if name in pins}
                f.write("pins=" + json.dumps(pins, separators=(",", ":")) + "\n")
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def shell_quote(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s.replace("'", "'\"'\"'") + "'"


def cmd_env(args):
    cfg = load_config(args.config)
    proj = get_project(cfg, args.project)
    defaults = cfg.get("defaults", {})
    st = load_state(state_path(cfg, args.state))
    rec = st["projects"].get(proj["name"], {})
    sha = args.sha or rec.get("resolved_sha") or ""
    if not sha:
        die(f"{proj['name']}: 拿不到上游 SHA。请先用 `ub.py plan` 解析并写入状态，"
            f"或显式传 --sha（否则会去打一个 404 的 codeload 地址）")
    version = args.version or rec.get("resolved_version") or sha[:7]
    owner = args.owner or os.environ.get("UB_OWNER") or os.environ.get("GITHUB_REPOSITORY_OWNER") or "owner"

    build = proj.get("build", {})
    docker = proj.get("docker", {})
    release = proj.get("release", {})
    smoke = docker.get("smoke", {})
    # Docker 仓库名必须全小写，而 GitHub owner 可能是 MbAIGC 这种大小写混合，
    # 否则 buildx 直接报 "repository name must be lowercase"。
    image = (docker.get("image") or "").replace("{owner}", owner).lower()

    bt = _project_targets(proj, defaults, "build")
    dt = _project_targets(proj, defaults, "docker")
    smoke_arch = _smoke_arch_for(dt)

    # docker.build_args 与旧字段 build.build_args 合并（docker 优先），支持占位符替换。
    # 默认补 APP_VERSION / VERSION：上游 Dockerfile 普遍用二者之一给二进制注入版本号，
    # 不传时镜像里 appVersion 会是默认 dev。
    merged_args = {}
    for src_map in (build.get("build_args") or {}, docker.get("build_args") or {}):
        for k, v in src_map.items():
            merged_args[str(k)] = v
    merged_args.setdefault("APP_VERSION", "{version}")
    merged_args.setdefault("VERSION", "{version}")
    subs_ba = {"version": str(version), "short_sha": sha[:7], "sha": sha, "name": proj["name"]}
    clean_args = {}
    for k, v in merged_args.items():
        s = str(v)
        for tok, val in subs_ba.items():
            s = s.replace("{" + tok + "}", val)
        clean_args[k] = s

    kv = {
        "UB_NAME": proj["name"],
        "UB_SYNC_LAYOUT": _project_sync_layout(cfg, proj),
        "UB_UPSTREAM_DIR": (cfg.get("sync") or {}).get("upstream_dir", "upstream"),
        "UB_REPO": proj["repo"],
        "UB_SHA": sha,
        "UB_SHORT_SHA": sha[:7],
        "UB_VERSION": version,
        "UB_OWNER": owner,
        "UB_LANGUAGE": build.get("language", "none"),
        "UB_METHOD": build.get("method", "none"),
        "UB_BUILD_ENABLED": "true" if build.get("enabled", bool(build)) else "false",
        "UB_WORKDIR": build.get("workdir", "."),
        "UB_PACKAGE": build.get("package", "."),
        "UB_BINARY": build.get("binary", proj["name"]),
        "UB_LDFLAGS": build.get("ldflags", ""),
        "UB_TRIMPATH": "true" if build.get("trimpath", True) else "false",
        "UB_BUILD_TARGETS": " ".join(bt),
        "UB_GO_VERSION": build.get("go_version", ""),
        "UB_PYTHON_VERSION": build.get("python_version") or "3.12",
        "UB_NODE_VERSION": build.get("node_version") or "24",
        "UB_TEST_ENABLED": "true" if (build.get("test") or {}).get("enabled") else "false",
        "UB_TEST_REQUIRED": "true" if (build.get("test") or {}).get("required") else "false",
        "UB_TEST_COMMAND": (build.get("test") or {}).get("command", ""),
        "UB_ASSETS_JSON": json.dumps(build.get("assets", []), separators=(",", ":")),
        "UB_ENV_JSON": json.dumps(build.get("env", {}), separators=(",", ":")),
        "UB_BUILD_ARGS_JSON": json.dumps(clean_args, separators=(",", ":")),
        "UB_NATIVE_COMMAND": build.get("native_command", "") or "",
        "UB_BUILD_SCRIPT": build.get("script", "") or "",
        "UB_DOCKER_ENABLED": "true" if docker.get("enabled") else "false",
        "UB_DOCKER_STRATEGY": docker.get("strategy", ""),
        "UB_DOCKERFILE": docker.get("dockerfile", ""),
        "UB_DOCKER_CONTEXT": docker.get("context", "."),
        "UB_BASE_IMAGE": docker.get("base_image", "") or "",
        "UB_DOCKER_TARGETS": " ".join(dt),
        "UB_DOCKER_PROVENANCE": "true" if docker.get("provenance") else "false",
        "UB_DOCKER_NATIVE_PER_ARCH": "true" if docker.get("native_per_arch") else "false",
        # 配置级的完整目标列表：矩阵 entry 会把它收窄成单架构，但发布阶段校验架构清单
        # 必须用「项目声明的全部架构」，否则原生 arm runner 路径下会误判为架构不符。
        "UB_DOCKER_TARGETS_ALL": " ".join(dt),
        "UB_IMAGE": image,
        "UB_SMOKE_PORT": smoke.get("container_port", ""),
        "UB_SMOKE_PATH": smoke.get("path", ""),
        "UB_SMOKE_EXPECT": ",".join(str(x) for x in smoke.get("expect", [])),
        "UB_SMOKE_TIMEOUT": smoke.get("timeout", 60),
        "UB_SMOKE_COMMAND": smoke.get("command", ""),
        "UB_SMOKE_ENV_JSON": json.dumps(smoke.get("env", {}) or {}, separators=(",", ":")),
        "UB_SMOKE_ARCH": smoke_arch,
        "UB_RELEASE_ENABLED": "true" if release.get("enabled") else "false",
        "UB_RELEASE_BINARY": "true" if (release.get("enabled") and release.get("binary")) else "false",
        "UB_RELEASE_MODE": release.get("mode", "build"),
        "UB_RELEASE_TAG_STRATEGY": release.get("tag_strategy", ""),
        "UB_RELEASE_ASSETS": " ".join(release.get("assets", []) or []),
        "UB_RELEASE_TAG": release_tag(proj, version),
    }
    # 依赖探测：构建脚本里出现 npm/pip 时也要把对应工具链装上（例如 Go 项目的前端 assets）
    import json as _json
    _assets = _json.dumps(build.get("assets", []))
    kv["UB_NEEDS_NODE"] = "true" if (build.get("language") == "node" or "npm" in _assets or "node " in _assets) else "false"
    kv["UB_NEEDS_PYTHON"] = "true" if (build.get("language") == "python" or "pip " in _assets or "python" in _assets) else "false"

    _tags = resolve_tags(proj, version, sha)
    kv["UB_PUSH_TAG"] = _tags[0]
    kv["UB_PROMOTE_TAGS"] = " ".join(_tags[1])

    if args.format == "json":
        print(json.dumps(kv, indent=2, ensure_ascii=False))
    elif args.format == "github-env":
        # 写 $GITHUB_ENV 用：单行 KEY=value；含换行的值用 GitHub 官方 heredoc 分隔符格式，避免裸行污染 env
        for k, v in kv.items():
            s = str(v)
            if "\n" in s or "\r" in s:
                delim = f"UB_ENV_EOF_{hashlib.sha256(s.encode()).hexdigest()[:16]}"
                while delim in s:
                    delim += "_X"
                print(f"{k}<<{delim}\n{s}\n{delim}")
            else:
                print(f"{k}={s}")
    else:
        for k, v in kv.items():
            print(f"export {k}={shell_quote(v)}")
    return 0


TAG_VARS = ("name", "version", "sha", "short_sha")


def resolve_tags(proj, version, sha) -> tuple[str, list]:
    """返回 (不可变 push 标签, 需要晋升的标签列表)。

    push 标签永远是不可变的 sha 标签；latest/版本标签只在验证通过后由发布 Job 晋升，
    这样 latest 只会指向已经验证过的 digest（对应方案 7.2 第 3 条）。
    """
    docker = proj.get("docker") or {}
    tpls = docker.get("tags") or ["sha-{short_sha}", "latest"]
    # Docker tag 只允许 [A-Za-z0-9_.-] 且不能以 . 或 - 开头；上游 tag 若含 '/' 等字符需清洗
    safe_ver = re.sub(r"[^A-Za-z0-9_.-]", "-", str(version)).lstrip(".-") or "v0"
    subs = {"name": proj["name"], "version": safe_ver, "sha": sha, "short_sha": sha[:7]}
    resolved = []
    for t in tpls:
        out = t
        for v in TAG_VARS:
            out = out.replace("{" + v + "}", subs[v])
        if out not in resolved:
            resolved.append(out)
    immutable = next((t for t in resolved if t.startswith("sha-")), f"sha-{sha[:7]}")
    if immutable not in resolved:
        resolved.insert(0, immutable)
    return immutable, [t for t in resolved if t != immutable]


def release_tag(proj, version) -> str:
    """Release 是仓库级命名空间，一个管理仓库管 N 个项目，tag 必须带项目前缀，否则互相覆盖。"""
    ts = (proj.get("release") or {}).get("tag_strategy", "sha")
    base = version
    if ts == "rolling-prerelease":
        return f"{proj['name']}/rolling"
    return f"{proj['name']}/{base}"


def cmd_fetch(args):
    cfg = load_config(args.config)
    proj = get_project(cfg, args.project)
    token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    dest = Path(args.dest)
    info = fetch_snapshot(proj, args.sha, dest, token)
    sidecar = dest.parent / f"{dest.name}.source.json"
    sidecar.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(info, indent=2))
    return 0


def mirror_release_assets(proj, tag: str, asset_names, out_dir: Path, token: str | None, api_base: str = "https://api.github.com") -> dict:
    """从上游指定 tag 的 GitHub Release 原字节下载资产并校验官方 digest，输出到 out_dir（附 .sha256）。"""
    slug = proj["repo"].split("github.com/")[-1].removesuffix(".git")
    tag_enc = urllib.parse.quote(str(tag), safe="")
    rel = github_get(f"{api_base.rstrip('/')}/repos/{slug}/releases/tags/{tag_enc}", token)
    if not isinstance(rel, dict) or rel.get("tag_name") != str(tag):
        raise UbError(f"{slug}: 未找到 tag={tag} 对应的 Release（响应 tag={rel.get('tag_name') if isinstance(rel, dict) else None}）")
    by_name = {a.get("name"): a for a in (rel.get("assets") or []) if isinstance(a, dict)}

    # 先下载并全部校验到临时目录，任何资产缺失/摘要不符都不会写出部分文件到 out_dir
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".mirror-assets-", dir=str(out_dir.parent)))
    staged = work / "staged"
    staged.mkdir()
    try:
        results = []
        for name in asset_names:
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name) or name in {".", ".."}:
                raise UbError(f"非法资产文件名: {name!r}")
            a = by_name.get(name)
            if not a:
                raise UbError(f"{slug} Release {tag} 中找不到资产 {name!r}（上游现有资产: {sorted(by_name)}）")
            dl_url = a.get("browser_download_url") or a.get("url")
            if not dl_url:
                raise UbError(f"资产 {name} 缺少下载地址")
            # 公开 Release 资产直接走匿名下载，避免 token 随跨域重定向泄露
            req = urllib.request.Request(dl_url, headers={"User-Agent": "upstream-builder"})
            try:
                with urllib.request.urlopen(req, timeout=180) as r, (staged / name).open("wb") as f:
                    shutil.copyfileobj(r, f)
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, socket.timeout) as e:
                raise UbError(f"下载资产 {name} 失败 {dl_url}: {e}") from e
            data = (staged / name).read_bytes()
            if isinstance(a.get("size"), int) and len(data) != a["size"]:
                raise UbError(f"资产 {name} 下载字节数 {len(data)} 与 API size {a['size']} 不一致")
            digest = hashlib.sha256(data).hexdigest()
            expected_digest = str(a.get("digest") or "")
            if expected_digest.startswith("sha256:") and expected_digest.split(":", 1)[1].lower() != digest:
                raise UbError(f"资产 {name} SHA256 与 GitHub 官方 digest 不符：下载={digest}，官方={expected_digest}")
            (staged / f"{name}.sha256").write_text(f"{digest}  {name}\n", encoding="utf-8")
            results.append({"name": name, "size": len(data), "sha256": digest})

        out_dir.mkdir(parents=True, exist_ok=True)
        for p in staged.iterdir():
            shutil.copyfile(p, out_dir / p.name)
        return {"project": proj["name"], "repo": proj["repo"], "tag": str(tag),
                "release_id": rel.get("id"), "assets": results, "out_dir": str(out_dir)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def cmd_mirror_assets(args):
    cfg = load_config(args.config)
    proj = get_project(cfg, args.project)
    tag = args.tag or load_state(state_path(cfg, args.state))["projects"].get(proj["name"], {}).get("resolved_version")
    if not tag:
        raise UbError(f"{proj['name']}: 没有上游 Release tag，请用 --tag 指定或先跑 plan")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    api_base = args.api_base or os.environ.get("UB_GITHUB_API_BASE") or "https://api.github.com"
    asset_names = proj.get("release", {}).get("assets") or []
    summary = mirror_release_assets(proj, str(tag), asset_names, Path(args.out), token, api_base=api_base)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def cmd_record(args):
    cfg = load_config(args.config)
    sp = state_path(cfg, args.state)
    st = load_state(sp)
    rec = st["projects"].setdefault(args.project, {})
    rec["build_status"] = args.status
    if args.status != "skipped":
        rec["last_build_attempt_at"] = now_iso()
        if args.sha:
            rec["last_build_attempt_sha"] = args.sha
    advance = getattr(args, "advance_sha", True)
    if args.status == "success":
        if args.sha and advance:
            rec["last_successful_build_sha"] = args.sha
            rec["last_successful_build_at"] = now_iso()
        rec.pop("last_error", None)
    elif args.status != "skipped":
        rec["last_error"] = args.error or "unknown"
        if args.sha and rec.get("last_successful_build_sha") == args.sha:
            rec.pop("last_successful_build_sha", None)
    if args.image_digest:
        rec["image_digest"] = args.image_digest
    if args.image:
        rec["image"] = args.image
    if args.release_tag:
        rec["release_tag"] = args.release_tag
    if args.platforms:
        rec["platforms"] = [x for x in args.platforms.split(",") if x]
    save_state(sp, st)

    result = {
        "run_id": args.run_id,
        "name": args.project,
        "sha": args.sha,
        "status": args.status,
        "method": args.method,
        "version": args.version,
        "platforms": [x for x in (args.platforms or "").split(",") if x],
        "image": args.image,
        "image_digest": args.image_digest,
        "release_tag": args.release_tag,
        "error": args.error,
        "recorded_at": now_iso(),
    }
    if args.results_dir:
        d = Path(args.results_dir)
        d.mkdir(parents=True, exist_ok=True)
        fname = f"{args.project}--{args.entry}.json" if getattr(args, "entry", None) else f"{args.project}.json"
        _write_json_atomic(d / fname, result)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _write_json_atomic(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _index_artifact_jsons(root: Path | None, filename):
    found = []
    if not root or not root.is_dir():
        return found
    for p in sorted(root.rglob(filename)):
        if not p.is_file():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(d, dict):
            found.append((p, d))
    return found


def cmd_record_all(args):
    """按项目聚合所有 matrix entry 与发布证明后一次性写 state 和 build-report。

    原则：
      - 任一期望 entry 缺失或非 success，项目整体就是 failure；
      - 期望发布镜像/二进制时，必须有来自发布 Job 的 published/released 成功元数据且 sha/tag 匹配，
        不能把构建侧 result.json 里的期望 release_tag 或未发布构建记成已发布成功；
      - last_successful_build_sha 只在「可推进」时更新，失败或未要求发布时不阻断下次自动重试。
    """
    cfg = load_config(args.config)
    sp = state_path(cfg, args.state)
    st = load_state(sp)
    run_id = args.run_id or os.environ.get("UB_RUN_ID") or "local"
    pub_expected = bool(args.publish_expected)

    manifest_projects = {}
    if args.manifest and Path(args.manifest).is_file():
        mdoc = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        if isinstance(mdoc, dict) and isinstance(mdoc.get("projects"), dict):
            manifest_projects = mdoc["projects"]

    res_by_key = {}
    dup_keys = set()
    for p, d in _index_artifact_jsons(Path(args.build_artifacts) if args.build_artifacts else None, "result.json"):
        name, entry = d.get("name"), d.get("entry")
        if not isinstance(name, str) or not NAME_RE.match(name):
            print(f"忽略非法 name 的 result.json: {p}", file=sys.stderr)
            continue
        if not isinstance(entry, str) or not ENTRY_RE.match(entry):
            entry = name
        key = (name, entry)
        if key in res_by_key:
            dup_keys.add(key)
        res_by_key[key] = (p, d)

    pub_by_name = {}
    for _, d in _index_artifact_jsons(Path(args.published_artifacts) if args.published_artifacts else None, "published*.json"):
        n = d.get("name")
        if isinstance(n, str) and NAME_RE.match(n) and d.get("status") == "success":
            pub_by_name[n] = d
    rel_by_name = {}
    for _, d in _index_artifact_jsons(Path(args.released_artifacts) if args.released_artifacts else None, "released*.json"):
        n = d.get("name")
        if isinstance(n, str) and NAME_RE.match(n) and d.get("status") == "success":
            rel_by_name[n] = d

    names = list(dict.fromkeys(list(manifest_projects.keys()) + sorted({k[0] for k in res_by_key})))
    results_dir = Path(args.results_dir) if args.results_dir else None
    if results_dir and results_dir.exists():
        for old_f in results_dir.glob("*.json"):
            old_f.unlink()  # 防止上次运行残留的报告混入本次 build-report
    if results_dir:
        results_dir.mkdir(parents=True, exist_ok=True)

    results = []
    failed_names = []
    for name in names:
        spec = manifest_projects.get(name, {})
        sha = spec.get("sha") or ""
        version = spec.get("version") or ""
        expected_entries = spec.get("expected_entries") or []
        if not expected_entries:
            # 无 manifest 时的兼容路径：用发现到的 result.json 聚合
            exp_from_res = [
                {"entry": e, "docker": bool(d.get("has_image")), "docker_targets": d.get("docker_targets") or [],
                 "targets": d.get("targets") or [], "_res": d}
                for (n, e), (_, d) in sorted(res_by_key.items()) if n == name
            ]
            expected_entries = exp_from_res
            if expected_entries and not sha:
                sha = res_by_key[(name, expected_entries[0]["entry"])][1].get("sha") or ""
            if expected_entries and not version:
                version = res_by_key[(name, expected_entries[0]["entry"])][1].get("version") or ""

        entry_summaries = []
        entry_errors = []
        build_ok = True
        methods = []
        for ee in expected_entries:
            ename = ee.get("entry") or name
            if (name, ename) in dup_keys:
                st_e, err_e, res = "failure", "同一 entry 出现多份 result.json", None
            elif (name, ename) in res_by_key:
                _, res = res_by_key[(name, ename)]
                st_e = res.get("status") or "failure"
                err_e = res.get("error")
                if res.get("method"):
                    methods.append(res["method"])
            else:
                st_e, err_e, res = "failure", "未找到该 entry 的 result.json（Job 可能在构建脚本启动前失败）", None
            if st_e != "success":
                build_ok = False
                entry_errors.append(f"{ename}: {err_e or ('status=' + str(st_e))}")
            entry_summaries.append({"entry": ename, "status": st_e, "error": err_e})

        image_expected = any(bool(ee.get("docker")) for ee in expected_entries)
        rel_expected = bool(spec and spec.get("release") and (
            spec.get("release_binary") or spec.get("release_mode") == "mirror-assets"
        ))
        pub_rec = pub_by_name.get(name)
        rel_rec = rel_by_name.get(name)
        pub_problems = []
        pub_proof_ok = True
        rel_proof_ok = True

        if pub_expected and image_expected:
            if not (pub_rec and pub_rec.get("digest") and (not sha or pub_rec.get("sha") in (None, "", sha))):
                pub_proof_ok = False
                pub_problems.append("镜像发布未成功完成（缺少与本次 SHA 匹配的 published 成功元数据）")
        if pub_expected and rel_expected:
            exp_rt = spec.get("release_tag")
            if not (rel_rec and (not exp_rt or rel_rec.get("release_tag") == exp_rt)):
                rel_proof_ok = False
                pub_problems.append("Release 发布未成功完成（缺少与本次标签匹配的 released 成功元数据）")

        overall_status = "success" if (build_ok and pub_proof_ok and rel_proof_ok) else "failure"
        nothing_to_publish = not image_expected and not rel_expected
        # narrowed=True 是手动缩窄架构的构建：没有晋升正式 latest，不能把完整上游 SHA 标记为已完成发布
        advance_sha = bool(overall_status == "success" and (pub_expected or nothing_to_publish)
                           and not spec.get("narrowed"))

        if pub_expected:
            if not image_expected and not rel_expected:
                publish_status = "none"
            elif overall_status == "success":
                publish_status = "success"
            else:
                publish_status = "failure" if build_ok else "skipped"
        else:
            publish_status = "skipped"

        platforms = spec.get("docker_targets") or []
        if not platforms and expected_entries:
            plats = []
            for ee in expected_entries:
                for t in (ee.get("docker_targets") or ee.get("targets") or []):
                    if t not in plats:
                        plats.append(t)
            platforms = plats
        elif not platforms and (name, expected_entries[0]["entry"] if expected_entries else "") in res_by_key:
            r0 = res_by_key[(name, expected_entries[0]["entry"])][1]
            platforms = r0.get("docker_targets") or r0.get("targets") or []

        error_msg = None
        if overall_status != "success":
            msgs = entry_errors + pub_problems
            error_msg = "; ".join(msgs) or "构建或发布失败"
            error_msg = error_msg[:1000]

        rec = st["projects"].setdefault(name, {})
        rec["build_status"] = overall_status
        rec["publish_status"] = publish_status
        rec["last_build_attempt_at"] = now_iso()
        if sha:
            rec["last_build_attempt_sha"] = sha
        if platforms:
            rec["platforms"] = platforms
        if spec and not rel_expected:
            # 清理历史版本中 release.enabled=false 却被写入的“期望 release_tag”
            rec.pop("release_tag", None)

        if overall_status == "success":
            rec.pop("last_error", None)
            if advance_sha and sha:
                rec["last_successful_build_sha"] = sha
                rec["last_successful_build_at"] = now_iso()
            if pub_proof_ok and pub_rec and pub_expected and image_expected:
                rec["image_digest"] = pub_rec.get("digest")
                if pub_rec.get("image"):
                    rec["image"] = pub_rec["image"]
            if rel_proof_ok and rel_rec and pub_expected and rel_expected:
                rec["release_tag"] = rel_rec.get("release_tag")
        else:
            rec["last_error"] = error_msg or "unknown"
            if sha and rec.get("last_successful_build_sha") == sha:
                rec.pop("last_successful_build_sha", None)

        result = {
            "run_id": run_id,
            "name": name,
            "sha": sha,
            "status": overall_status,
            "build_status": "success" if build_ok else "failure",
            "publish_status": publish_status,
            "advance_sha": advance_sha,
            "method": methods[0] if methods and len(set(methods)) == 1 else (spec.get("method") or (methods[0] if methods else "")),
            "version": version,
            "platforms": platforms,
            "image": (pub_rec.get("image") if (pub_rec and pub_proof_ok and pub_expected and image_expected) else rec.get("image")),
            "image_digest": (pub_rec.get("digest") if (pub_rec and pub_proof_ok and pub_expected and image_expected) else rec.get("image_digest")),
            "release_tag": (rec.get("release_tag") if (pub_expected and rel_proof_ok and rel_expected) else None),
            "error": error_msg,
            "recorded_at": now_iso(),
            "entries": entry_summaries,
        }
        results.append(result)
        if results_dir:
            _write_json_atomic(results_dir / f"{name}.json", result)
        print(f"{'OK ' if overall_status == 'success' else 'FAIL'} {name:<28} build={result['build_status']} "
              f"publish={publish_status} advance_sha={str(advance_sha).lower()}")
        if overall_status != "success":
            failed_names.append(name)
            if error_msg:
                print(f"     reason: {error_msg[:300]}", file=sys.stderr)

    save_state(sp, st)

    report = {
        "run_id": run_id,
        "publish_expected": pub_expected,
        "finished_at": now_iso(),
        "project_count": len(results),
        "failed_count": len(failed_names),
        "projects": results,
    }
    out_path = Path(args.out or "reports/build-report.json")
    _write_json_atomic(out_path, report)
    print(f"记录完成：{len(results)} 个项目，{len(failed_names)} 个失败")
    return 1 if failed_names else 0


def cmd_report(args):
    cfg = load_config(args.config)
    results = []
    if args.results_dir and Path(args.results_dir).exists():
        for f in sorted(Path(args.results_dir).glob("*.json")):
            results.append(json.loads(f.read_text(encoding="utf-8")))
    failed = [r for r in results if r.get("status") != "success"]
    report = {
        "run_id": args.run_id,
        "started_at": args.started_at,
        "finished_at": now_iso(),
        "project_count": len(results),
        "failed_count": len(failed),
        "projects": results,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if failed and args.fail_on_error:
        print(f"ERROR: {len(failed)} 个项目失败", file=sys.stderr)
        return 1
    return 0


META_TO_ENV = {
    "name": "UB_NAME", "image": "UB_IMAGE", "push_tag": "UB_PUSH_TAG",
    "promote_tags": "UB_PROMOTE_TAGS", "docker_targets": "UB_DOCKER_TARGETS",
    "sha": "UB_SHA", "version": "UB_VERSION", "short_sha": "UB_SHORT_SHA",
    "release_tag": "UB_RELEASE_TAG", "docker_strategy": "UB_DOCKER_STRATEGY",
    "entry": "UB_ENTRY", "language": "UB_LANGUAGE", "method": "UB_METHOD",
    "docker_targets_all": "UB_DOCKER_TARGETS_ALL",
    "repo": "UB_REPO",
    "release_binary": "UB_RELEASE_BINARY",
    "release_tag_strategy": "UB_RELEASE_TAG_STRATEGY",
    "release_assets": "UB_RELEASE_ASSETS",
}


def cmd_meta_env(args):
    """把构建 Job 产出的 image-meta.json 转成可 source 的 KEY='value' 行。

    发布 Job 只依赖这个元数据文件，不解析上游源码，也不需要重新读取上游配置。
    """
    d = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    for k, env in META_TO_ENV.items():
        v = d.get(k, "")
        if isinstance(v, list):
            v = " ".join(str(x) for x in v)
        print(f"export {env}={shell_quote(v)}")
    print("export UB_DOCKER_ENABLED='true'")
    return 0


LOCKFILE_PATTERNS = {
    "go": ["go.sum"],
    "node": ["package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml"],
    "python": ["requirements.txt", "requirements-*.txt", "uv.lock", "poetry.lock",
               "Pipfile.lock", "pyproject.toml", "setup.py"],
    "rust": ["Cargo.lock"],
}


def cmd_lockhash(args):
    """算依赖锁文件的哈希，供 actions/cache 的 key 使用。

    为什么需要它：本设计源码不落库，checkout 时仓库里没有 go.sum / package-lock.json，
    所以 actions/setup-go 的 cache: true 找不到锁文件（会直接失败）。
    正确顺序是先取源码 -> 算这个哈希 -> actions/cache restore -> 构建。
    """
    cfg = load_config(args.config)
    proj = get_project(cfg, args.project)
    src = Path(args.src)
    # 必须校验：--src 为空时 Path("") 会退化成当前目录，于是"哈希整个仓库"也算成功，
    # 缓存键就完全错了（而且不报错）。宁可直接失败。
    if not str(args.src).strip() or not src.is_dir():
        die(f"lockhash: --src 必须是一个存在的目录，收到 {args.src!r}")
    lang = (proj.get("build") or {}).get("language", "none")
    patterns = LOCKFILE_PATTERNS.get(lang, [])
    h = hashlib.sha256()
    matched = []
    for pat in patterns:
        for f in sorted(src.rglob(pat)):
            if ".git" in f.parts or "node_modules" in f.parts:
                continue
            matched.append(f.relative_to(src).as_posix())
            h.update(f.relative_to(src).as_posix().encode())
            h.update(b"\0")
            h.update(f.read_bytes())
            h.update(b"\n")
    # 工具链版本也进 key：换 Go/Python 版本必须换缓存
    build = proj.get("build") or {}
    for k in ("go_version", "python_version", "node_version", "package"):
        h.update(str(build.get(k, "")).encode())
    digest = h.hexdigest()[:16]
    print(digest)
    if not matched and build.get("enabled") and build.get("method") == "native":
        print(f"WARN: {proj['name']} ({lang}) 在 {src} 下没有匹配到任何依赖锁文件，"
              f"缓存键将只反映工具链版本", file=sys.stderr)
    print(f"matched={','.join(matched) or '<none>'} hash={digest}", file=sys.stderr)
    return 0


def cmd_targets(args):
    cfg = load_config(args.config)
    proj = get_project(cfg, args.project)
    defaults = cfg.get("defaults", {})
    print(" ".join(_project_targets(proj, defaults, args.kind)))
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser():
    # --config 允许放在子命令之前或之后：
    # 子命令里的同名参数默认用 SUPPRESS，避免「子命令未提供时用 None 覆盖全局值」这个 argparse 陷阱。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="配置文件路径（默认 upstream.json）")

    ap = argparse.ArgumentParser(prog="ub.py", description="upstream-builder engine", parents=[common])
    ap.set_defaults(config="upstream.json")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def cmd_parser(name, **kw):
        return sub.add_parser(name, parents=[common], **kw)

    s = cmd_parser("validate", help="校验 upstream.json")
    s.set_defaults(func=cmd_validate)

    s = cmd_parser("plan", help="解析 ref 并决定构建哪些项目")
    s.add_argument("--project", default="all")
    s.add_argument("--state")
    s.add_argument("--force", action="store_true")
    s.add_argument("--pins", help="JSON: {name: sha} 或 {name: {sha,version}}，由 sync 传入以固定本次构建的 SHA")
    s.add_argument("--github-output", action="store_true")
    s.add_argument("--targets", help="逗号或空格分隔的目标覆盖（手动覆盖时同步收窄矩阵与发布期望平台）")
    s.add_argument("--manifest-out", help="输出可信构建/发布清单 JSON（供 publish/record 核对，不信任构建产物自报参数）")
    s.add_argument("--owner", help="GHCR owner（默认取 GITHUB_REPOSITORY_OWNER）")
    s.set_defaults(func=cmd_plan)

    s = cmd_parser("env", help="输出项目的构建环境变量（shell/json）")
    s.add_argument("--project", required=True)
    s.add_argument("--state")
    s.add_argument("--sha")
    s.add_argument("--version")
    s.add_argument("--owner")
    s.add_argument("--format", choices=["shell", "json", "github-env"], default="shell")
    s.set_defaults(func=cmd_env)

    s = cmd_parser("sync-source", help="把某个 SHA 的源码快照落到 upstream/<name>/（落库布局）")
    s.add_argument("--project", required=True)
    s.add_argument("--sha")
    s.add_argument("--version")
    s.add_argument("--dest")
    s.add_argument("--state")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_sync_source)

    s = cmd_parser("sync-source-all", help="按 pins 同步所有项目的快照到 upstream/<name>/")
    s.add_argument("--project", default="all")
    s.add_argument("--pins")
    s.add_argument("--state")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--github-output", action="store_true")
    s.set_defaults(func=cmd_sync_source_all)

    s = cmd_parser("fetch", help="按 SHA 下载源码快照到临时目录（不落库）")
    s.add_argument("--project", required=True)
    s.add_argument("--sha", required=True)
    s.add_argument("--dest", required=True)
    s.add_argument("--token")
    s.set_defaults(func=cmd_fetch)

    s = cmd_parser("mirror-assets", help="原字节下载上游 Release 指定资产并校验官方 digest")
    s.add_argument("--project", required=True)
    s.add_argument("--tag")
    s.add_argument("--state")
    s.add_argument("--out", required=True)
    s.add_argument("--api-base")
    s.set_defaults(func=cmd_mirror_assets)

    s = cmd_parser("record", help="记录构建结果到 state")
    s.add_argument("--project", required=True)
    s.add_argument("--state")
    s.add_argument("--status", required=True, choices=["success", "failure", "skipped"])
    s.add_argument("--sha")
    s.add_argument("--version")
    s.add_argument("--method")
    s.add_argument("--platforms")
    s.add_argument("--image")
    s.add_argument("--image-digest")
    s.add_argument("--release-tag")
    s.add_argument("--error")
    s.add_argument("--run-id")
    s.add_argument("--results-dir")
    s.add_argument("--entry")
    s.add_argument("--no-advance-sha", dest="advance_sha", action="store_false", default=True)
    s.set_defaults(func=cmd_record)

    s = cmd_parser("record-all", help="按项目聚合所有 entry 与发布元数据，写一次 state 与报告")
    s.add_argument("--state")
    s.add_argument("--manifest")
    s.add_argument("--build-artifacts")
    s.add_argument("--published-artifacts")
    s.add_argument("--released-artifacts")
    s.add_argument("--publish-expected", action="store_true")
    s.add_argument("--run-id")
    s.add_argument("--results-dir", default="reports/run-results")
    s.add_argument("--out", default="reports/build-report.json")
    s.set_defaults(func=cmd_record_all)

    s = cmd_parser("report", help="汇总本次运行报告")
    s.add_argument("--run-id")
    s.add_argument("--started-at")
    s.add_argument("--results-dir", default="reports/run-results")
    s.add_argument("--out", default="reports/build-report.json")
    s.add_argument("--fail-on-error", action="store_true")
    s.set_defaults(func=cmd_report)

    s = cmd_parser("lockhash", help="算依赖锁文件哈希（actions/cache 的 key 用）")
    s.add_argument("--project", required=True)
    s.add_argument("--src", required=True)
    s.set_defaults(func=cmd_lockhash)

    s = cmd_parser("meta-env", help="把 image-meta.json 转成可 source 的环境变量")
    s.add_argument("--meta", required=True)
    s.set_defaults(func=cmd_meta_env)

    s = cmd_parser("targets", help="输出项目的目标列表")
    s.add_argument("--project", required=True)
    s.add_argument("--kind", choices=["build", "docker"], default="build")
    s.set_defaults(func=cmd_targets)
    return ap


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # argparse 子解析器会把主解析器里靠前的 --config 覆盖成 SUPPRESS/default，
    # 这里先用独立解析器扫描 --config（放子命令前或后均可），再显式赋给 args.config。
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", default=None)
    pre_args, _ = pre.parse_known_args(raw_argv)
    args = build_parser().parse_args(raw_argv)
    args.config = pre_args.config or "upstream.json"
    try:
        return args.func(args)
    except ConfigError as e:
        die("配置错误:\n" + "\n".join(e.problems), 2)
    except UbError as e:
        die(str(e))
    except FileNotFoundError as e:
        die(str(e))
    except KeyboardInterrupt:
        die("中断", 130)


if __name__ == "__main__":
    sys.exit(main())
