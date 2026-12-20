"""CLI contract, clean-HOME isolation, role overrides, and package-data checks."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from paseo_flow import cli, router

REPO_ROOT = Path(__file__).resolve().parent.parent


class CliAndPackageTests(unittest.TestCase):
    def test_module_help_does_not_create_cache_dir(self):
        with tempfile.TemporaryDirectory() as home:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": home,
                "PYTHONPATH": str(REPO_ROOT),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            completed = subprocess.run(
                [sys.executable, "-m", "paseo_flow", "--help"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("paseo-flow", completed.stdout)
            for cmd in ("select-profile", "dispatch", "recover", "doctor", "attach"):
                self.assertIn(cmd, completed.stdout)
            self.assertFalse((Path(home) / ".cache" / "paseo-flow").exists())

    def test_unknown_commands_roles_and_flags_rejected(self):
        self.assertEqual(
            set(router.DEFAULT_ROUTES),
            {
                "reader",
                "Explore",
                "advisor",
                "plan-check-agent",
                "reviewer",
                "diff-review-agent",
                "implementer",
                "implementation-agent",
                "fast-implementer",
                "small-implementer",
                "complex-implementer",
            },
        )
        bad_argvs = [
            ["unknown-command", "--workspace", "ws"],
            ["select-profile", "unknown-role"],
            ["dispatch", "diff-review-agent", "--workspace", "ws", "--task", "t", "--frame", "f", "--author", "m"],
            ["dispatch", "diff-review-agent", "--workspace", "ws", "--task", "t", "--frame", "f", "--coordinator", "m"],
            ["doctor", "--workspace", "ws", "--task", "t"],
        ]
        for argv in bad_argvs:
            with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(argv)
            self.assertEqual(code, 1)
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["ok"])

    def test_clean_home_paths_and_bundled_roles(self):
        with tempfile.TemporaryDirectory() as home, \
             patch.dict(os.environ, {"HOME": home}, clear=True), \
             patch.object(router, "CONFIG_DIR", None), \
             patch.object(router, "ROLE_DIR", None), \
             patch.object(cli, "CACHE_DIR", None):
            self.assertEqual(router.config_dir(), Path(home) / ".config" / "paseo-flow")
            self.assertEqual(cli.cache_dir(), Path(home) / ".cache" / "paseo-flow")
            for role in (
                "Explore",
                "advisor",
                "plan-check-agent",
                "diff-review-agent",
                "implementation-agent",
            ):
                path = router.role_prompt_path(role)
                self.assertEqual(path, router.BUILTIN_ROLE_DIR / f"{role}.md")
                body = router.role_prompt(role)
                self.assertTrue(body)
                self.assertNotIn("---", body)

            # User override replaces bundled role prompt and supports plain markdown.
            override_dir = Path(home) / ".config" / "paseo-flow" / "roles"
            override_dir.mkdir(parents=True)
            (override_dir / "Explore.md").write_text("Custom Explore instructions\n", encoding="utf-8")
            (override_dir / "reader.md").write_text("---\nname: reader\n---\nCustom reader body\n", encoding="utf-8")
            self.assertEqual(router.role_prompt("Explore"), "Custom Explore instructions")
            self.assertEqual(router.role_prompt_path("Explore"), override_dir / "Explore.md")
            self.assertEqual(router.role_prompt("reader"), "Custom reader body")

            # Unclosed frontmatter and empty files fail closed.
            (override_dir / "advisor.md").write_text("---\nname: advisor\n", encoding="utf-8")
            with self.assertRaisesRegex(router.Blocked, "invalid role prompt"):
                router.role_prompt("advisor")
            (override_dir / "plan-check-agent.md").write_text("   \n", encoding="utf-8")
            with self.assertRaisesRegex(router.Blocked, "invalid role prompt"):
                router.role_prompt("plan-check-agent")

            # Broken symlink does not silently fall back to bundled prompt.
            broken = override_dir / "diff-review-agent.md"
            broken.symlink_to(Path(home) / "nonexistent.md")
            with self.assertRaisesRegex(router.Blocked, "role prompt unavailable"):
                router.role_prompt("diff-review-agent")

    def test_pyproject_declares_script_and_package_data(self):
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["name"], "paseo-flow")
        self.assertEqual(data["project"]["scripts"]["paseo-flow"], "paseo_flow.cli:main")
        self.assertEqual(
            data["tool"]["setuptools"]["package-data"]["paseo_flow"],
            ["*.cjs", "roles/*.md"],
        )
        self.assertTrue((REPO_ROOT / "paseo_flow" / "paseo_client.cjs").is_file())
        self.assertTrue(list((REPO_ROOT / "paseo_flow" / "roles").glob("*.md")))


if __name__ == "__main__":
    unittest.main()
