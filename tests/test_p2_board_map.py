"""P2-07/08/09：客户看板指标与健康度迁移、智能体导航收敛、地图状态与接口。

独立 PostgreSQL 库 runtime_p2_board_map；无 PG 时 pytest 会报连接错误，
需先启动本地 PostgreSQL 15（见 README）。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_p2_board_map")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import Role, User  # noqa: E402


class P2BoardMapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            role = Role.query.filter_by(name=SUPER_ADMIN).first()
            if role is None:
                role = Role(name=SUPER_ADMIN)
                db.session.add(role)
                db.session.commit()
            admin = User.query.filter_by(username="admin").first()
            if admin is None:
                admin = User(username="admin", password_hash="x", role_id=role.id)
                db.session.add(admin)
            admin.role_id = role.id
            admin.status = "启用"
            admin.must_change_password = False
            cls.admin_id = admin.id
            db.session.commit()
        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    # ------------------------------------------------------------ P2-07 看板
    def test_board_metrics_and_naming(self):
        resp = self.client.get("/crm/board")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        for label in (
            "客户看板", "总览", "趋势", "分布", "转化",
            "客户总量与新增", "板块对比", "阶段分布", "跟进频次",
            "本期释放", "认领转化", "停滞客户",
        ):
            self.assertIn(label, html, f"看板缺少内容：{label}")
        self.assertNotIn("进展看板", html)
        self.assertNotIn("维护看板", html)
        # 健康度规则配置已从看板移除
        self.assertNotIn("health-rules", html)
        self.assertNotIn("health-dimension-row", html)
        self.assertNotIn("健康度规则", html)

    def test_health_rules_moved_into_settings(self):
        resp = self.client.get("/settings/crm")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("健康度规则", html)
        self.assertIn('id="health-rules"', html)
        self.assertIn("health-dimension-row", html)
        self.assertIn("/crm/health/dimensions/save", html)
        self.assertIn("/crm/health/dimensions/add", html)
        self.assertIn("/crm/health/dimensions/delete", html)

    def test_health_save_redirects_to_settings(self):
        # 非法指标 → 服务层 ValueError → flash 错误，但跳转目标应为客户维护设置。
        resp = self.client.post(
            "/crm/health/dimensions/save",
            data={"dimension_id": "none", "label": "x",
                  "metric": "__bad__", "weight": "1"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/settings/crm", resp.headers.get("Location", ""))

    # ------------------------------------------------------------ P2-08 智能体
    def test_assistant_nav_converged(self):
        source = (ROOT / "shenhui_app" / "templates" / "crm_assistant.html").read_text(
            encoding="utf-8")
        self.assertIn("返回客户看板", source)
        self.assertNotIn("公共客户池", source)
        self.assertNotIn("进展看板", source)

    # ------------------------------------------------------------ P2-09 地图
    def test_map_page_status_hooks_and_assets(self):
        resp = self.client.get("/crm/map")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        for token in (
            "crmMapApp", "crmMapStatus", "crmMapDataStatus",
            "crm-map.js", "echarts.min.js", "china.json",
            "客户看板", "返回客户看板",
        ):
            self.assertIn(token, html, f"地图页缺少：{token}")
        self.assertNotIn("进展看板", html)
        for asset in (
            "/static/js/crm-map.js", "/static/js/echarts.min.js",
            "/static/js/china.json",
        ):
            self.assertEqual(self.client.get(asset).status_code, 200, asset)

    def test_map_data_api_format(self):
        resp = self.client.get("/crm/map/data")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("application/json", resp.headers.get("Content-Type", ""))
        data = resp.get_json()
        for key in (
            "ok", "data_status", "scope_label", "filters", "options",
            "summary", "provinces", "cities", "departments", "owners",
            "customers", "customers_total",
        ):
            self.assertIn(key, data, f"接口缺少字段：{key}")
        self.assertIs(data["ok"], True)
        self.assertIsInstance(data["data_status"]["message"], str)
        self.assertEqual(len(data["provinces"]), 34)

    def test_map_empty_data_status(self):
        # 用一个不可能命中的阶段筛选，验证"无数据"时返回明确原因而不是空白地图。
        data = self.client.get("/crm/map/data?stage=__none__").get_json()
        self.assertEqual(data["summary"]["total"], 0)
        status = data["data_status"]
        self.assertIs(status["has_customers"], False)
        self.assertIs(status["has_located"], False)
        self.assertTrue(status["message"])
        self.assertIn("没有客户", status["message"])


if __name__ == "__main__":
    unittest.main()
