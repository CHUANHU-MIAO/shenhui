"""智能助手手动保存会话 / 续聊上下文 / Markdown 导出（2026-12-18）。

独立库 runtime_ai_chat_history。钉住的行为：
1. 默认聊天不写会话/消息表（只在内存中）；
2. 显式保存才创建会话与消息，左侧「历史会话」列出；
3. 已保存会话续聊时，服务端从数据库取该会话消息注入模型上下文，忽略前端伪造历史；
4. 会话仅本人可见：他人查看 / 续聊 / 导出 / 删除一律 404，且不产生写入；
5. 删除是逻辑删除（is_deleted=True）；
6. 未保存对话也能导出 Markdown，导出不产生保存副作用。
"""
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_ai_chat_history")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (AiChatMessage, AiChatSession, Dept, Role,  # noqa: E402
                    RolePermission, User)
from services import ai_chat_history_service as history  # noqa: E402

U_GM1 = "ai_hist_gm1"
U_GM2 = "ai_hist_gm2"
_APP = None
_CTX = None
_IDS = {}


def setUpModule():
    global _APP, _CTX
    _APP = create_app()
    _APP.config["WTF_CSRF_ENABLED"] = False
    _APP.config["TESTING"] = True
    _CTX = _APP.app_context()
    _CTX.push()
    try:
        init_db()
        dept = Dept.query.filter_by(name="AI历史会话测试部").first()
        if dept is None:
            dept = Dept(name="AI历史会话测试部", dept_type="sales", sort=89)
            db.session.add(dept)
            db.session.commit()
        role = Role.query.filter_by(name="总经理").first()
        if role is None:
            role = Role(name="总经理")
            db.session.add(role)
            db.session.commit()
        row = RolePermission.query.filter_by(
            role_id=role.id, module="assistant", action="view").first()
        if row is None:
            row = RolePermission(role_id=role.id, module="assistant", action="view")
            db.session.add(row)
        row.allowed = True
        db.session.commit()
        for key, username, real_name in (
                ("gm1", U_GM1, "AI历史测试经理甲"),
                ("gm2", U_GM2, "AI历史测试经理乙")):
            user = User.query.filter_by(username=username).first()
            if user is None:
                user = User(username=username, real_name=real_name,
                            password_hash="x", status="启用",
                            must_change_password=False)
                db.session.add(user)
            user.real_name = real_name
            user.dept_id = dept.id
            user.role_id = role.id
            user.status = "启用"
            user.must_change_password = False
            db.session.commit()
            _IDS[key] = user.id
        AiChatMessage.query.delete()
        AiChatSession.query.delete()
        db.session.commit()
    except Exception:
        db.session.remove()
        _CTX.pop()
        raise


def tearDownModule():
    db.session.remove()
    _CTX.pop()


class AiChatHistoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _APP

    def setUp(self):
        db.session.rollback()
        AiChatMessage.query.delete()
        AiChatSession.query.delete()
        db.session.commit()

    def client(self, key):
        from flask import g
        g.pop("_login_user", None)
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(_IDS[key])
            sess["_fresh"] = True
        return c

    def _save(self, client, messages=None):
        if messages is None:
            messages = [
                {"role": "user", "content": "我名下有哪些客户？"},
                {"role": "assistant", "content": "你名下有 3 个客户。"},
            ]
        return client.post("/crm/assistant/sessions",
                           data=json.dumps({"messages": messages}),
                           content_type="application/json")

    def test_01_default_chat_is_ephemeral(self):
        gm1 = self.client("gm1")
        with patch("services.crm_agent_service.chat", return_value="临时回复") as chat:
            resp = gm1.post("/crm/assistant/message", data={
                "message": "不保存的问题",
                "history": json.dumps([{"role": "user", "content": "上一轮"},
                                       {"role": "assistant", "content": "上一答"}]),
            })
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["reply"], "临时回复")
        self.assertIsNone(data["session_id"])
        self.assertEqual(AiChatSession.query.count(), 0)
        self.assertEqual(AiChatMessage.query.count(), 0)
        # 临时对话仍把浏览器传来的历史交给模型
        passed_history = chat.call_args.kwargs.get("history")
        self.assertEqual(passed_history[0]["content"], "上一轮")

    def test_02_save_continue_context_isolation_export_delete(self):
        gm1 = self.client("gm1")
        resp = self._save(gm1)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        sid = data["session"]["id"]
        self.assertEqual(data["session"]["title"], "我名下有哪些客户？")
        self.assertEqual(len(data["session"]["messages"]), 2)

        # 历史会话出现在左侧；打开该会话能拿到保存的全部消息
        with patch("services.ai_gateway.available", return_value=True):
            page = gm1.get("/crm/assistant")
        html = page.get_data(as_text=True)
        self.assertIn("历史会话", html)
        self.assertIn("我名下有哪些客户？", html)
        self.assertIn("保存对话", html)
        self.assertIn("导出 .md", html)
        with patch("services.ai_gateway.available", return_value=True):
            loaded = gm1.get(f"/crm/assistant?session={sid}")
        self.assertEqual(loaded.status_code, 200)
        loaded_html = loaded.get_data(as_text=True)
        embedded = re.search(r"var initialSession = (\{.*?\});\n", loaded_html, re.S)
        self.assertIsNotNone(embedded)
        boot = json.loads(embedded.group(1))
        self.assertEqual(boot["id"], sid)
        self.assertEqual([m["content"] for m in boot["messages"]],
                         ["我名下有哪些客户？", "你名下有 3 个客户。"])
        self.assertIn("ah-item active", loaded_html)

        # 他人访问 / 续聊 / 导出 / 删除：全部 404，数据不变
        gm2 = self.client("gm2")
        self.assertEqual(gm2.get(f"/crm/assistant?session={sid}").status_code, 404)
        resp = gm2.post("/crm/assistant/message", data={
            "message": "越权续聊", "session_id": str(sid)})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(AiChatMessage.query.filter_by(session_id=sid).count(), 2)
        resp = gm2.post("/crm/assistant/export.md",
                        data=json.dumps({"session_id": sid}),
                        content_type="application/json")
        self.assertEqual(resp.status_code, 404)
        resp = gm2.post(f"/crm/assistant/sessions/{sid}/delete")
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(db.session.get(AiChatSession, sid).is_deleted)

        # 续聊：服务端从数据库取上下文，忽略前端伪造 history
        gm1 = self.client("gm1")
        seen = {}

        def fake_chat(message, history=None, meta=None):
            seen["message"] = message
            seen["history"] = list(history or [])
            return "续聊回复"

        with patch("services.crm_agent_service.chat", side_effect=fake_chat):
            resp = gm1.post("/crm/assistant/message", data={
                "message": "帮我列一下这 3 个客户",
                "session_id": str(sid),
                "history": json.dumps([{"role": "user", "content": "伪造历史"}]),
            })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["reply"], "续聊回复")
        self.assertEqual(seen["message"], "帮我列一下这 3 个客户")
        self.assertEqual(
            [m["content"] for m in seen["history"]],
            ["我名下有哪些客户？", "你名下有 3 个客户。"])
        self.assertNotIn("伪造历史", [m["content"] for m in seen["history"]])
        rows = (AiChatMessage.query.filter_by(session_id=sid)
                .order_by(AiChatMessage.id).all())
        self.assertEqual(len(rows), 4)
        self.assertEqual([r.role for r in rows[-2:]], ["user", "assistant"])
        self.assertEqual(rows[-1].content, "续聊回复")

        # 导出已保存会话：服务端用库内完整消息生成 .md
        resp = gm1.post("/crm/assistant/export.md",
                        data=json.dumps({"session_id": sid}),
                        content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/markdown", resp.headers.get("Content-Type", ""))
        self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
        self.assertTrue(resp.headers.get("Content-Disposition", "").endswith('.md"'))
        md = resp.get_data(as_text=True)
        for text in ("# 我名下有哪些客户？", "## 用户", "## 智能助手",
                     "你名下有 3 个客户。", "帮我列一下这 3 个客户",
                     "续聊回复", "导出时间", "消息数：4"):
            self.assertIn(text, md)

        # 逻辑删除
        resp = gm1.post(f"/crm/assistant/sessions/{sid}/delete", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        row = db.session.get(AiChatSession, sid)
        self.assertTrue(row.is_deleted)
        self.assertEqual(AiChatMessage.query.filter_by(session_id=sid).count(), 4)
        self.assertEqual(gm1.get(f"/crm/assistant?session={sid}").status_code, 404)

    def test_03_save_validation_and_unsaved_export(self):
        gm1 = self.client("gm1")
        resp = self._save(gm1, [])
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])
        resp = self._save(gm1, [{"role": "assistant", "content": "只有回复"}])
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(AiChatSession.query.count(), 0)

        payload = [
            {"role": "user", "content": "未保存的问题",
             "created_at": "2026-12-18 09:00:00"},
            {"role": "assistant", "content": "未保存的回答",
             "created_at": "2026-12-18 09:00:05"},
        ]
        resp = gm1.post("/crm/assistant/export.md",
                        data=json.dumps({"messages": payload}),
                        content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        md = resp.get_data(as_text=True)
        self.assertIn("# 未保存的问题", md)
        self.assertIn("未保存的问题", md)
        self.assertIn("未保存的回答", md)
        self.assertIn("消息数：2", md)
        self.assertIn("2026-12-18 09:00:05", md)
        # 导出不能产生保存副作用
        self.assertEqual(AiChatSession.query.count(), 0)
        self.assertEqual(AiChatMessage.query.count(), 0)

        resp = gm1.post("/crm/assistant/export.md",
                        data=json.dumps({"messages": []}),
                        content_type="application/json")
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
