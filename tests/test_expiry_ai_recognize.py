"""时效档案 AI 识别入口：列表页按钮与新建模式核对页。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_expiry_ai_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402


class ExpiryAiRecognizeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            db.session.commit()
            cls.admin_id = admin.id
        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    def test_list_has_ai_button(self):
        """时效列表要有与合同台账一致的 AI 识别入口。"""
        html = self.client.get("/expiry").get_data(as_text=True)
        self.assertIn("AI 识别文件", html)
        self.assertIn("/expiry/ai-recognize", html)

    def test_new_page_renders_form(self):
        """列表页入口进入新建模式：可选类别，启动地址不带档案 id。"""
        ready = ({"enabled": True, "api_key": "CHAT"}, {"api_key": "OCR"})
        with patch("blueprints.expiry.ai_ocr_configs", return_value=ready):
            resp = self.client.get("/expiry/ai-recognize")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("AI 识别时效文件", html)
        self.assertIn('name="category"', html)
        self.assertIn('data-start-url="/expiry/ai-recognize/start"', html)

    def test_apply_creates_new_item(self):
        """新建模式确认后生成一条时效档案，字段来自人工核对结果。"""
        from models import ExpiryItem
        from utils import ai_jobs

        with self.app.app_context():
            job_id = ai_jobs.create(
                user_id=self.admin_id, user_name="admin", cid=None, aid=None,
                temp_path=None, source_path="/tmp/test-cert.pdf", filename="test-cert.pdf",
                mime="application/pdf", preview_kind="pdf", biz_no="",
            )
            ai_jobs.update(job_id, stage="done", progress=100, fields={}, raw="")
        try:
            resp = self.client.post(f"/expiry/ocr/apply/{job_id}", data={
                "name": "测试专利证书", "category": "专利", "cert_no": "ZL-AI-TEST",
                "holder": "测试公司", "issuer": "国家知识产权局",
                "issue_date": "2026-01-01", "expiry_date": "2036-01-01",
                "remark": "AI 核对建档",
            })
            self.assertEqual(resp.status_code, 302)
            with self.app.app_context():
                item = ExpiryItem.query.filter_by(cert_no="ZL-AI-TEST").first()
                self.assertIsNotNone(item, "应生成新档案")
                self.assertEqual(item.name, "测试专利证书")
                self.assertEqual(item.category, "专利")
                self.assertEqual(item.status, "有效")
                self.assertEqual(item.owner_id, self.admin_id)
                self.assertTrue(item.item_no.startswith("T-"))
                iid = item.id
        finally:
            with self.app.app_context():
                obj = ExpiryItem.query.filter_by(cert_no="ZL-AI-TEST").first()
                if obj:
                    db.session.delete(obj)
                    db.session.commit()

    def test_existing_page_still_targets_item(self):
        """详情页进入的回填模式仍然绑定该档案，不受新建入口影响。"""
        from models import ExpiryItem

        with self.app.app_context():
            item = ExpiryItem.query.filter_by(item_no="T-AI-OCR-TEST").first()
            if item is None:
                item = ExpiryItem(
                    item_no="T-AI-OCR-TEST", name="测试证书", category="证书",
                    status="有效", owner_id=self.admin_id,
                )
                db.session.add(item)
                db.session.commit()
            iid = item.id
        try:
            ready = ({"enabled": True, "api_key": "CHAT"}, {"api_key": "OCR"})
            with patch("blueprints.expiry.ai_ocr_configs", return_value=ready):
                resp = self.client.get(f"/expiry/{iid}/ocr")
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn(f'data-start-url="/expiry/{iid}/ocr/start"', html)
            self.assertNotIn('name="category"', html)
        finally:
            with self.app.app_context():
                obj = db.session.get(ExpiryItem, iid)
                if obj:
                    db.session.delete(obj)
                    db.session.commit()


if __name__ == "__main__":
    unittest.main()
