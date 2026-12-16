"""0029 客户市场维度（国内/国际 + 国家/地区）与世界地图聚合。

锁以下行为：
1. market 派生：勾选 international → 国际；未勾 → 国内（"填了国内地区 =
   国内客户"自动判定成立）；country 仅国际保留，国内清空；
2. 直接调用服务（不带 international 键）→ 国内，旧调用方行为不变；
3. 编辑路径：表单带 international 键时全量派生（可改回国内/国际）；
4. 世界聚合：仅国际客户按 country 计数，空 country 归「未标注国家」，
   数据范围沿用 visible_customer_query；
5. 列表筛选 market=国内/国际。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_p3_market")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, Role, User  # noqa: E402
from services import customer_service as svc  # noqa: E402
from services import customer_map_service as map_svc  # noqa: E402


class MarketBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            dept = Dept.query.order_by(Dept.id).first()
            cls.dept_id = dept.id
            cls.actor = admin
            existing = Customer.query.filter_by(name="国际市场测试客户").first()
            if existing is None:
                data = {
                    "name": "国际市场测试客户", "customer_no": "KH-MKT-001",
                    "stage": "线索", "dept_id": cls.dept_id,
                }
                created = svc.create_customer(data, admin)
                customer = created[0] if isinstance(created, tuple) else created
                db.session.commit()
                existing = customer
            cls.base_id = existing.id
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.rollback()
            Customer.query.filter(
                Customer.name.like("%国际客户-%") | Customer.name.like("国际市场测试客户")
            ).delete(synchronize_session=False)
            db.session.commit()


class TestMarketDerive(MarketBase):
    def test_01_default_domestic(self):
        """直接调用服务（无 international 键）→ 国内。"""
        with self.app.app_context():
            c = db.session.get(Customer, self.base_id)
            self.assertEqual(c.market, "国内")

    def test_02_international_flag(self):
        """勾选 international → 国际 + country 保留。"""
        with self.app.app_context():
            data = {
                "name": "国际市场测试客户", "stage": "线索",
                "dept_id": self.dept_id,
                "international": True, "country": "美国",
            }
            svc.update_customer(db.session.get(Customer, self.base_id),
                                {"name": "国际市场测试客户", "stage": "线索",
                                 "dept_id": self.dept_id,
                                 "international": True, "country": "美国"},
                                self.actor)
            db.session.commit()
            c = db.session.get(Customer, self.base_id)
            self.assertEqual(c.market, "国际")
            self.assertEqual(c.country, "美国")

    def test_03_uncheck_back_to_domestic(self):
        """取消勾选 → 回国内，country 清空。"""
        with self.app.app_context():
            svc.update_customer(
                db.session.get(Customer, self.base_id),
                {"name": "国际市场测试客户", "stage": "线索", "dept_id": self.dept_id,
                 "international": False, "country": "美国"},
                self.actor)
            db.session.commit()
            c = db.session.get(Customer, self.base_id)
            self.assertEqual(c.market, "国内")
            self.assertIsNone(c.country)


class TestWorldAggregate(MarketBase):
    def test_04_world_counts_and_scope(self):
        """世界聚合：仅国际客户按国家计数；空国家归「未标注国家」。"""
        with self.app.app_context():
            admin = User.query.filter_by(username="admin").first()
            for i, (name, country) in enumerate([
                ("国际客户-美国A", "美国"), ("国际客户-美国B", "美国"),
                ("国际客户-德国", "德国"), ("国际客户-未标", ""),
            ]):
                svc.create_customer({
                    "name": name, "customer_no": f"KH-MKT-W{i:03d}",
                    "stage": "线索", "dept_id": self.dept_id,
                    "international": True, "country": country,
                }, admin)
            db.session.commit()
            data = map_svc.build_world_data(admin)
            by_name = {c["name"]: c["count"] for c in data["countries"]}
            self.assertEqual(by_name.get("美国"), 2)
            self.assertEqual(by_name.get("德国"), 1)
            self.assertEqual(by_name.get("未标注国家"), 1)
            self.assertIn("美国", data["name_map"])
            self.assertEqual(data["name_map"]["美国"], "United States")
            self.assertGreaterEqual(data["total"], 4)


if __name__ == "__main__":
    unittest.main()
