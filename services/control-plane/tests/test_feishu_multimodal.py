import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import feishu_multimodal


class FeishuMultimodalTest(unittest.TestCase):
    def test_extract_feishu_doc_refs_dedupes_and_supports_docx_and_wiki(self):
        text = (
            "请参考 PRD: https://myteam.feishu.cn/docx/AbCdEf1234567890 和 "
            "知识库 https://corp.larkoffice.com/wiki/WkToken987654321 "
            "重复链接 https://myteam.feishu.cn/docx/AbCdEf1234567890"
        )
        refs = feishu_multimodal.extract_feishu_doc_refs(text)
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[0]["kind"], "docx")
        self.assertEqual(refs[0]["token"], "AbCdEf1234567890")
        self.assertEqual(refs[1]["kind"], "wiki")
        self.assertEqual(refs[1]["token"], "WkToken987654321")

    def test_load_image_data_urls_and_multimodal_payload_builder(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        fname = "a" * 32 + ".png"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / fname
            p.write_bytes(png_bytes)
            desc = f"报错页面如下：\n![报错截图](/api/product/attachments/{fname})"
            imgs = feishu_multimodal.load_image_data_urls(desc, base_dir=Path(tmp))
            self.assertEqual(len(imgs), 1)
            self.assertEqual(imgs[0]["mime"], "image/png")
            self.assertTrue(imgs[0]["data_url"].startswith("data:image/png;base64,"))
            decoded = base64.b64decode(imgs[0]["data_url"].split(",", 1)[1])
            self.assertEqual(decoded, png_bytes)

            # Plain text when no images
            self.assertEqual(feishu_multimodal.build_multimodal_user_content("hello", None), "hello")
            # Multimodal array when images present
            mm = feishu_multimodal.build_multimodal_user_content("hello", [imgs[0]["data_url"]])
            self.assertIsInstance(mm, list)
            self.assertEqual(mm[0]["type"], "text")
            self.assertEqual(mm[1]["type"], "image_url")
            self.assertEqual(mm[1]["image_url"]["url"], imgs[0]["data_url"])

    def test_fetch_feishu_doc_wiki_and_permission_error_hint(self):
        feishu_multimodal._DOC_CACHE.clear()
        feishu_multimodal._TOKEN_CACHE.clear()
        settings = {"feishu_app_id": "cli_test", "feishu_app_secret": "sec_test"}

        with patch.object(feishu_multimodal, "_get_feishu_tenant_token", return_value=("t-mock", "")):
            with patch.object(
                feishu_multimodal,
                "_feishu_get_json",
                side_effect=[
                    (200, {"code": 0, "data": {"node": {"obj_type": "docx", "obj_token": "docXYZ123456", "title": "需求PRD"}}}),
                    (200, {"code": 0, "data": {"content": "1. 支持按状态筛选\n2. 禁止禁用超级管理员"}}),
                ],
            ):
                doc = feishu_multimodal.fetch_feishu_doc(
                    {"kind": "wiki", "token": "WkNode123456", "url": "https://x.feishu.cn/wiki/WkNode123456"},
                    settings,
                )
                self.assertTrue(doc["ok"])
                self.assertEqual(doc["title"], "需求PRD")
                self.assertIn("禁止禁用超级管理员", doc["content"])

        feishu_multimodal._DOC_CACHE.clear()
        with patch.object(feishu_multimodal, "_get_feishu_tenant_token", return_value=("t-mock", "")):
            with patch.object(
                feishu_multimodal,
                "_feishu_get_json",
                side_effect=[
                    (403, {"code": 99991672, "msg": "permission denied"}),
                    (403, {"code": 99991672, "msg": "permission denied"}),
                ],
            ):
                doc_err = feishu_multimodal.fetch_feishu_doc(
                    {"kind": "docx", "token": "NoPermDoc12345", "url": "https://x.feishu.cn/docx/NoPermDoc12345"},
                    settings,
                )
                self.assertFalse(doc_err["ok"])
                self.assertIn("docx:document:readonly", doc_err["error"])


if __name__ == "__main__":
    unittest.main()
