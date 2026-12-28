import unittest

from app import verify_runner


class VerifyBrowserUiPlanTest(unittest.TestCase):
    def test_build_verification_plan_auto_synthesizes_browser_ui_check(self):
        req = {"code": "VFA-20261228-001", "api_contract": {}}
        subs = [
            {
                "project_id": 5,
                "project_label": "VFA 前端",
                "deploy_order": 20,
                "branch_name": "fde/vfa-20261228-001",
                "current_head_sha": "abc123456789",
                "base_main_sha": "def987654321",
                "project_config": {"test_preview_url": "http://192.168.22.206:18580"},
            }
        ]
        plan = verify_runner.build_verification_plan(req, subs, None)
        bui = plan.get("browser_ui_checks") or []
        self.assertEqual(len(bui), 1)
        self.assertEqual(bui[0]["url"], "http://192.168.22.206:18580")

    def test_build_verification_plan_honors_custom_verify_yaml_browser_ui(self):
        req = {"code": "VFA-20261228-002", "api_contract": {}}
        subs = [{"project_id": 5, "project_label": "VFA 前端", "deploy_order": 10, "project_config": {}}]
        plan = verify_runner.build_verification_plan(
            req,
            subs,
            None,
            repo_verify_configs=[
                (
                    "VFA 前端:.fde/verify.yaml",
                    {
                        "browser_ui_checks": [
                            {"name": "登录页视觉检查", "url": "http://192.168.22.206:18580/login", "expect_text": "Vue FastAPI Admin"}
                        ]
                    },
                )
            ],
        )
        bui = plan.get("browser_ui_checks") or []
        self.assertEqual(len(bui), 1)
        self.assertEqual(bui[0]["expect_text"], "Vue FastAPI Admin")


if __name__ == "__main__":
    unittest.main()
