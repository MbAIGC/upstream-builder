#!/usr/bin/env python3
"""ub.py 引擎与状态/快照/记录聚合的回归测试（纯标准库、不触发任何编译或 Docker 构建）。"""
import contextlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import ub  # noqa: E402

SHA1 = "a" * 40
SHA2 = "b" * 40


def call_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = ub.main(argv)
    return rc, out.getvalue(), err.getvalue()


def base_project(name="p", **over):
    p = {
        "name": name,
        "repo": "https://github.com/acme/p",
        "ref": {"type": "branch", "value": "main"},
        "version_source": "sha",
        "build": {
            "enabled": True, "language": "go", "method": "native",
            "go_version": "1.26", "package": ".", "binary": "p", "cross_compile": True,
        },
        "docker": {
            "enabled": True, "strategy": "upstream", "image": f"ghcr.io/{{owner}}/{name}",
            "dockerfile": "Dockerfile", "context": ".", "provenance": False,
            "tags": ["sha-{short_sha}", "latest"],
            "targets": ["linux/amd64", "linux/arm64"],
            "smoke": {"container_port": 8080, "path": "/health", "expect": [200]},
        },
        "release": {"enabled": False, "binary": True, "tag_strategy": "sha"},
    }
    for k, v in over.items():
        p[k] = v
    return p


def base_cfg(projs=None):
    return {
        "version": 2,
        "defaults": {"targets": ["linux/amd64", "linux/arm64"], "continue_on_error": True},
        "sync": {"layout": "repo", "upstream_dir": "upstream", "state_file": "reports/upstream-state.json"},
        "projects": projs or [base_project()],
    }


class ConfigValidationTests(unittest.TestCase):
    def validate(self, cfg):
        return ub.validate_config(cfg)

    def test_current_repo_config_valid(self):
        cfg = json.loads((REPO / "upstream.json").read_text())
        self.assertEqual(ub.validate_config(cfg), [])

    def test_rejects_string_bool_and_bad_types_without_crashing(self):
        bads = []
        p = base_project(); p["build"]["enabled"] = "false"; bads.append(p)
        p = base_project(); p["docker"]["provenance"] = "false"; bads.append(p)
        p = base_project(); p["throttle"] = {"min_interval_hours": float("nan")}; bads.append(p)
        p = base_project(); p["throttle"] = {"min_interval_hours": True}; bads.append(p)
        p = base_project(); p["ref"]["type"] = ["branch"]; bads.append(p)
        p = base_project(); p["version_source"] = "tag"  # branch + tag
        bads.append(p)
        for bp in bads:
            errs = self.validate(base_cfg([bp]))
            self.assertTrue(errs, f"expected validation errors for {bp}")
        # 单独确认每个配置确实报错而非空列表
        for bp in bads:
            self.assertGreater(len(self.validate(base_cfg([bp]))), 0)

    def test_rejects_invalid_smoke_and_tags_and_paths(self):
        cases = []
        p = base_project(); p["docker"]["smoke"]["expect"] = []; cases.append(p)
        p = base_project(); p["docker"]["smoke"]["container_port"] = 0; cases.append(p)
        p = base_project(); p["docker"]["smoke"]["timeout"] = "abc"; cases.append(p)
        p = base_project(); p["docker"]["tags"] = []; cases.append(p)
        p = base_project(); p["docker"]["tags"] = ["bad tag space"]; cases.append(p)
        p = base_project(); p["build"]["workdir"] = "../../escape"; cases.append(p)
        p = base_project(); p["docker"]["targets"] = ["linux/amd64", "linux/amd64"]; cases.append(p)
        p = base_project(); p["build"]["method"] = "dockerfile"; p["docker"]["enabled"] = False; cases.append(p)
        p = base_project(); p["docker"]["strategy"] = "generated"; p["build"]["language"] = "python"; cases.append(p)
        p = base_project(); p["build"]["method"] = "custom"; p["build"]["script"] = "../../evil.sh"; cases.append(p)
        p = base_project(); p["repo"] = "https://github.com/acme/.."; cases.append(p)
        for bp in cases:
            self.assertTrue(self.validate(base_cfg([bp])), f"should fail: {bp}")

    def test_supports_native_command_and_smoke_env_and_rejects_unknown_env_keys(self):
        p = base_project()
        p["build"]["native_command"] = "go build -o {outdir}/p ."
        p["docker"]["smoke"]["env"] = {"FOO": "bar"}
        self.assertEqual(self.validate(base_cfg([p])), [])
        p["docker"]["smoke"]["env"] = {"1BAD-KEY": "x"}
        self.assertTrue(self.validate(base_cfg([p])))


class StateAndPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.sp = self.d / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_state_noop_and_atomic(self):
        st = {"version": 1, "projects": {"a": {"x": 1}}}
        self.assertTrue(ub.save_state(self.sp, st))
        content1 = self.sp.read_text()
        st2 = {"version": 1, "projects": {"a": {"x": 1}}}
        self.assertFalse(ub.save_state(self.sp, st2))
        self.assertEqual(self.sp.read_text(), content1)
        st2["projects"]["a"]["x"] = 2
        self.assertTrue(ub.save_state(self.sp, st2))
        self.assertEqual(ub.load_state(self.sp)["projects"]["a"]["x"], 2)

    def test_load_state_corrupt_raises_uberror(self):
        self.sp.write_text("{broken")
        with self.assertRaises(ub.UbError):
            ub.load_state(self.sp)

    def test_config_flag_before_or_after_subcommand_and_no_silent_fallback(self):
        alt = self.d / "alt.json"
        alt.write_text(json.dumps(base_cfg([base_project("alt-proj")])))
        import subprocess
        for argv in (
            [str(REPO / "scripts/ub.py"), "--config", str(alt), "validate"],
            [str(REPO / "scripts/ub.py"), "validate", "--config", str(alt)],
        ):
            r = subprocess.run([sys.executable, "-B", *argv], cwd=REPO, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("alt-proj", r.stdout)
        missing = self.d / "missing.json"
        r = subprocess.run(
            [sys.executable, "-B", str(REPO / "scripts/ub.py"), "--config", str(missing), "validate"],
            cwd=REPO, capture_output=True, text=True,
        )
        self.assertNotEqual(r.returncode, 0)

    def test_plan_pins_and_no_last_synced_pollution(self):
        p = base_project("pinned", ref={"type": "release-latest"}, version_source="tag")
        cfg = base_cfg([p])
        cp = self.d / "upstream.json"
        cp.write_text(json.dumps(cfg))
        ub.save_state(self.sp, {"version": 1, "projects": {
            "pinned": {"resolved_version": "OLD", "last_synced_sha": SHA2, "last_synced_at": "2026-01-01T00:00:00Z"}
        }})
        mpath = self.d / "manifest.json"
        rc, _, _ = call_main([
            "plan", "--config", str(cp), "--state", str(self.sp), "--force",
            "--pins", json.dumps({"pinned": {"sha": SHA1}}),  # dict 无 version，state 里有旧 version 也不能用旧版本
            "--manifest-out", str(mpath), "--owner", "acme",
        ])
        self.assertEqual(rc, 0)
        rec = ub.load_state(self.sp)["projects"]["pinned"]
        self.assertEqual(rec["resolved_version"], SHA1[:7])
        self.assertEqual(rec["last_synced_sha"], SHA2)  # plan 不提前改 last_synced_*
        self.assertEqual(rec["last_synced_at"], "2026-01-01T00:00:00Z")
        man = json.loads(mpath.read_text())["projects"]["pinned"]
        self.assertEqual(man["sha"], SHA1)
        self.assertEqual(man["docker_targets"], ["linux/amd64", "linux/arm64"])
        self.assertIn("latest", man["promote_tags"])

    def test_plan_pins_string_sha_uses_short_sha_version(self):
        p = base_project("pinned")
        cp = self.d / "upstream.json"
        cp.write_text(json.dumps(base_cfg([p])))
        rc, _, _ = call_main([
            "plan", "--config", str(cp), "--state", str(self.sp), "--force",
            "--pins", json.dumps({"pinned": SHA1}),
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(ub.load_state(self.sp)["projects"]["pinned"]["resolved_version"], SHA1[:7])

    def test_throttle_future_timestamp_not_stuck(self):
        p = base_project("t", throttle={"min_interval_hours": 24})
        rec = {"last_successful_build_sha": SHA2, "last_build_attempt_at": "2999-01-01T00:00:00Z"}
        need, reason = ub._needs_build(p, rec, SHA1, False)
        self.assertTrue(need)
        self.assertEqual(reason, "sha-changed")

    def test_per_project_sync_layout_none_skips_repo_snapshot(self):
        import subprocess
        p = base_project("no-store", sync={"layout": "none"})
        p2 = base_project("keep-store")
        bad = base_project("bad", sync={"layout": "weird"})
        self.assertTrue(ub.validate_config(base_cfg([bad])))
        self.assertEqual(ub.validate_config(base_cfg([p, p2])), [])

        d = Path(tempfile.mkdtemp())
        cfg = base_cfg([p, p2])
        cp = d / "upstream.json"
        cp.write_text(json.dumps(cfg))
        st_path = d / "state.json"
        st_path.write_text(json.dumps({"version": 1, "projects": {
            "no-store": {"resolved_sha": SHA1, "resolved_version": "v1"},
            "keep-store": {"resolved_sha": SHA2, "resolved_version": "v2"},
        }}))
        pins = {"no-store": {"sha": SHA1, "version": "v1"}}
        r = subprocess.run(
            [sys.executable, "-B", str(REPO / "scripts/ub.py"), "sync-source-all", "--config", str(cp),
             "--state", str(st_path), "--project", "no-store", "--pins", json.dumps(pins)],
            cwd=d, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((d / "upstream").exists(), "layout=none 项目不应在仓库内生成源码目录")
        rec = ub.load_state(st_path)["projects"]["no-store"]
        self.assertEqual(rec["last_synced_sha"], SHA1)

        r_env = subprocess.run(
            [sys.executable, "-B", str(REPO / "scripts/ub.py"), "env", "--config", str(cp),
             "--project", "no-store", "--sha", SHA1, "--format", "json"],
            cwd=d, capture_output=True, text=True,
        )
        self.assertEqual(json.loads(r_env.stdout)["UB_SYNC_LAYOUT"], "none")
        r_env2 = subprocess.run(
            [sys.executable, "-B", str(REPO / "scripts/ub.py"), "env", "--config", str(cp),
             "--project", "keep-store", "--sha", SHA2, "--format", "json"],
            cwd=d, capture_output=True, text=True,
        )
        self.assertEqual(json.loads(r_env2.stdout)["UB_SYNC_LAYOUT"], "repo")

    def test_archive_layout_keeps_raw_tarball_and_build_still_fetches_live(self):
        import subprocess
        p = base_project("arc", sync={"layout": "archive"})
        self.assertEqual(ub.validate_config(base_cfg([p])), [])
        tarball = make_tar_bytes({
            "main.go": "package main",
            ".github/workflows/ci.yml": "name: ci",
            "blob.bin": os.urandom(2048),
        })
        d = Path(tempfile.mkdtemp())
        dest = d / "upstream" / "arc"
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(tarball)):
            info = ub.materialize_archive_snapshot(p, SHA1, "v1", dest, None)
        self.assertTrue(info["changed"])
        self.assertEqual((dest / "source.tar.gz").read_bytes(), tarball)  # 字节级完全一致
        up = json.loads((dest / "UPSTREAM.json").read_text())
        self.assertEqual(up["format"], "tar.gz")
        self.assertEqual(up["file_count"], 3)  # 原始归档不剥离 .github，含 README 共 3 个文件? main.go+ci.yml+blob.bin=3

        # 再次同步（SHA 未变）不重下、不重写
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("不应重复下载")):
            again = ub.materialize_archive_snapshot(p, SHA1, "v1", dest, None)
        self.assertFalse(again["changed"])

        # env 输出 archive 布局，且 lib.sh 非 repo 分支把构建源码目录放到临时工作目录（现场拉取）
        cfg = base_cfg([p])
        cp = d / "u.json"; cp.write_text(json.dumps(cfg))
        r_env = subprocess.run(
            [sys.executable, "-B", str(REPO / "scripts/ub.py"), "env", "--config", str(cp),
             "--project", "arc", "--sha", SHA1, "--format", "json"],
            capture_output=True, text=True,
        )
        self.assertEqual(json.loads(r_env.stdout)["UB_SYNC_LAYOUT"], "archive")
        r_bash = subprocess.run(
            ["bash", "-c", 'source scripts/lib.sh; UB_SYNC_LAYOUT=archive UB_NAME=arc UB_WORK="$1" UB_UPSTREAM_DIR=upstream UB_REPO_ROOT="$2"; unset UB_SRC; ub_init_paths; printf %s "$UB_SRC"',
             "bash", str(d / "work"), str(REPO)],
            cwd=REPO, capture_output=True, text=True,
        )
        self.assertEqual(r_bash.stdout.strip(), str(d / "work" / "src" / "arc"))


class MatrixExpansionTests(unittest.TestCase):
    def test_native_per_arch_extra_targets_not_lost_and_smoke_arch(self):
        p = base_project("np")
        p["docker"]["native_per_arch"] = True
        p["build"]["targets"] = ["linux/amd64", "linux/arm64", "windows/amd64"]
        p["docker"]["targets"] = ["linux/arm64"]
        base = {"name": "np", "sha": SHA1, "version": "v1", "language": "go", "method": "native",
                "docker": True, "release": False}
        entries = ub.expand_entries(p, {}, base)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["runner"], "ubuntu-24.04-arm")
        self.assertEqual(e["smoke_arch"], "arm64")
        for t in ["linux/arm64", "linux/amd64", "windows/amd64"]:
            self.assertIn(t, e["targets"].split())

    def test_docker_entry_does_not_invent_binary_target(self):
        p = base_project("np")
        p["docker"]["native_per_arch"] = True
        p["build"]["targets"] = ["linux/amd64"]
        p["docker"]["targets"] = ["linux/amd64", "linux/arm64"]
        base = {"name": "np", "sha": SHA1, "version": "v1", "language": "go", "method": "native",
                "docker": True, "release": False}
        entries = ub.expand_entries(p, {}, base)
        arm_e = [e for e in entries if e["smoke_arch"] == "arm64"][0]
        self.assertEqual(arm_e["targets"], "")  # arm64 不构建未声明的二进制目标
        self.assertEqual(arm_e["docker_targets"], "linux/arm64")

    def test_single_arch_runner_and_qemu(self):
        p = base_project("a64")
        p["build"]["cross_compile"] = False
        p["build"]["targets"] = ["linux/arm64"]
        p["docker"]["targets"] = ["linux/arm64"]
        base = {"name": "a64", "sha": SHA1, "version": "v1", "language": "go", "method": "native",
                "docker": True, "release": False}
        e = ub.expand_entries(p, {}, base)[0]
        self.assertEqual(e["smoke_arch"], "arm64")
        self.assertFalse(e["needs_qemu"])
        self.assertEqual(e["runner"], "ubuntu-24.04-arm")
        p["build"]["cross_compile"] = True
        e = ub.expand_entries(p, {}, base)[0]
        self.assertTrue(e["needs_qemu"])  # amd64 runner 跑 arm64 镜像仍需 QEMU

    def test_override_targets_isolates_tag_and_disables_latest_promotion(self):
        p = base_project("ov")
        cp = Path(tempfile.mkdtemp()) / "u.json"
        sp = cp.parent / "st.json"
        cp.write_text(json.dumps(base_cfg([p])))
        mp = cp.parent / "m.json"
        with mock.patch.object(ub, "resolve_ref", return_value=(SHA1, "abc1234")):
            rc, _, _ = call_main(["plan", "--config", str(cp), "--state", str(sp), "--force",
                          "--targets", "linux/amd64", "--manifest-out", str(mp), "--owner", "acme"])
        self.assertEqual(rc, 0)
        spec = json.loads(mp.read_text())["projects"]["ov"]
        self.assertTrue(spec["narrowed"])
        self.assertEqual(spec["promote_tags"], [])
        self.assertTrue(spec["push_tag"].startswith("sha-aaaaaaa-ov-"))

    def test_pure_image_multi_arch_not_split_into_binary_arch_entries(self):
        p = base_project("pureimg")
        p["build"] = {"enabled": False, "language": "node", "node_version": "22", "cross_compile": False}
        self.assertEqual(ub.validate_config(base_cfg([p])), [])
        base = {"name": "pureimg", "sha": SHA1, "version": "v1", "language": "node", "method": "none",
                "docker": True, "release": False}
        entries = ub.expand_entries(p, {"targets": ["linux/amd64", "linux/arm64"]}, base)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["runner"], "ubuntu-latest")
        self.assertEqual(entries[0]["targets"], "")
        self.assertEqual(entries[0]["docker_targets"], "linux/amd64 linux/arm64")
        self.assertTrue(entries[0]["needs_qemu"])


class EnvContractTests(unittest.TestCase):
    def test_env_contract_fields_and_multiline(self):
        p = base_project("envp")
        p["docker"]["build_args"] = {"GOPROXY": "https://goproxy.cn", "EXTRA": "{short_sha}"}
        p["build"]["build_args"] = {"GOPROXY": "https://old", "B_EXTRA": "1"}
        p["docker"]["base_image"] = "alpine:3.20"
        p["build"]["native_command"] = "echo hi"
        p["docker"]["smoke"]["env"] = {"WB2A_LISTEN": "0.0.0.0:8080"}
        p["docker"]["smoke"]["command"] = "echo line1\nexit 0"
        p["docker"]["targets"] = ["linux/arm64"]
        cfg = base_cfg([p])
        d = Path(tempfile.mkdtemp())
        cp = d / "u.json"; cp.write_text(json.dumps(cfg))
        import subprocess
        r = subprocess.run(
            [sys.executable, "-B", str(REPO / "scripts/ub.py"), "env", "--config", str(cp),
             "--project", "envp", "--sha", SHA1, "--version", "v1.2.3", "--owner", "ACME", "--format", "json"],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        kv = json.loads(r.stdout)
        ba = json.loads(kv["UB_BUILD_ARGS_JSON"])
        self.assertEqual(ba["GOPROXY"], "https://goproxy.cn")
        self.assertEqual(ba["EXTRA"], SHA1[:7])
        self.assertEqual(ba["APP_VERSION"], "v1.2.3")
        self.assertEqual(ba["VERSION"], "v1.2.3")
        self.assertEqual(kv["UB_IMAGE"], "ghcr.io/acme/envp")
        self.assertEqual(kv["UB_BASE_IMAGE"], "alpine:3.20")
        self.assertEqual(kv["UB_NATIVE_COMMAND"], "echo hi")
        self.assertEqual(kv["UB_SMOKE_ARCH"], "arm64")
        self.assertEqual(json.loads(kv["UB_SMOKE_ENV_JSON"]), {"WB2A_LISTEN": "0.0.0.0:8080"})

        r2 = subprocess.run(
            [sys.executable, "-B", str(REPO / "scripts/ub.py"), "env", "--config", str(cp),
             "--project", "envp", "--sha", SHA1, "--version", "v1.2.3", "--format", "github-env"],
            capture_output=True, text=True,
        )
        lines = r2.stdout.splitlines()
        # 多行值走 heredoc，第二行 exit 0 不能作为裸 KEY=... 之外的环境赋值行存在
        idx = next(i for i, l in enumerate(lines) if l.startswith("UB_SMOKE_COMMAND<<"))
        self.assertEqual(lines[idx + 1], "echo line1")
        self.assertEqual(lines[idx + 2], "exit 0")
        self.assertTrue(lines[idx + 3].startswith("UB_ENV_EOF_"))

    def test_docker_tag_version_sanitized(self):
        p = base_project("t", docker={"tags": ["sha-{short_sha}", "{version}"], "image": "ghcr.io/{owner}/t"})
        push, promo = ub.resolve_tags(p, "rel/v1.0", SHA1)
        self.assertIn("rel-v1.0", promo)


def make_tar_bytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            ti = tarfile.TarInfo(f"p-{SHA1[:7]}/" + name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.proj = base_project("snap")

    def tearDown(self):
        self.tmp.cleanup()

    def test_strip_before_digest_and_integrity_early_return(self):
        dest = self.d / "upstream" / "snap"
        tarball = make_tar_bytes({
            "main.go": "package main",
            "README.md": os.urandom(4096),
            ".github/workflows/ci.yml": "name: ci",
        })
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(tarball)):
            info = ub.materialize_snapshot(self.proj, SHA1, "v1", dest, None)
        self.assertTrue(info["changed"])
        up = json.loads((dest / "UPSTREAM.json").read_text())
        # 落盘普通文件 = main.go（1 个，不含 UPSTREAM.json，也不含已剔除的 .github）
        self.assertEqual(up["file_count"], 2)
        self.assertFalse((dest / ".github").exists())
        self.assertEqual(up["stripped"], [".github"])
        digest, n = ub.tree_digest(dest)
        self.assertEqual((digest, n), (up["tree_sha256"], up["file_count"]))

        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("不应重复下载")):
            again = ub.materialize_snapshot(self.proj, SHA1, "v1", dest, None)
        self.assertFalse(again["changed"])
        self.assertEqual(again["reason"], "sha-unchanged")

    def test_failed_download_preserves_old_dest(self):
        dest = self.d / "snap"
        dest.mkdir()
        (dest / "keep.txt").write_text("old-good")
        with mock.patch("urllib.request.urlopen", side_effect=ub.urllib.error.URLError("offline")):
            with self.assertRaises(ub.UbError):
                ub.fetch_snapshot(self.proj, SHA1, dest, None)
        self.assertEqual((dest / "keep.txt").read_text(), "old-good")

    def test_rollback_restores_old_dest_on_swap_failure(self):
        dest = self.d / "snap"
        dest.mkdir()
        (dest / "keep.txt").write_text("old-good")
        tarball = make_tar_bytes({"new.txt": os.urandom(4096)})
        real_rename = os.rename

        state = {"failed": False}
        def flaky(src, dst):
            # 只在外层替换 new -> dest 时瞬态失败一次；回滚 os.rename 正常执行
            if not state["failed"] and Path(dst) == dest and Path(src).name == "snap":
                state["failed"] = True
                raise OSError("simulated move failure")
            return real_rename(src, dst)

        with mock.patch("urllib.request.urlopen", return_value=FakeResp(tarball)), \
             mock.patch("os.rename", side_effect=flaky):
            with self.assertRaises(OSError):
                ub.materialize_snapshot(self.proj, SHA1, "v1", dest, None)
        self.assertEqual((dest / "keep.txt").read_text(), "old-good")
        self.assertFalse((dest / "backup").exists())
        self.assertFalse(any(p.name.startswith(".snap.ub-snap-") for p in self.d.iterdir()))


class RecordAllTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        cfg = base_cfg([base_project("multi")])
        self.cp = self.d / "upstream.json"
        self.cp.write_text(json.dumps(cfg))
        self.sp = self.d / "state.json"
        ub.save_state(self.sp, {"version": 1, "projects": {
            "multi": {"last_successful_build_sha": SHA2, "release_tag": "multi/stale"}
        }})
        self.arts = self.d / "arts"
        (self.arts / "build").mkdir(parents=True)
        (self.arts / "pub").mkdir()
        self.manifest = self.d / "manifest.json"
        self.manifest.write_text(json.dumps({"version": 1, "projects": {
            "multi": {
                "name": "multi", "sha": SHA1, "version": "v2", "method": "native",
                "image": "ghcr.io/acme/multi", "docker": True, "release": False,
                "release_binary": False, "docker_targets": ["linux/amd64", "linux/arm64"],
                "release_tag": "multi/v2",
                "expected_entries": [
                    {"entry": "multi-amd64", "docker": True, "docker_targets": ["linux/amd64"]},
                    {"entry": "multi-arm64", "docker": True, "docker_targets": ["linux/arm64"]},
                ],
            }
        }}))

    def tearDown(self):
        self.tmp.cleanup()

    def write_entry(self, entry, status):
        d = self.arts / "build" / entry
        d.mkdir(parents=True, exist_ok=True)
        (d / "result.json").write_text(json.dumps({
            "name": "multi", "entry": entry, "status": status, "sha": SHA1, "version": "v2",
            "method": "native", "error": None if status == "success" else "boom",
            "release_tag": "multi/v2", "docker_targets": ["linux/amd64" if "amd64" in entry else "linux/arm64"],
        }))

    def run_record(self, publish=False):
        argv = [
            "record-all", "--config", str(self.cp), "--state", str(self.sp),
            "--manifest", str(self.manifest), "--build-artifacts", str(self.arts / "build"),
            "--published-artifacts", str(self.arts / "pub"),
            "--results-dir", str(self.d / "results"), "--out", str(self.d / "report.json"),
            "--run-id", "1",
        ]
        if publish:
            argv.append("--publish-expected")
        return call_main(argv)[0]

    def test_partial_failure_never_advances_success_sha_and_report_honest(self):
        self.write_entry("multi-amd64", "success")
        self.write_entry("multi-arm64", "failure")
        # 也提供 published 证明，构建失败仍然不能算成功
        (self.arts / "pub" / "published-multi.json").write_text(json.dumps({
            "name": "multi", "sha": SHA1, "status": "success", "digest": "sha256:dead", "image": "ghcr.io/acme/multi",
        }))
        rc = self.run_record(publish=True)
        self.assertEqual(rc, 1)
        rec = ub.load_state(self.sp)["projects"]["multi"]
        self.assertEqual(rec["build_status"], "failure")
        self.assertEqual(rec["last_successful_build_sha"], SHA2)
        self.assertNotIn("release_tag", rec)  # release 未启用时清理历史假 release_tag
        rep = json.loads((self.d / "report.json").read_text())
        self.assertEqual(rep["failed_count"], 1)
        self.assertEqual(rep["project_count"], 1)
        files = list((self.d / "results").glob("*.json"))
        self.assertEqual(len(files), 1)
        r = json.loads(files[0].read_text())
        self.assertEqual(r["status"], "failure")

    def test_missing_result_json_counts_as_failure(self):
        self.write_entry("multi-amd64", "success")  # arm64 result.json 根本没生成
        self.assertEqual(self.run_record(publish=False), 1)
        rec = ub.load_state(self.sp)["projects"]["multi"]
        self.assertEqual(rec["build_status"], "failure")
        self.assertEqual(rec["last_successful_build_sha"], SHA2)

    def test_build_success_but_publish_failed_does_not_advance(self):
        self.write_entry("multi-amd64", "success")
        self.write_entry("multi-arm64", "success")
        rc = self.run_record(publish=True)
        self.assertEqual(rc, 1)  # 缺 published 证明
        rec = ub.load_state(self.sp)["projects"]["multi"]
        self.assertEqual(rec["build_status"], "failure")
        self.assertEqual(rec["last_successful_build_sha"], SHA2)
        self.assertIn("发布", rec["last_error"])

        # 补上发布证明后成功推进
        (self.arts / "pub" / "published-multi.json").write_text(json.dumps({
            "name": "multi", "sha": SHA1, "status": "success", "digest": "sha256:good", "image": "ghcr.io/acme/multi",
        }))
        self.assertEqual(self.run_record(publish=True), 0)
        rec = ub.load_state(self.sp)["projects"]["multi"]
        self.assertEqual(rec["last_successful_build_sha"], SHA1)
        self.assertEqual(rec["image_digest"], "sha256:good")

    def test_publish_false_does_not_poison_up_to_date_decision(self):
        self.write_entry("multi-amd64", "success")
        self.write_entry("multi-arm64", "success")
        self.assertEqual(self.run_record(publish=False), 0)
        rec = ub.load_state(self.sp)["projects"]["multi"]
        self.assertEqual(rec["build_status"], "success")
        self.assertEqual(rec["publish_status"], "skipped")
        self.assertEqual(rec["last_successful_build_sha"], SHA2)  # 下次正常 publish=true sync 仍会构建发布

    def test_narrowed_override_never_advances_last_successful_sha(self):
        self.write_entry("multi-amd64", "success")
        # 只有一个 amd64 期望 entry 且构建成功 + 已发布隔离标签
        man = json.loads(self.manifest.read_text())
        man["projects"]["multi"]["narrowed"] = True
        man["projects"]["multi"]["expected_entries"] = [{"entry": "multi-amd64", "docker": True}]
        man["projects"]["multi"]["docker_targets"] = ["linux/amd64"]
        self.manifest.write_text(json.dumps(man))
        (self.arts / "pub" / "published-multi.json").write_text(json.dumps({
            "name": "multi", "sha": SHA1, "status": "success", "digest": "sha256:ov", "image": "ghcr.io/acme/multi",
        }))
        self.assertEqual(self.run_record(publish=True), 0)
        rec = ub.load_state(self.sp)["projects"]["multi"]
        self.assertEqual(rec["last_successful_build_sha"], SHA2)


class MirrorAssetsTests(unittest.TestCase):
    def mirror_project(self, **kw):
        p = {
            "name": "lxmusic-plugin-release",
            "repo": "https://github.com/fly818/lxmusic-plugin-release",
            "ref": {"type": "release-latest"},
            "version_source": "tag",
            "build": {"enabled": False, "language": "none", "method": "none", "test": {"enabled": False}},
            "docker": {"enabled": False},
            "release": {
                "enabled": True, "binary": False, "mode": "mirror-assets",
                "assets": ["lxmusic.jsplugin.zip"], "tag_strategy": "upstream-tag",
            },
        }
        p.update(kw)
        return p

    def test_validator_mirror_assets_rules(self):
        good = self.mirror_project()
        self.assertEqual(ub.validate_config(base_cfg([good])), [])
        # mirror-assets 在矩阵里展开成单个无 docker 的 entry
        entries = ub.expand_entries(good, {"targets": ["linux/amd64"]},
                                    {"name": good["name"], "sha": SHA1, "version": "3.8.2", "language": "none",
                                     "method": "none", "docker": False, "release": True})
        self.assertEqual(len(entries), 1)
        self.assertFalse(entries[0]["docker"])

        bads = [
            self.mirror_project(release={"enabled": True, "mode": "mirror-assets", "tag_strategy": "upstream-tag", "assets": ["../evil.zip"]}),
            self.mirror_project(release={"enabled": True, "mode": "mirror-assets", "tag_strategy": "upstream-tag", "assets": []}),
            self.mirror_project(ref={"type": "branch", "value": "main"}),
            self.mirror_project(build={"enabled": True, "language": "go", "method": "native", "package": ".", "binary": "x", "go_version": "1.26"}),
        ]
        for bp in bads:
            self.assertTrue(ub.validate_config(base_cfg([bp])), f"should reject: {bp}")

    def test_download_verifies_official_digest_and_keeps_bytes(self):
        import http.server
        import threading
        data = b"PK\x03\x04 fake plugin zip bytes" * 100
        good_sha = __import__("hashlib").sha256(data).hexdigest()
        state = {"digest": f"sha256:{good_sha}", "include_asset": True}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                srv = self.server
                if self.path.startswith("/repos/") and "/releases/tags/" in self.path:
                    assets = []
                    if state["include_asset"]:
                        assets.append({
                            "name": "lxmusic.jsplugin.zip", "size": len(data), "digest": state["digest"],
                            "browser_download_url": f"http://127.0.0.1:{srv.server_port}/dl/lxmusic.jsplugin.zip",
                        })
                    body = json.dumps({"tag_name": "3.8.2", "id": 99, "assets": assets}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/dl/lxmusic.jsplugin.zip":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self.send_response(404); self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            d = Path(tempfile.mkdtemp())
            out = d / "out"
            s = ub.mirror_release_assets(self.mirror_project(), "3.8.2", ["lxmusic.jsplugin.zip"], out, None, api_base=base)
            self.assertEqual(s["assets"][0]["sha256"], good_sha)
            self.assertEqual((out / "lxmusic.jsplugin.zip").read_bytes(), data)
            self.assertEqual((out / "lxmusic.jsplugin.zip.sha256").read_text(), f"{good_sha}  lxmusic.jsplugin.zip\n")

            # 官方 digest 不匹配：报错且绝不写出部分文件
            state["digest"] = "sha256:" + "0" * 64
            out2 = d / "out2"
            with self.assertRaises(ub.UbError):
                ub.mirror_release_assets(self.mirror_project(), "3.8.2", ["lxmusic.jsplugin.zip"], out2, None, api_base=base)
            self.assertFalse((out2 / "lxmusic.jsplugin.zip").exists())

            # 上游 Release 缺少声明的资产：报错
            state["include_asset"] = False
            with self.assertRaises(ub.UbError):
                ub.mirror_release_assets(self.mirror_project(), "3.8.2", ["lxmusic.jsplugin.zip"], d / "out3", None, api_base=base)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
