import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from app import product_console, project_onboarding


class ProjectOnboardingTest(unittest.TestCase):
    def test_detect_vue_frontend_stack(self):
        tree = [
            {"name": "package.json", "type": "blob"},
            {"name": "vite.config.js", "type": "blob"},
            {"name": "src", "type": "tree"},
            {"name": "i18n", "type": "tree"},
            {"name": "tests", "type": "tree"},
            {"name": "README.md", "type": "blob"},
        ]
        res = project_onboarding.detect_repo_stack(tree, repo_path="pwl/vfa-front")
        self.assertEqual(res["role"], "frontend")
        self.assertIn("src/", res["recommended_allowed_paths"])
        self.assertIn("tests/", res["recommended_allowed_paths"])
        self.assertIn("vue-frontend-craft", res["recommended_skills"])
        self.assertEqual(res["recommended_command"][:3], ["python3", "-m", "unittest"])

    def test_detect_fastapi_backend_stack(self):
        tree = [
            {"name": "pyproject.toml", "type": "blob"},
            {"name": "app", "type": "tree"},
            {"name": "run.py", "type": "blob"},
            {"name": "tests", "type": "tree"},
        ]
        res = project_onboarding.detect_repo_stack(tree, repo_path="pwl/vfa-back")
        self.assertEqual(res["role"], "backend")
        self.assertIn("app/", res["recommended_allowed_paths"])
        self.assertIn("run.py", res["recommended_allowed_paths"])
        self.assertIn("pytest", res["recommended_command"])
        self.assertIn("python-api-craft", res["recommended_skills"])

    def test_upsert_broker_project_token_preserves_existing_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            bpath = Path(tmp) / "runtime.json"
            bpath.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "projects": {
                            "11": {
                                "repository": "pwl/vfa-back",
                                "git_remote": "ssh://git@192.168.22.179:2222/pwl/vfa-back.git",
                                "publication_token": "tok-old",
                                "publication_user_id": 56,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            ok = project_onboarding.upsert_broker_project_token(
                gitlab_project_id=15,
                repository="team/demo-api",
                default_branch="main",
                publication_token="glpat-demo-token",
                publication_user_id=77,
                broker_runtime_path=bpath,
            )
            self.assertTrue(ok)
            saved = json.loads(bpath.read_text(encoding="utf-8"))
            self.assertIn("11", saved["projects"])
            self.assertIn("15", saved["projects"])
            self.assertEqual(saved["projects"]["15"]["publication_user_id"], 77)
            self.assertEqual(saved["projects"]["15"]["git_remote"], "ssh://git@192.168.22.179:2222/team/demo-api.git")

    def test_gitlab_discover_and_inspect_handlers(self):
        def fake_gitlab_get(path: str, timeout: float = 6.0):
            if path.startswith("/api/v4/projects?"):
                return [
                    {"id": 12, "name": "vfa-front", "path_with_namespace": "pwl/vfa-front", "default_branch": "main"},
                    {"id": 19, "name": "new-portal", "path_with_namespace": "pwl/new-portal", "default_branch": "main"},
                ]
            if path == "/api/v4/projects/19":
                return {"id": 19, "name": "new-portal", "path_with_namespace": "pwl/new-portal", "default_branch": "main"}
            if "/repository/branches/main" in path:
                return {"name": "main", "protected": True, "commit": {"id": "a" * 40}}
            if "/repository/tree" in path:
                return [
                    {"name": "package.json", "type": "blob"},
                    {"name": "vite.config.ts", "type": "blob"},
                    {"name": "src", "type": "tree"},
                ]
            if "/members/all" in path:
                return [
                    {"id": 1, "username": "root", "name": "Admin", "state": "active", "bot": False, "access_level": 50},
                    {"id": 42, "username": "alice", "name": "Alice", "state": "active", "bot": False, "access_level": 30},
                    {"id": 99, "username": "project_19_bot", "name": "Bot", "state": "active", "bot": True, "access_level": 40},
                ]
            raise AssertionError(f"unexpected gitlab path: {path}")

        with (
            mock.patch.object(product_console, "_gitlab_get", side_effect=fake_gitlab_get),
            mock.patch.object(
                product_console,
                "_db_query",
                side_effect=[
                    [{"id": 5, "gitlab_project_id": 12, "path": "pwl/vfa-front", "label": "VFA 前端"}],
                    [],
                ],
            ),
        ):
            disc = product_console.product_gitlab_discover()
            self.assertEqual(disc["total"], 2)
            by_id = {x["id"]: x for x in disc["items"]}
            self.assertTrue(by_id[12]["already_registered"])
            self.assertFalse(by_id[19]["already_registered"])

            ins = product_console.product_gitlab_inspect(19)
            self.assertTrue(ins["ok"])
            self.assertTrue(ins["branch_protected"])
            self.assertEqual(ins["detected"]["role"], "frontend")
            self.assertEqual(ins["recommended_owner_id"], 42)
            self.assertEqual(ins["recommended_reviewer_id"], 1)
            self.assertEqual(len(ins["members"]), 2)
            self.assertTrue(ins["default_image_digest"].startswith("sha256:"))


if __name__ == "__main__":
    unittest.main()
