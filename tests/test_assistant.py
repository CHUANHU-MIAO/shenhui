"""M9 AI 助手：工具注册与只读约束单测（不调用外部 API）。"""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))
os.environ["SHENHUI_DATA_DIR"] = str(ROOT / "runtime_m1_test")

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402
from services import ai_gateway, assistant_service  # noqa: E402


class AssistantTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 惰性建 app：模块加载时不连库，避免 m1_e2e 的 rmtree 撞上占用连接
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            u = User.query.filter_by(username="admin").first()
            u.must_change_password = False
            db.session.commit()
            cls.admin_id = u.id

    def setUp(self):
        app = self.app
        self.client = app.test_client()
        with self.client.session_transaction() as s:
            s["_user_id"] = str(self.admin_id)
            s["_fresh"] = True
        # 进入请求上下文并注入登录态，让 current_user 工具查询可用
        from flask import session
        self.ctx = app.test_request_context("/assistant")
        self.ctx.push()
        session["_user_id"] = str(self.admin_id)
        session["_fresh"] = True

    def tearDown(self):
        self.ctx.pop()

    def test_tools_registered(self):
        assistant_service._register_tools()
        specs = ai_gateway.tool_specs()
        names = [s["function"]["name"] for s in specs]
        self.assertIn("query_contracts", names)
        self.assertIn("query_expiring", names)
        self.assertIn("query_receivables", names)
        # 全部是 query_* 只读工具，没有任何写操作
        self.assertTrue(all(n.startswith("query_") for n in names))

    def test_query_contracts_readonly(self):
        assistant_service._register_tools()
        result = ai_gateway.invoke_tool("query_contracts", {"q": "", "status": ""})
        self.assertIn("count", result)
        self.assertIn("items", result)
        self.assertIsInstance(result["items"], list)

    def test_query_expiring_window(self):
        assistant_service._register_tools()
        result = ai_gateway.invoke_tool("query_expiring", {"days": 7})
        self.assertIn("未来 7 天", result["window"])
        self.assertIn("contracts", result)
        self.assertIn("expiry_files", result)

    def test_system_prompt_forbids_writes(self):
        prompt = assistant_service.SYSTEM_PROMPT
        self.assertIn("绝不编造", prompt)
        self.assertIn("写库", prompt)


if __name__ == "__main__":
    unittest.main()
