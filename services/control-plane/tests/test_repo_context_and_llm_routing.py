import unittest

from app import repo_context, requirement_engine


class RepoContextAndLlmRoutingTest(unittest.TestCase):
    def test_static_asset_filter_handles_large_svg_small_svg_and_mentioned_svg(self):
        big_svg = "<svg>" + ("x" * 12000) + "</svg>"
        small_svg = "<svg><path d='M0 0'/></svg>"
        files = {
            "src/assets/svg/front-page.svg": big_svg,
            "src/assets/svg/logo.svg": big_svg,
            "src/assets/svg/icon-tiny.svg": small_svg,
            "pnpm-lock.yaml": "lockfileVersion: 6.0\n" * 500,
            "src/assets/bg.png": "\x89PNG\r\n\x1a\n\x00\x00",
            "src/views/login/index.vue": "<template><div>Login</div></template>",
        }
        kept, omitted = repo_context.filter_prompt_files(
            files,
            hint_text="把 logo.svg 的颜色改成跟随主题色",
        )
        self.assertIn("src/views/login/index.vue", kept)
        self.assertIn("src/assets/svg/icon-tiny.svg", kept)
        self.assertIn("src/assets/svg/logo.svg", kept)  # explicitly mentioned!
        self.assertNotIn("src/assets/svg/front-page.svg", kept)
        self.assertIn("src/assets/svg/front-page.svg", omitted)
        self.assertIn("pnpm-lock.yaml", omitted)
        self.assertIn("src/assets/bg.png", omitted)

    def test_repo_map_extracts_python_routes_and_vue_js_symbols(self):
        files = {
            "app/api/v1/users/users.py": (
                "from fastapi import APIRouter\n"
                "router = APIRouter()\n"
                "@router.get('/list')\n"
                "async def list_user(page: int = 1):\n"
                "    return []\n"
            ),
            "src/api/index.js": (
                "export default {\n"
                "  getUserList: (params = {}) => request.get('/user/list', { params }),\n"
                "  updateUser: (data = {}) => request.post('/user/update', data),\n"
                "}\n"
            ),
            "src/layout/components/header/index.vue": (
                "<template><ThemeMode /><UserAvatar /></template>\n"
                "<script setup>\n"
                "const toggleTheme = () => {}\n"
                "</script>\n"
            ),
        }
        rmap = repo_context.build_repo_map(files, max_chars=4000)
        self.assertIn("[GET /list] async def list_user(page)", rmap)
        self.assertIn("api.getUserList()", rmap)
        self.assertIn("const toggleTheme", rmap)
        self.assertIn("ThemeMode", rmap)

    def test_planner_snippets_prioritize_theme_and_header_files(self):
        files = {
            "src/views/system/auditlog/index.vue": "<template>Audit</template>",
            "src/views/system/dept/index.vue": "<template>Dept</template>",
            "src/layout/components/header/index.vue": "<template><ThemeMode /></template>",
            "settings/theme.json": '{"primaryColor": "#4691ff"}',
            "src/components/common/AppProvider.vue": "<template><n-config-provider /></template>",
            "tests/test_vfa_front_baseline.py": "import unittest",
        }
        snips = repo_context.select_planner_snippets(
            files,
            hint_text="主色调可配置并在右上角增加切换按钮（#4691ff/红色）",
            max_files=3,
        )
        self.assertIn("settings/theme.json", snips)
        self.assertIn("src/layout/components/header/index.vue", snips)
        self.assertNotIn("tests/test_vfa_front_baseline.py", snips)

    def test_bounded_coder_selection_respects_must_include_and_budget(self):
        files = {
            "settings/theme.json": '{"primaryColor":"#4691ff"}',
            "src/a.vue": "a" * 5000,
            "src/b.vue": "b" * 5000,
            "src/c.vue": "c" * 5000,
        }
        selected, map_only = repo_context.build_bounded_coder_selection(
            files,
            scout_paths=["src/a.vue", "src/b.vue"],
            must_include_paths=["settings/theme.json"],
            hint_text="theme",
            max_chars=6000,
        )
        self.assertIn("settings/theme.json", selected)
        self.assertIn("src/a.vue", selected)
        self.assertIn("src/b.vue", map_only)
        self.assertIn("src/c.vue", map_only)

    def test_resolve_llm_target_fast_tier_inheritance_and_fallback(self):
        base_settings = {
            "model_base_url": "https://api.deepseek.com/v1",
            "model_name": "deepseek-reasoner",
            "model_api_key": "sk-primary",
            "model_reasoning_effort": "medium",
            "fast_model_name": "",
            "fast_model_base_url": "",
            "fast_model_api_key": "",
            "fast_model_reasoning_effort": "low",
        }
        # Blank fast_model_name -> falls back transparently to primary
        b, m, k, e, tier = requirement_engine._resolve_llm_target(base_settings, model_tier="fast")
        self.assertEqual((b, m, k, tier), ("https://api.deepseek.com/v1", "deepseek-reasoner", "sk-primary", "primary"))

        # Set only fast_model_name -> inherits primary base_url & api_key
        s2 = dict(base_settings, fast_model_name="deepseek-flash")
        b, m, k, e, tier = requirement_engine._resolve_llm_target(s2, model_tier="fast")
        self.assertEqual((b, m, k, e, tier), ("https://api.deepseek.com/v1", "deepseek-flash", "sk-primary", "low", "fast"))

        # Primary tier still uses primary even when fast is configured
        b, m, k, e, tier = requirement_engine._resolve_llm_target(s2, model_tier="primary")
        self.assertEqual((m, tier), ("deepseek-reasoner", "primary"))

    def test_extract_usage_tokens_supports_deepseek_and_openai_cache_fields(self):
        self.assertEqual(
            requirement_engine._extract_usage_tokens(
                {"prompt_tokens": 10000, "completion_tokens": 800, "prompt_cache_hit_tokens": 7500}
            ),
            (10000, 800, 7500),
        )
        self.assertEqual(
            requirement_engine._extract_usage_tokens(
                {"prompt_tokens": 4000, "completion_tokens": 300, "prompt_tokens_details": {"cached_tokens": 2000}}
            ),
            (4000, 300, 2000),
        )
        self.assertIsNone(requirement_engine._extract_usage_tokens(None))


if __name__ == "__main__":
    unittest.main()
