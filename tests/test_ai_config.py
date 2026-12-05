"""AI 配置分离单测：OCR Key 与对话 Key 互不干扰（纯函数，不碰数据库）。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))
# discover 按字母序先导入本模块：固定数据目录为 m1_e2e 期望的目录，
# 保证 config 首次 import 时就锁定它，m1_e2e 的 rmtree 才能正确清理。
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_m1_test")

from utils import ai_ocr  # noqa: E402


class AiConfigTest(unittest.TestCase):
    def setUp(self):
        self.values = {
            "ai_enabled": "1",
            "ai_base_url": "https://chat.example.com/v1",
            "ai_api_key": "CHAT-KEY",
            "ai_model": "my-model",
            "ai_ocr_api_key": "OCR-KEY",
            "ai_timeout": "120",
            "ai_max_pages": "5",
            "ai_ocr_purpose": "text_recognition",
        }
        self._orig = ai_ocr.get_setting
        ai_ocr.get_setting = lambda key, default=None: self.values.get(key, default)

    def tearDown(self):
        ai_ocr.get_setting = self._orig

    def test_separate_keys(self):
        chat = ai_ocr.ai_config()
        ocr = ai_ocr.ocr_config()
        self.assertEqual(chat["api_key"], "CHAT-KEY")
        self.assertEqual(ocr["api_key"], "OCR-KEY")
        self.assertEqual(ocr["key_source"], "ocr")
        self.assertEqual(chat["base_url"], "https://chat.example.com/v1")
        self.assertEqual(ocr["url"], ai_ocr.OCR_URL)
        self.assertTrue(ai_ocr.is_configured())

    def test_change_chat_key_keeps_ocr(self):
        self.values["ai_api_key"] = "NEW-CHAT-KEY"
        self.assertEqual(ai_ocr.ai_config()["api_key"], "NEW-CHAT-KEY")
        self.assertEqual(ai_ocr.ocr_config()["api_key"], "OCR-KEY")
        self.assertTrue(ai_ocr.is_configured())

    def test_legacy_fallback(self):
        self.values["ai_ocr_api_key"] = ""
        ocr = ai_ocr.ocr_config()
        self.assertEqual(ocr["api_key"], "CHAT-KEY")
        self.assertEqual(ocr["key_source"], "legacy")

    def test_missing_ocr_key_disables_recognition(self):
        self.values["ai_api_key"] = ""
        self.values["ai_ocr_api_key"] = ""
        self.assertFalse(ai_ocr.is_configured())

    def test_ocr_only_calls_ocr_url(self):
        """ocr_config 返回的 url 必须是 OCR 接口，不是对话接口。"""
        ocr = ai_ocr.ocr_config()
        self.assertEqual(ocr["url"], "https://api.deepseek.com/v1/tools/ocr")
        self.assertNotIn("/chat/completions", ocr["url"])

    def test_assistant_ready_with_chat_key_only(self):
        """助手只依赖对话 API：未开 OCR 识别、未填 OCR Key 也显示就绪。"""
        from services import ai_gateway

        self.values["ai_enabled"] = "0"
        self.values["ai_ocr_api_key"] = ""
        self.assertFalse(ai_ocr.is_configured())
        self.assertTrue(ai_gateway.available())

    def test_assistant_not_ready_without_chat_key(self):
        from services import ai_gateway

        self.values["ai_api_key"] = ""
        self.assertFalse(ai_gateway.available())


if __name__ == "__main__":
    unittest.main()
