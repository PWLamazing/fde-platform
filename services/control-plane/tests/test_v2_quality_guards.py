"""Unit tests for FDE v2 production quality guards, auth policies, and settings sanitization."""
from __future__ import annotations

import shutil
import unittest

from app import console_auth, product_console, product_server, requirement_engine


class QualityGuardsTest(unittest.TestCase):
    def test_ast_test_regression_guard_allows_compat_and_blocks_cheating(self):
        before = """
import unittest

class SampleTest(unittest.TestCase):
    def test_badge(self):
        self.assertRegex("x", r"old")
        self.assertIn("a", "ab")

    def test_save(self):
        self.assertEqual(2, 1 + 1)
"""
        after_compat = before.replace('r"old"', 'r"(?:old|new)"')
        self.assertEqual(
            requirement_engine._check_test_regression_guard("tests/test_auto_sample.py", before, after_compat),
            [],
        )

        after_deleted = before.replace("    def test_save(self):\n        self.assertEqual(2, 1 + 1)\n", "")
        errs_del = requirement_engine._check_test_regression_guard("tests/test_auto_sample.py", before, after_deleted)
        self.assertTrue(errs_del and "删除或减少" in errs_del[0])

        after_skip = before.replace("    def test_save(self):", "    @unittest.skip('later')\n    def test_save(self):")
        errs_skip = requirement_engine._check_test_regression_guard("tests/test_auto_sample.py", before, after_skip)
        self.assertTrue(errs_skip and "skip" in errs_skip[0])

        after_noop = before.replace("self.assertEqual(2, 1 + 1)", "self.assertTrue(True)")
        errs_noop = requirement_engine._check_test_regression_guard("tests/test_auto_sample.py", before, after_noop)
        self.assertTrue(errs_noop)

    def test_semantic_merge_guard_catches_duplicate_vue_sections_and_python_defs(self):
        dup_vue_js = """
const app = {
  computed: { a() { return 1; } },
  computed: { b() { return 2; } }
};
"""
        errs = requirement_engine._detect_semantic_merge_duplications("app.js", dup_vue_js)
        self.assertTrue(any("computed" in e for e in errs))

        dup_py = "def foo():\n    return 1\n\ndef foo():\n    return 2\n"
        py_errs = requirement_engine._detect_semantic_merge_duplications("server.py", dup_py)
        self.assertTrue(any("foo" in e for e in py_errs))

    @unittest.skipUnless(shutil.which("node"), "node binary not installed in test host")
    def test_node_real_js_syntax_check(self):
        bad_js = "const broken = { a: 1, ;"
        errs = requirement_engine._detect_semantic_merge_duplications("app.js", bad_js)
        self.assertTrue(any("node --check" in e for e in errs))

        good_esm = "export function sum(a, b) { return a + b; }\n"
        self.assertEqual(requirement_engine._detect_semantic_merge_duplications("mod.js", good_esm), [])

    def test_repo_blob_filter_skips_vendor_and_binaries(self):
        self.assertTrue(requirement_engine._should_skip_repo_blob("node_modules/vue/index.js"))
        self.assertTrue(requirement_engine._should_skip_repo_blob("dist/bundle.min.js"))
        self.assertTrue(requirement_engine._should_skip_repo_blob("assets/logo.png"))
        self.assertFalse(requirement_engine._should_skip_repo_blob("src/app.js"))
        self.assertFalse(requirement_engine._should_skip_repo_blob("tests/test_auto_a.py"))

    def test_username_policy_allows_two_char_accounts(self):
        self.assertIsNotNone(console_auth.USERNAME_RE.fullmatch("qa"))
        self.assertIsNotNone(console_auth.USERNAME_RE.fullmatch("qa_tester-01"))
        self.assertIsNone(console_auth.USERNAME_RE.fullmatch("a"))
        self.assertIsNone(console_auth.USERNAME_RE.fullmatch("1qa"))

    def test_login_rate_limiter_blocks_after_threshold(self):
        key = "127.0.0.1:unit_test_rate_user"
        product_server._clear_login_failures(key)
        try:
            for _ in range(product_server.LOGIN_RATE_MAX_FAILURES - 1):
                product_server._record_login_failure(key)
                self.assertEqual(product_server._check_login_rate_limit(key), 0)
            product_server._record_login_failure(key)
            self.assertGreater(product_server._check_login_rate_limit(key), 0)
        finally:
            product_server._clear_login_failures(key)

    def test_system_settings_defaults_contain_no_personal_ids_or_lan_ips(self):
        defaults = product_console.SystemSettingsModel().model_dump()
        self.assertEqual(defaults["feishu_app_id"], "")
        self.assertEqual(defaults["feishu_allowed_chats"], "")
        self.assertEqual(defaults["feishu_allowed_users"], "")
        self.assertNotIn("192.168.", defaults["gitlab_public_url"])
        self.assertNotIn("claudecode.net", defaults["model_base_url"])

    def test_jenkins_origin_rewrite_and_poll_gate(self):
        rewritten = requirement_engine._rewrite_jenkins_origin(
            "http://localhost:8080/queue/item/42/",
            "http://192.168.22.179:8080",
        )
        self.assertEqual(rewritten, "http://192.168.22.179:8080/queue/item/42/")
        self.assertTrue(requirement_engine._job_needs_status_poll({"triggered": True, "build_status": "BUILDING"}))
        self.assertFalse(requirement_engine._job_needs_status_poll({"triggered": True, "build_status": "SUCCESS"}))
        self.assertFalse(requirement_engine._job_needs_status_poll({"triggered": False}))

    def test_gitlab_oauth_blob_authenticated_encryption_roundtrip(self):
        key = b"unit-test-signing-key-32-bytes!!"
        payload = {"sidhash": {"access_token": "gl-secret", "user": {"username": "dev1"}, "exp": 9999999999}}
        blob = product_console._seal_oauth_blob(payload, key)
        self.assertNotIn(b"gl-secret", blob)
        opened = product_console._open_oauth_blob(blob, key)
        self.assertEqual(opened, payload)
        tampered = bytearray(blob)
        tampered[-1] ^= 0xFF
        self.assertIsNone(product_console._open_oauth_blob(bytes(tampered), key))
        self.assertIsNone(product_console._open_oauth_blob(blob, b"wrong-key"))

    def test_attachment_image_magic_bytes_validation(self):
        self.assertEqual(product_console._detect_image_ext(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16), "png")
        self.assertEqual(product_console._detect_image_ext(b"\xff\xd8\xff\xe0" + b"\x00" * 16), "jpg")
        self.assertEqual(product_console._detect_image_ext(b"GIF89a" + b"\x00" * 16), "gif")
        self.assertEqual(product_console._detect_image_ext(b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 8), "webp")
        self.assertIsNone(product_console._detect_image_ext(b"<svg onload=alert(1)></svg>"))
        self.assertIsNone(product_console._detect_image_ext(b"<html><body>not an image</body></html>"))

    def test_builtin_pstack_discipline_skills_registered_and_assembled(self):
        from app import engineering_assets
        by_id = {s["id"]: s for s in engineering_assets.BUILTIN_SKILLS}
        self.assertIn("root-cause-minimal-diff", by_id)
        self.assertIn("查根因禁贴创可贴", by_id["root-cause-minimal-diff"]["instructions"])
        self.assertIn("测行为不测实现", by_id["testing-reliability"]["instructions"])
        ctx = engineering_assets.assemble_project_context(
            project_cfg={},
            project_label="Demo",
            project_path="demo/app",
            repo_files={},
            requirement_text="修复登录校验报错 bug 并补充回归测试",
            skill_library=engineering_assets.BUILTIN_SKILLS,
        )
        active_ids = {s["id"] for s in ctx["active_skills"]}
        self.assertIn("root-cause-minimal-diff", active_ids)
        self.assertIn("testing-reliability", active_ids)


if __name__ == "__main__":
    unittest.main()
