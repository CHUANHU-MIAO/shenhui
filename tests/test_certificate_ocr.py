"""证书/专利 OCR 领域规则与字段映射单测（纯函数）。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain import expiry as expiry_rules  # noqa: E402
from services import certificate_ocr_service as cert  # noqa: E402


class EligibleTest(unittest.TestCase):
    def test_certificate_and_patent_eligible(self):
        self.assertTrue(expiry_rules.is_ocr_eligible("专利证书", "发明专利证书"))
        self.assertTrue(expiry_rules.is_ocr_eligible("企业资质", "ISO9001认证证书"))
        self.assertTrue(expiry_rules.is_ocr_eligible("其他", "商标注册证"))
        self.assertTrue(expiry_rules.is_ocr_eligible("营业执照", ""))

    def test_other_types_not_eligible(self):
        self.assertFalse(expiry_rules.is_ocr_eligible("合同档案", "采购合同扫描件"))
        self.assertFalse(expiry_rules.is_ocr_eligible("普通文件", "会议纪要"))
        self.assertFalse(expiry_rules.is_ocr_eligible("", ""))


class NormalizeTest(unittest.TestCase):
    def test_fields_normalized(self):
        out = cert._normalize({
            "name": " 发明专利证书 ",
            "cert_no": "ZL20261001",
            "holder": "某某公司",
            "issue_date": "2026-01-01",
            "expiry_date": None,
            "remark": "",
            "unknown": "忽略",
        })
        self.assertEqual(out["name"], "发明专利证书")
        self.assertEqual(out["cert_no"], "ZL20261001")
        self.assertEqual(out["expiry_date"], "")
        self.assertNotIn("unknown", out)
        self.assertEqual(set(out), set(cert.CERT_FIELDS))

    def test_extract_json_tolerant(self):
        text = '说明：\n```json\n{"name":"证书","cert_no":"X1"}\n```'
        out = cert._extract_json(text)
        self.assertEqual(out["cert_no"], "X1")


if __name__ == "__main__":
    unittest.main()
