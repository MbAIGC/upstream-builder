#!/usr/bin/env python3
"""Shell 脚本的桩测试：用假 docker/skopeo 验证安全门禁与控制流，绝不调用真实 Docker 或编译。"""
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
SHA1 = "a" * 40
SHA2 = "b" * 40

DOCKER_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["STUB_DOCKER_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if not args:
    sys.exit(0)
if args[0] == "login":
    sys.stdin.read()
    sys.exit(0)
if args[0] == "buildx" and len(args) > 2 and args[1] == "build":
    for a in args:
        if "dest=" in a and a.startswith("type=oci,"):
            dest = a.split("dest=", 1)[1].split(",")[0]
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as out:
                out.write(b"fake-oci-archive")
    sys.exit(0)
if args[0] == "buildx" and "create" in args:
    sys.exit(0)
if args[0] == "buildx" and "inspect" in args:
    if "--raw" in args:
        print(Path(os.environ["FAKE_RAW_MANIFEST"]).read_text())
    else:
        print(os.environ.get("FAKE_DIGEST", "sha256:" + "1" * 64))
    sys.exit(0)
if args[0] == "run":
    print("fakecid123")
    sys.exit(0)
if args[0] == "inspect":
    print("true")
    sys.exit(0)
if args[0] == "exec":
    sys.exit(int(os.environ.get("FAKE_EXEC_RC", "0")))
if args[0] == "port":
    print("127.0.0.1:45678")
    sys.exit(0)
sys.exit(0)
'''.replace("Path(", "__import__('pathlib').Path(")

SKOPEO_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["STUB_SKOPEO_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if args and args[0] == "login":
    sys.stdin.read()
    sys.exit(0)
if args and args[0] == "inspect" and "--config" in args:
    print(open(os.environ["FAKE_CONFIG_JSON"]).read())
    sys.exit(0)
if args and args[0] == "copy":
    dst = args[-1]
    fail_tag = os.environ.get("FAKE_SKOPEO_FAIL_SUFFIX", "")
    if fail_tag and dst.endswith(fail_tag):
        sys.exit(1)
sys.exit(0)
'''


def write_exe(path: Path, content: str):
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class BaseStubTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.bin = self.d / "bin"
        self.bin.mkdir()
        write_exe(self.bin / "docker", DOCKER_STUB)
        write_exe(self.bin / "skopeo", SKOPEO_STUB)
        self.docker_log = self.d / "docker.jsonl"
        self.skopeo_log = self.d / "skopeo.jsonl"
        self.docker_log.touch()
        self.skopeo_log.touch()

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **kw):
        e = os.environ.copy()
        e["PATH"] = str(self.bin) + ":" + e["PATH"]
        e["UB_REPO_ROOT"] = str(REPO)
        e["UB_ARTIFACTS"] = str(self.d / "arts")
        e["UB_OUT"] = str(self.d / "out")
        e["STUB_DOCKER_LOG"] = str(self.docker_log)
        e["STUB_SKOPEO_LOG"] = str(self.skopeo_log)
        e["GITHUB_TOKEN"] = "stub-token"
        e["HOME"] = str(self.d / "home")
        (self.d / "home").mkdir(exist_ok=True)
        e.update(kw)
        return e

    def skopeo_copies(self):
        lines = [json.loads(l) for l in self.skopeo_log.read_text().splitlines() if l]
        return [a[-1] for a in lines if a and a[0] == "copy"]


def make_entry(arts: Path, entry_dir: str, name: str, entry: str, status="success", sha=SHA1, docker=True):
    d = arts / entry_dir
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.json").write_text(json.dumps({
        "name": name, "entry": entry, "status": status, "sha": sha, "version": "v1",
        "has_image": docker, "error": None if status == "success" else "fail",
    }))
    if docker:
        (d / "image.tar").write_bytes(b"x" * 2048)
        (d / "image-meta.json").write_text(json.dumps({
            "name": name, "entry": entry, "image": f"ghcr.io/acme/{name}", "push_tag": f"sha-{sha[:7]}",
            "sha": sha, "version": "v1", "promote_tags": "latest", "docker_targets": "linux/amd64 linux/arm64",
        }))


def make_spec(name, entries, docker=True, sha=SHA1, plats=None):
    return {
        "name": name, "sha": sha, "version": "v1", "image": f"ghcr.io/acme/{name}",
        "docker": docker, "push_tag": f"sha-{sha[:7]}", "promote_tags": ["latest"],
        "docker_targets": plats or ["linux/amd64", "linux/arm64"],
        "expected_entries": entries,
    }


class PublishSecurityAndGateTests(BaseStubTest):
    def write_manifest(self, projects):
        m = self.d / "manifest.json"
        m.write_text(json.dumps({"version": 1, "projects": projects}))
        return m

    def test_traversal_name_in_untrusted_result_rejected(self):
        arts = self.d / "arts"
        spec = make_spec("alpha", [{"entry": "alpha", "docker": True}])
        m = self.write_manifest({"alpha": spec})
        # 恶意产物试图用 ../ 逃逸并在可信目录写文件
        evil_dir = arts / "build-alpha"
        evil_dir.mkdir(parents=True)
        (evil_dir / "result.json").write_text(json.dumps({"name": "../../../escape", "entry": "alpha", "status": "success"}))
        (evil_dir / "image.tar").write_bytes(b"abc")

        out = self.d / "pubout"
        out.mkdir()
        r = subprocess.run(["bash", str(SCRIPTS / "publish-all.sh"), "image"],
                           env=self.env(UB_ARTIFACTS=str(arts), UB_PLAN_MANIFEST=str(m), UB_OUT=str(out)),
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(Path("/tmp/escape").exists())
        self.assertFalse((arts / "escape").exists())
        self.assertEqual(self.skopeo_copies(), [])

    def test_partial_project_skipped_but_healthy_project_published(self):
        arts = self.d / "arts"
        # alpha 一个成功一个失败（还带 image.tar），beta 完整成功
        make_entry(arts, "a1", "alpha", "alpha-amd64", "success")
        make_entry(arts, "a2", "alpha", "alpha-arm64", "failure")
        make_entry(arts, "b1", "beta", "beta", "success")

        sa = make_spec("alpha", [
            {"entry": "alpha-amd64", "docker": True}, {"entry": "alpha-arm64", "docker": True}
        ])
        sb = make_spec("beta", [{"entry": "beta", "docker": True}])
        m = self.write_manifest({"alpha": sa, "beta": sb})
        raw = self.d / "raw.json"
        raw.write_text(json.dumps({"manifests": [
            {"platform": {"os": "linux", "architecture": "amd64"}},
            {"platform": {"os": "linux", "architecture": "arm64"}},
        ]}))
        cfg = self.d / "cfg.json"
        cfg.write_text(json.dumps({"os": "linux", "architecture": "amd64"}))
        out = self.d / "pubout"
        out.mkdir()

        r = subprocess.run(["bash", str(SCRIPTS / "publish-all.sh"), "image"],
                           env=self.env(UB_ARTIFACTS=str(arts), UB_PLAN_MANIFEST=str(m), UB_OUT=str(out),
                                        FAKE_RAW_MANIFEST=str(raw), FAKE_CONFIG_JSON=str(cfg)),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse((out / "published-alpha.json").exists(), "alpha 部分失败却产出了发布成功元数据")
        self.assertTrue((out / "published-beta.json").exists(), f"beta 未发布: {r.stdout}\n{r.stderr}")
        # alpha 的 sha tag / latest 绝不能被推送
        dsts = self.skopeo_copies()
        self.assertFalse(any("alpha:sha-" in d for d in dsts), f"污染了 alpha 标签: {dsts}")
        self.assertFalse(any("alpha:latest" in d for d in dsts))
        self.assertTrue(any("beta:latest" in d for d in dsts))
        self.assertTrue(any("@sha256:" in a[-2] for a in [json.loads(l) for l in self.skopeo_log.read_text().splitlines()] if a[0] == "copy" and a[-1].endswith(":latest")), "晋升来源未固定到 digest")

    def test_publish_image_single_manifest_mismatch_never_pushes_sha_or_latest(self):
        gdir = self.d / "g"
        gdir.mkdir()
        (gdir / "image.tar").write_bytes(b"x" * 100)
        (gdir / "image-meta.json").write_text(json.dumps({
            "name": "solo", "image": "ghcr.io/acme/solo", "push_tag": "sha-aaaaaaa", "sha": SHA1,
        }))
        spec_path = self.d / "spec.json"
        spec_path.write_text(json.dumps(make_spec("solo", [{"entry": "solo", "docker": True}])))

        raw = self.d / "single-manifest.json"
        raw.write_text(json.dumps({"schemaVersion": 2, "config": {"digest": "sha256:c"}}))  # 无 manifests 数组
        cfg = self.d / "single-config.json"
        cfg.write_text(json.dumps({"os": "linux", "architecture": "amd64"}))  # 只有 amd64

        r = subprocess.run(["bash", str(SCRIPTS / "publish-image.sh")],
                           env=self.env(UB_ARTIFACTS=str(gdir), UB_PUBLISH_SPEC=str(spec_path),
                                        FAKE_RAW_MANIFEST=str(raw), FAKE_CONFIG_JSON=str(cfg)),
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        dsts = self.skopeo_copies()
        # 只允许出现 stage-* 候选推送，正式 sha-* 与 latest 都必须未触碰
        for d in dsts:
            self.assertIn(":stage-", d, f"候选验证前就推了正式标签: {d}")

    def test_publish_image_missing_archive_is_error_not_exit0(self):
        gdir = self.d / "g2"
        gdir.mkdir()
        (gdir / "image-meta.json").write_text(json.dumps({
            "name": "solo", "image": "ghcr.io/acme/solo", "push_tag": "sha-aaaaaaa", "sha": SHA1,
        }))
        spec_path = self.d / "spec2.json"
        spec_path.write_text(json.dumps(make_spec("solo", [{"entry": "solo", "docker": True}])))
        r = subprocess.run(["bash", str(SCRIPTS / "publish-image.sh")],
                           env=self.env(UB_ARTIFACTS=str(gdir), UB_PUBLISH_SPEC=str(spec_path)),
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)


class BuildDockerSmokeTests(BaseStubTest):
    def run_bd(self, exec_rc):
        src = self.d / "src"
        src.mkdir(exist_ok=True)
        out = self.d / "bd-out"
        out.mkdir(exist_ok=True)
        return subprocess.run(
            ["bash", str(SCRIPTS / "build-docker.sh")],
            env=self.env(
                UB_SRC=str(src), UB_DOCKERFILE="Dockerfile", UB_DOCKER_CONTEXT=".",
                UB_DOCKER_STRATEGY="upstream", UB_DOCKER_ENABLED="true", UB_DOCKER_TARGETS="linux/amd64 linux/arm64",
                UB_SMOKE_PORT="7863", UB_SMOKE_PATH="/healthz", UB_SMOKE_EXPECT="200", UB_SMOKE_TIMEOUT="2",
                UB_SMOKE_COMMAND="python3 -c true", UB_SMOKE_ARCH="amd64", UB_SMOKE_ENV_JSON='{"WB2A_LISTEN":"0.0.0.0:7863"}',
                UB_NAME="smk", UB_SHORT_SHA="abc1234", UB_IMAGE="ghcr.io/acme/smk", UB_PUSH_TAG="sha-abc1234",
                UB_PROVENANCE="false", FAKE_EXEC_RC=str(exec_rc),
            ),
            capture_output=True, text=True,
        ), src, out

    def test_smoke_command_failure_cleans_container_and_stops(self):
        (self.d / "src").mkdir(parents=True, exist_ok=True)
        (self.d / "src" / "Dockerfile").write_text("FROM scratch\n")
        out = self.d / "bd-out"
        out.mkdir()
        r, _, _ = self.run_bd(1)
        # run_bd 的 env 里 UB_OUT 来自 self.env 默认路径，不依赖上面局部 out
        self.assertNotEqual(r.returncode, 0)
        logs = [json.loads(l) for l in self.docker_log.read_text().splitlines()]
        rm_calls = [a for a in logs if a[0] == "rm"]
        self.assertTrue(rm_calls, "smoke 失败未执行 docker rm 清理容器")
        run_calls = [a for a in logs if a[0] == "run"]
        self.assertTrue(run_calls and "WB2A_LISTEN=0.0.0.0:7863" in run_calls[0], f"smoke.env 未生效: {run_calls}")

    def test_smoke_command_success_produces_meta(self):
        (self.d / "src").mkdir(parents=True, exist_ok=True)
        (self.d / "src" / "Dockerfile").write_text("FROM scratch\n")
        r, _, _ = self.run_bd(0)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        meta = Path(self.env()["UB_OUT"]) / "image-meta.json"
        self.assertTrue(meta.exists(), "成功后未写 image-meta.json")
        self.assertTrue((meta.parent / "image.tar").exists())


class CustomAdapterAndPackageTests(BaseStubTest):
    def test_custom_adapter_runs_with_env_and_skips_docker_when_narrowed_empty(self):
        src = self.d / "src"
        src.mkdir()
        (src / ".ub-sha").write_text(SHA1)
        (src / "UPSTREAM.json").write_text(json.dumps({"sha": SHA1, "tree_sha256": "t"}))
        write_exe(src / "my-adapter.sh", """#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$UB_DIST/$UB_NAME/$UB_VERSION/linux-amd64"
echo "$CUSTOM_VAR" > "$UB_OUT/custom-env.txt"
printf 'bin' > "$UB_DIST/$UB_NAME/$UB_VERSION/linux-amd64/mytool"
""")
        work = self.d / "work"
        env = self.env(
            UB_SYNC_LAYOUT="none", UB_SRC=str(src), UB_WORK=str(work), UB_DIST=str(work / "dist"),
            UB_OUT=str(work / "out"), UB_NAME="myapp", UB_ENTRY="myapp", UB_VERSION="v1.0", UB_BINARY="mytool",
            UB_SHA=SHA1, UB_REPO="https://github.com/acme/myapp", UB_SHORT_SHA=SHA1[:7],
            UB_METHOD="custom", UB_LANGUAGE="go", UB_BUILD_ENABLED="true", UB_BUILD_SCRIPT="my-adapter.sh",
            UB_WORKDIR=".", UB_ENV_JSON='{"CUSTOM_VAR":"hello-inherited"}',
            UB_ENTRY_DOCKER_TARGETS="", UB_DOCKER_ENABLED="true", UB_DOCKER_TARGETS="linux/amd64 linux/arm64",
            UB_RELEASE_ENABLED="true", UB_RELEASE_BINARY="true", UB_RELEASE_ASSETS="linux-amd64", UB_TEST_ENABLED="false",
        )
        r = subprocess.run(["bash", str(SCRIPTS / "run-project.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((work / "out" / "custom-env.txt").read_text().strip(), "hello-inherited")
        pkgs = list((work / "out" / "packages").glob("*.tar.gz"))
        self.assertEqual(len(pkgs), 1)
        res = json.loads((work / "out" / "result.json").read_text())
        self.assertEqual(res["status"], "success")
        self.assertFalse(res["has_image"], "显式空 docker 目标覆盖被错误回退成全量镜像构建")

    def test_package_missing_asset_fails(self):
        work = self.d / "w2"
        (work / "dist").mkdir(parents=True)
        out = work / "out"
        out.mkdir()
        r = subprocess.run(
            ["bash", str(SCRIPTS / "package.sh")],
            env=self.env(UB_SRC=str(self.d), UB_DIST=str(work / "dist"), UB_OUT=str(out),
                         UB_NAME="p", UB_VERSION="v1", UB_RELEASE_ENABLED="true", UB_RELEASE_BINARY="true",
                         UB_RELEASE_ASSETS="linux-amd64"),
            capture_output=True, text=True,
        )
        self.assertNotEqual(r.returncode, 0)


class CommitAndPushTests(unittest.TestCase):
    def test_rebase_retry_on_concurrent_push_and_tag_guard(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            bare = d / "origin.git"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
            c1 = d / "c1"
            c2 = d / "c2"
            for path in (c1, c2):
                subprocess.run(["git", "clone", "-q", str(bare), str(path)], check=True)
                subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True)
                subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
            (c1 / "a.txt").write_text("base\n")
            subprocess.run(["git", "add", "a.txt"], cwd=c1, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=c1, check=True)
            subprocess.run(["git", "push", "-q", "origin", "main"], cwd=c1, check=True)
            subprocess.run(["git", "pull", "-q"], cwd=c2, check=True)

            # c2 抢先推一个不同文件的提交，让脚本首次 push 被拒后触发 rebase 重试
            (c2 / "b.txt").write_text("other\n")
            subprocess.run(["git", "add", "b.txt"], cwd=c2, check=True)
            subprocess.run(["git", "commit", "-qm", "concurrent"], cwd=c2, check=True)
            subprocess.run(["git", "push", "-q", "origin", "main"], cwd=c2, check=True)

            (c1 / "a.txt").write_text("local update\n")
            env = os.environ.copy()
            env.update({"GITHUB_REF_NAME": "main", "GITHUB_REF_TYPE": "branch", "UB_REPO_ROOT": str(c1)})
            r = subprocess.run(["bash", str(SCRIPTS / "commit-and-push.sh"), "test state", "a.txt"],
                               cwd=c1, env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            log = subprocess.run(["git", "log", "--oneline", "origin/main"], cwd=c1, capture_output=True, text=True).stdout
            self.assertIn("test state", log)
            self.assertIn("concurrent", log)

            # tag ref 拒绝推送
            env["GITHUB_REF_TYPE"] = "tag"
            env["GITHUB_REF_NAME"] = "v1.2.3"
            (c1 / "a.txt").write_text("dirty change on tag\n")
            r2 = subprocess.run(["bash", str(SCRIPTS / "commit-and-push.sh"), "should fail", "a.txt"],
                                cwd=c1, env=env, capture_output=True, text=True)
            self.assertNotEqual(r2.returncode, 0)


GH_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["STUB_GH_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if args[:2] == ["release", "view"]:
    if os.environ.get("FAKE_RELEASE_EXISTS", "0") == "1":
        print("asset.zip")
        sys.exit(0)
    sys.stderr.write("release not found\n")
    sys.exit(1)
sys.exit(0)
'''


class PublishReleaseMirrorTests(unittest.TestCase):
    def test_mirror_mode_uploads_zip_as_is_and_writes_released_meta(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            bindir = d / "bin"
            bindir.mkdir()
            write_exe(bindir / "gh", GH_STUB)
            gh_log = d / "gh.jsonl"
            gh_log.touch()

            arts = d / "group"
            rdir = arts / "entry" / "release-assets"
            rdir.mkdir(parents=True)
            (rdir / "lxmusic.jsplugin.zip").write_bytes(b"zip-bytes-exact")
            (rdir / "lxmusic.jsplugin.zip.sha256").write_text("abc  lxmusic.jsplugin.zip\n")

            spec = {
                "name": "lxmusic-plugin-release", "repo": "https://github.com/fly818/lxmusic-plugin-release",
                "version": "3.8.2", "sha": SHA1, "language": "none", "method": "none",
                "release": True, "release_binary": False, "release_mode": "mirror-assets",
                "release_assets": ["lxmusic.jsplugin.zip"],
                "release_tag": "lxmusic-plugin-release/3.8.2", "release_tag_strategy": "upstream-tag",
            }
            sp = d / "spec.json"
            sp.write_text(json.dumps(spec))
            out = d / "pub"
            out.mkdir()
            env = os.environ.copy()
            env.update({
                "PATH": str(bindir) + ":" + env["PATH"], "UB_REPO_ROOT": str(REPO),
                "UB_ARTIFACTS": str(arts), "UB_OUT": str(out), "UB_PUBLISH_SPEC": str(sp),
                "STUB_GH_LOG": str(gh_log),
            })
            r = subprocess.run(["bash", str(SCRIPTS / "publish-release.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            calls = [json.loads(l) for l in gh_log.read_text().splitlines()]
            create_calls = [a for a in calls if a[:2] == ["release", "create"]]
            self.assertEqual(len(create_calls), 1)
            cc = create_calls[0]
            self.assertEqual(cc[2], "lxmusic-plugin-release/3.8.2")
            self.assertTrue(any(x.endswith("lxmusic.jsplugin.zip") for x in cc))
            self.assertTrue(any(x.endswith(".zip.sha256") for x in cc))
            self.assertNotIn("--prerelease", cc)
            self.assertTrue((out / "released-lxmusic-plugin-release.json").is_file())

    def test_mirror_mode_missing_expected_asset_fails_without_create(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            bindir = d / "bin"; bindir.mkdir()
            write_exe(bindir / "gh", GH_STUB)
            gh_log = d / "gh.jsonl"; gh_log.touch()
            arts = d / "arts"; arts.mkdir()
            spec = {
                "name": "lxmusic-plugin-release", "release": True, "release_binary": False,
                "release_mode": "mirror-assets", "release_assets": ["lxmusic.jsplugin.zip"],
                "release_tag": "lxmusic-plugin-release/3.8.2", "release_tag_strategy": "upstream-tag",
            }
            sp = d / "spec.json"; sp.write_text(json.dumps(spec))
            env = os.environ.copy()
            env.update({
                "PATH": str(bindir) + ":" + env["PATH"], "UB_REPO_ROOT": str(REPO),
                "UB_ARTIFACTS": str(arts), "UB_OUT": str(d / "out"), "UB_PUBLISH_SPEC": str(sp),
                "STUB_GH_LOG": str(gh_log),
            })
            r = subprocess.run(["bash", str(SCRIPTS / "publish-release.sh")], env=env, capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            calls = [json.loads(l) for l in gh_log.read_text().splitlines()]
            self.assertFalse(any(a[:2] == ["release", "create"] for a in calls))


if __name__ == "__main__":
    unittest.main()
