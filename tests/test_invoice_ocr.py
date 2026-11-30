"""M2 发票 OCR 字段映射单测（纯函数）。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from services import invoice_ocr_service as inv  # noqa: E402


class InvoiceOcrTest(unittest.TestCase):
    def test_fields_normalized(self):
        out = inv._normalize({
            "invoice_no": "  FP-2026-001 ",
            "title": "某某公司",
            "amount": "¥12,345.60",
            "invoice_date": "2026-11-30",
            "seller": "销售方",
            "buyer": "购买方",
            "remark": None,
            "extra": "忽略",
        })
        self.assertEqual(out["invoice_no"], "FP-2026-001")
        self.assertEqual(out["amount"], 12345.60)
        self.assertEqual(out["remark"], "")
        self.assertNotIn("extra", out)
        self.assertEqual(set(out), set(inv.INVOICE_FIELDS))

    def test_amount_invalid_to_zero(self):
        out = inv._normalize({"amount": "壹万元"})
        self.assertEqual(out["amount"], 0.0)

    def test_extract_json_tolerant(self):
        text = '```json\n{"invoice_no":"X1","amount":"100"}\n```'
        out = inv._extract_json(text)
        self.assertEqual(out["invoice_no"], "X1")


if __name__ == "__main__":
    unittest.main()
