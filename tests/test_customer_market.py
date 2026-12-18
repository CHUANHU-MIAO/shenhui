"""国别/地区联动与世界地图聚合（2026-12-18 口径）。

锁以下行为：
1. 取消国际客户勾选：market 由 country 派生（中国→国内，其它→国际）；
2. 老调用方只传 international 仍兼容；不传 country/international 的旧 direct-call
   更新不改 market/country；
3. country 别名/英文名/正式译名归一成中文短名（USA→美国、俄罗斯联邦→俄罗斯）；
4. 境外地区必须属于所选国别（美国 + 河北省拒绝），城市级可规范成「州 · 城市」；
   中国客户地区保持省/市/区县口径；
5. 世界地图聚合：每国气泡坐标/数量，选中某国返回地区分布与该国客户明细，
   未标注国家可查看；数据范围沿用可见客户范围。
"""
import json
import re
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
from models import Customer, Dept, User, set_setting  # noqa: E402
from services import country_service  # noqa: E402
from services import customer_map_service as map_svc  # noqa: E402
from services import customer_service as svc  # noqa: E402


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
            cls.actor_id = admin.id
            set_setting("crm_sales_depts", "")
            db.session.commit()
            cls._wipe()

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            cls._wipe()

    @classmethod
    def _wipe(cls):
        db.session.rollback()
        Customer.query.filter(
            Customer.customer_no.like("KH-MKT18-%") |
            Customer.name.like("MKT18-%")
        ).delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._wipe()

    def client(self):
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.actor_id)
            sess["_fresh"] = True
        return c

    def make(self, no, name, **kwargs):
        with self.app.app_context():
            admin = db.session.get(User, self.actor_id)
            data = {"name": name, "customer_no": f"KH-MKT18-{no}",
                    "stage": "线索", "dept_id": self.dept_id}
            data.update(kwargs)
            result = svc.create_customer(data, admin)
            customer = result[0] if isinstance(result, tuple) else result
            db.session.commit()
            return customer.id


class TestMarketDerive(MarketBase):
    def test_01_default_domestic_and_form_ui(self):
        cid = self.make("001", "MKT18-默认国内")
        with self.app.app_context():
            c = db.session.get(Customer, cid)
            self.assertEqual(c.market, "国内")
            self.assertIsNone(c.country)

        body = self.client().get("/customers/new").get_data(as_text=True)
        self.assertIn('name="country"', body)
        self.assertIn('value="中国"', body)
        self.assertIn("data-country-picker", body)
        self.assertIn('data-country-source="#countryInput"', body)
        self.assertNotIn("登记为国际客户", body)
        self.assertNotIn('name="international"', body)

    def test_02_country_derives_market_and_aliases(self):
        cid = self.make("002", "MKT18-美国客户", country="USA", region="Los Angeles")
        with self.app.app_context():
            c = db.session.get(Customer, cid)
            self.assertEqual(c.market, "国际")
            self.assertEqual(c.country, "美国")
            self.assertEqual(c.region, "加利福尼亚州 · Los Angeles")

        cid2 = self.make("003", "MKT18-中国客户", country="中国", region="河北省")
        with self.app.app_context():
            c2 = db.session.get(Customer, cid2)
            self.assertEqual(c2.market, "国内")
            self.assertEqual(c2.country, "中国")
            self.assertEqual(c2.region, "河北省")

        cid3 = self.make("004", "MKT18-旧勾选兼容", international=True, country="俄罗斯联邦")
        with self.app.app_context():
            c3 = db.session.get(Customer, cid3)
            self.assertEqual(c3.market, "国际")
            self.assertEqual(c3.country, "俄罗斯")

    def test_03_cross_country_region_rejected(self):
        with self.app.app_context():
            admin = db.session.get(User, self.actor_id)
            with self.assertRaises(svc.ValidationError) as ctx:
                svc.create_customer({
                    "name": "MKT18-错误美国河北", "customer_no": "KH-MKT18-BAD1",
                    "stage": "线索", "dept_id": self.dept_id,
                    "country": "美国", "region": "河北省",
                }, admin)
            self.assertIn("不属于所选国别", ctx.exception.message)
            db.session.rollback()
            self.assertIsNone(Customer.query.filter_by(
                customer_no="KH-MKT18-BAD1").first())

            with self.assertRaises(svc.ValidationError):
                svc.create_customer({
                    "name": "MKT18-错误中国加州", "customer_no": "KH-MKT18-BAD2",
                    "stage": "线索", "dept_id": self.dept_id,
                    "country": "中国", "region": "加利福尼亚州 · Los Angeles",
                }, admin)
            db.session.rollback()

            with self.assertRaises(svc.ValidationError) as ctx2:
                svc.create_customer({
                    "name": "MKT18-未知国别", "customer_no": "KH-MKT18-BAD3",
                    "stage": "线索", "dept_id": self.dept_id,
                    "country": "不存在的国家", "region": "",
                }, admin)
            self.assertIn("无法识别", ctx2.exception.message)
            db.session.rollback()

    def test_04_legacy_direct_call_without_country_compatible(self):
        cid = self.make("005", "MKT18-旧调用国内", region="新地区")
        with self.app.app_context():
            c = db.session.get(Customer, cid)
            self.assertEqual(c.market, "国内")
            self.assertIsNone(c.country)
            admin = db.session.get(User, self.actor_id)
            # 旧调用方只改地区、不带 country：不因历史自由文本阻断
            svc.update_customer(c, {"name": c.name, "region": "另一个旧地区"}, admin)
            db.session.commit()
            self.assertEqual(db.session.get(Customer, cid).region, "另一个旧地区")

    def test_05_update_country_and_region(self):
        cid = self.make("006", "MKT18-改国别", country="中国", region="河北省")
        with self.app.app_context():
            admin = db.session.get(User, self.actor_id)
            c = db.session.get(Customer, cid)
            svc.update_customer(c, {"name": c.name, "country": "美国",
                                    "region": "Los Angeles"}, admin)
            db.session.commit()
            c = db.session.get(Customer, cid)
            self.assertEqual(c.market, "国际")
            self.assertEqual(c.country, "美国")
            self.assertEqual(c.region, "加利福尼亚州 · Los Angeles")

            with self.assertRaises(svc.ValidationError):
                svc.update_customer(c, {"name": c.name, "country": "美国",
                                        "region": "河北省"}, admin)
            db.session.rollback()
            self.assertEqual(db.session.get(Customer, cid).region,
                             "加利福尼亚州 · Los Angeles")


class TestWorldAggregate(MarketBase):
    def test_06_world_countries_regions_customers(self):
        us_la = self.make("W01", "MKT18-美国LA", country="美国",
                          region="Los Angeles", stage="意向")
        us_tx = self.make("W02", "MKT18-美国西雅图", country="美国",
                          region="华盛顿 · Seattle", stage="线索")
        de = self.make("W03", "MKT18-德国", country="德国", region="Bavaria")
        unlabeled = self.make("W04", "MKT18-未标国", international=True)
        self.make("W05", "MKT18-国内", country="中国", region="北京市")
        # 重名城市只写城市名有歧义时不乱归州；候选里能看到多个州的同名城市
        self.assertIsNone(country_service.canonical_region("美国", "Houston"))
        houston = country_service.search_regions("美国", "Houston", 20)
        self.assertGreaterEqual(len({r["path"] for r in houston}), 2)

        with self.app.app_context():
            admin = db.session.get(User, self.actor_id)
            data = map_svc.build_world_data(admin)
            by_name = {c["name"]: c for c in data["countries"]}
            self.assertEqual(by_name["美国"]["count"], 2)
            self.assertEqual(by_name["德国"]["count"], 1)
            self.assertEqual(by_name["未标注国家"]["count"], 1)
            self.assertTrue(by_name["美国"]["has_map"])
            self.assertAlmostEqual(by_name["美国"]["lat"], 38.0, places=1)
            self.assertFalse(by_name["未标注国家"]["has_map"])
            self.assertNotIn("中国", by_name)  # 国内客户不进世界地图
            self.assertEqual(data["total"], 4)
            self.assertEqual(data["summary"]["countries"], 2)
            self.assertEqual(data["summary"]["unlabeled"], 1)
            self.assertGreaterEqual(data["summary"]["regions"], 3)
            self.assertEqual(data["selected_country"], "")
            self.assertEqual(data["customers"], [])

            us = map_svc.build_world_data(admin, country="美国")
            self.assertEqual(us["selected_country"], "美国")
            regions = {r["name"]: r["count"] for r in us["regions"]}
            self.assertEqual(regions.get("加利福尼亚州 · Los Angeles"), 1)
            self.assertEqual(regions.get("华盛顿 · Seattle"), 1)
            self.assertEqual(us["customers_total"], 2)
            self.assertEqual({c["name"] for c in us["customers"]},
                             {"MKT18-美国LA", "MKT18-美国西雅图"})

            only_intent = map_svc.build_world_data(admin, country="美国", stage="意向")
            self.assertEqual([c["name"] for c in only_intent["customers"]],
                             ["MKT18-美国LA"])

            un = map_svc.build_world_data(admin, country="未标注国家")
            self.assertEqual(un["customers_total"], 1)
            self.assertEqual(un["regions"], [{"name": "未填写地区", "count": 1}])
            self.assertEqual(un["customers"][0]["name"], "MKT18-未标国")

    def test_07_http_form_validation_and_world_page(self):
        client = self.client()
        # 美国 + 河北：服务端拒绝，返回表单并提示，不落库
        resp = client.post("/customers/new", data={
            "name": "MKT18-页面错误客户", "type": "企业",
            "country": "美国", "region": "河北省",
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn("不属于所选国别", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(Customer.query.filter_by(name="MKT18-页面错误客户").first())

        # 合法美国城市：保存为国际 + 规范化地区
        resp = client.post("/customers/new", data={
            "name": "MKT18-页面美国客户", "type": "企业", "stage": "线索",
            "country": "美国", "region": "Los Angeles", "owner_id": str(self.actor_id),
        })
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            c = Customer.query.filter_by(name="MKT18-页面美国客户").first()
            self.assertIsNotNone(c)
            self.assertEqual(c.market, "国际")
            self.assertEqual(c.country, "美国")
            self.assertEqual(c.region, "加利福尼亚州 · Los Angeles")

        # 世界地图页面直接以世界模式初始化（刷新/分享 URL 保留模式）
        client = self.client()
        page = client.get("/crm/map?mode=world&country=美国")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('data-initial-mode="world"', html)
        self.assertIn('id="worldSummary"', html)
        self.assertIn('id="worldTableHead"', html)
        self.assertIn('id="mapModeBtn"', html)
        m = re.search(
            r'<script type="application/json" data-crm-map-init>(.*?)</script>',
            html, re.S)
        self.assertIsNotNone(m)
        boot = json.loads(m.group(1))
        self.assertEqual(boot["mode"], "world")
        self.assertEqual({c["name"] for c in boot["customers"]},
                         {"MKT18-页面美国客户"})
        self.assertEqual(boot["selected_country"], "美国")
        payload = client.get("/crm/map/data?mode=world&country=美国").get_json()
        self.assertEqual(payload["mode"], "world")
        self.assertEqual(payload["selected_country"], "美国")
        self.assertEqual({r["name"] for r in payload["regions"]},
                         {"加利福尼亚州 · Los Angeles"})
        self.assertEqual({c["name"] for c in payload["customers"]},
                         {"MKT18-页面美国客户"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
