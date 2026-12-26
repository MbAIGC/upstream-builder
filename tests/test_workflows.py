#!/usr/bin/env python3
"""工作流 YAML 的跨脚本契约检查（纯文本断言，不依赖第三方 YAML 包）。"""
import re
import unittest
from pathlib import Path

WF = Path(__file__).resolve().parents[1] / ".github" / "workflows"


class WorkflowContractTests(unittest.TestCase):
    def read(self, name):
        return (WF / name).read_text(encoding="utf-8")

    def test_build_artifact_names_scoped_by_run_attempt(self):
        txt = self.read("build.yml")
        for m in re.finditer(r"uses: actions/upload-artifact@v\d+\n(?:.*\n){1,10}?\s+name: ([^\n]+)", txt):
            self.assertIn("github.run_attempt", m.group(1), f"artifact 名未按 attempt 隔离: {m.group(1)}")

    def test_all_workflow_actions_use_node24_majors(self):
        old_refs = {
            "actions/checkout@v4", "actions/upload-artifact@v4", "actions/download-artifact@v4",
            "actions/setup-go@v5", "actions/setup-node@v4", "actions/setup-python@v5", "actions/cache@v4",
            "docker/setup-qemu-action@v3", "docker/setup-buildx-action@v3",
        }
        for wf in WF.glob("*.yml"):
            for ref in re.findall(r"uses:\s+([^\s]+)", self.read(wf.name)):
                self.assertNotIn(ref, old_refs, f"{wf.name} 仍引用基于 Node 20 的旧 Action: {ref}")

    def test_publish_uses_trusted_manifest_and_record_checks_publish_results(self):
        txt = self.read("build.yml")
        self.assertGreaterEqual(txt.count("UB_PLAN_MANIFEST:"), 2)
        self.assertIn("UB_PUBLISH_EXPECTED:", txt)
        self.assertIn("PUBLISH_IMAGE_RESULT: ${{ needs.publish-image.result }}", txt)
        self.assertIn("PUBLISH_RELEASE_RESULT: ${{ needs.publish-release.result }}", txt)
        self.assertIn("needs: [plan, build, publish-image, publish-release]", txt)
        # build 部分失败时发布 Job 内部按项目门禁放行健康项目，但最终判定必看 build result
        self.assertIn('[ "$BUILD_RESULT" = "success" ] || failed=1', txt)

    def test_checkout_consistency_and_sync_dispatch_pin(self):
        b = self.read("build.yml")
        self.assertGreaterEqual(b.count("ref: ${{ inputs.checkout_sha || github.sha }}"), 4)
        s = self.read("sync.yml")
        self.assertIn("-f checkout_sha=\"$CHECKOUT_SHA\"", s)
        self.assertIn("commit_sha=$(git rev-parse HEAD)", s)

    def test_optional_publish_downloads_use_pattern_not_bare_name(self):
        b = self.read("build.yml")
        # name: published-a... 在 artifact 不存在时即使 continue-on-error 也会留下 error 注解；pattern 则静默跳过
        self.assertNotIn("name: published-a${{ github.run_attempt }}\n          path: artifacts/published", b)
        self.assertIn("pattern: published-a${{ github.run_attempt }}", b)
        self.assertIn("pattern: released-a${{ github.run_attempt }}", b)


if __name__ == "__main__":
    unittest.main()
