# /// script
# dependencies = ["PyYAML==6.0.2"]
# ///
"""Check release.yml offline; no GitHub expression or shell command is executed."""

import shlex
import unittest
from pathlib import Path

import yaml


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/release.yml"
MASTER = "github.ref == 'refs/heads/master'"
IMAGE = "$ECR_REGISTRY/$ECR_REPOSITORY"


class ReleasePolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # BaseLoader keeps the Actions key "on" a string.
        cls.workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        cls.job = cls.workflow["jobs"]["release"]
        cls.steps = cls.job["steps"]

    def test_versioned_artifacts_for_master_and_fix_branches(self):
        self.assertCountEqual(self.workflow["on"]["push"]["branches"], ["master", "fix/*"])
        self.assertNotIn("if", self.job)
        self.assertEqual(self.workflow["env"]["IMAGE_TAG"], "${{ github.sha }}")
        writers = [step for step in self.steps if "$GITHUB_ENV" in step.get("run", "")]
        self.assertEqual(
            [(s.get("if"), s["run"].strip()) for s in writers],
            [("startsWith(github.ref, 'refs/heads/fix/')",
              'echo "IMAGE_TAG=fix-$IMAGE_TAG" >> "$GITHUB_ENV"')],
        )

    def test_versioned_push_unguarded_and_latest_writes_master_only(self):
        writes = []
        for step in self.steps:
            for line in step.get("run", "").splitlines():
                args = shlex.split(line)
                if args[:2] in (["docker", "tag"], ["docker", "push"]):
                    writes.append((args, step.get("if")))
        self.assertEqual(writes, [
            (["docker", "tag", "$BUILD_NAME", f"{IMAGE}:$IMAGE_TAG"], None),
            (["docker", "push", f"{IMAGE}:$IMAGE_TAG"], None),
            (["docker", "tag", "$BUILD_NAME", f"{IMAGE}:latest"], MASTER),
            (["docker", "push", f"{IMAGE}:latest"], MASTER),
        ])

    def test_semantic_release_uses_real_master_ref(self):
        guards = [s.get("if") for s in self.steps
                  if s.get("uses", "").startswith("relekang/python-semantic-release@")]
        self.assertEqual(guards, [MASTER])


if __name__ == "__main__":
    unittest.main()
