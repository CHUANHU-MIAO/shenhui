"""M4 统一文件库 / M5 导出单测：分享链接校验、报告结构（不依赖真实文件）。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_m1_test")

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Attachment, FileShare, User  # noqa: E402
from services import file_library_service as svc  # noqa: E402
from utils.export import export_business_report  # noqa: E402

app = create_app()
app.config["WTF_CSRF_ENABLED"] = False
with app.app_context():
    init_db()


class FileLibraryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with app.app_context():
            actor = User.query.filter_by(username="admin").first()
            cls.actor_name = actor.real_name or actor.username
            att = Attachment.query.filter_by(biz_type="test_lib").first()
            if not att:
                att = Attachment(biz_type="test_lib", biz_id=1, original_name="测试文件.pdf",
                                 storage_path="nonexistent.pdf", size=100,
                                 uploader_id=actor.id, uploader_name=actor.username)
                db.session.add(att)
                db.session.commit()
            cls.att_id = att.id

    def tearDown(self):
        with app.app_context():
            FileShare.query.filter_by(attachment_id=self.att_id).delete()
            db.session.commit()

    def test_share_validate(self):
        with app.app_context():
            share = svc.create_share(self.att_id, 72, "1234", self.actor_name)
            self.assertTrue(share.token)
            _, err = svc.validate_share(share.token, "wrong")
            self.assertIn("提取码", err)
            ok, err = svc.validate_share(share.token, "1234")
            self.assertIsNotNone(ok)
            self.assertIsNone(err)

    def test_revoke(self):
        with app.app_context():
            share = svc.create_share(self.att_id, 0, "", self.actor_name)
            svc.revoke_share(share.id, "tester")
            _, err = svc.validate_share(share.token)
            self.assertIn("失效", err)

    def test_export_report_structure(self):
        stream = export_business_report(
            {"合同总数": 1}, [], [], [], "2026-11-30"
        )
        data = stream.getvalue()
        self.assertTrue(data.startswith(b"PK"))  # xlsx 是 zip
        self.assertGreater(len(data), 1000)


if __name__ == "__main__":
    unittest.main()
