"""国别与境外州省/城市数据服务 + 检索接口（2026-12-18）。

独立库 runtime_country_region。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_country_region")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from models import User  # noqa: E402
from services import country_service as cs  # noqa: E402
from services import region_service  # noqa: E402


class TestCountryData(unittest.TestCase):
    def test_01_country_aliases_and_zh_search(self):
        self.assertEqual(cs.canonical_country("USA"), "美国")
        self.assertEqual(cs.canonical_country("United States"), "美国")
        self.assertEqual(cs.canonical_country("美利坚合众国"), "美国")
        self.assertEqual(cs.canonical_country("俄罗斯联邦"), "俄罗斯")
        self.assertEqual(cs.canonical_country("UK"), "英国")
        self.assertEqual(cs.canonical_country("阿联酋"), "阿联酋")
        self.assertEqual(cs.canonical_country("CN"), "中国")
        self.assertIsNone(cs.canonical_country("不存在的国家"))

        names = [r["name"] for r in cs.search_countries("美")]
        self.assertIn("美国", names)
        names = [r["name"] for r in cs.search_countries("germany")]
        self.assertIn("德国", names)
        names = [r["name"] for r in cs.search_countries("JP")]
        self.assertIn("日本", names)
        self.assertEqual(len(cs.all_countries()), 250)

    def test_02_state_and_city_search(self):
        info = cs.country_info("美国")
        self.assertIsNotNone(info)
        self.assertEqual(len(info["states"]), 60)
        self.assertGreater(sum(len(s["cities"]) for s in info["states"]), 26000)
        # 州省中文名
        states = [r["name"] for r in cs.search_regions("美国", "加利福尼亚")]
        self.assertIn("加利福尼亚州", states)
        # 城市级：返回「州 · 城市」，避免选成别国/别州
        rows = cs.search_regions("美国", "Los Angeles", 20)
        labels = [r["name"] for r in rows]
        self.assertIn("加利福尼亚州 · Los Angeles", labels)
        self.assertTrue(all(r["level"] in (1, 2) for r in rows))
        # 德国城市级
        rows = cs.search_regions("德国", "Berlin", 10)
        self.assertTrue(any("Berlin" in r["name"] for r in rows), rows)
        # 英国
        rows = cs.search_regions("英国", "London", 10)
        self.assertTrue(any("London" in r["name"] for r in rows), rows)

    def test_03_canonical_region_and_cross_country(self):
        self.assertEqual(cs.canonical_region("美国", "Los Angeles"),
                         "加利福尼亚州 · Los Angeles")
        self.assertEqual(cs.canonical_region("美国", "加利福尼亚州"), "加利福尼亚州")
        self.assertEqual(cs.canonical_region("美国", "加利福尼亚州 · Los Angeles"),
                         "加利福尼亚州 · Los Angeles")
        self.assertIsNone(cs.canonical_region("美国", "河北省"))
        self.assertIsNone(cs.canonical_region("美国", "北京市"))
        self.assertEqual(cs.canonical_region("中国", "河北省"), "河北省")
        self.assertFalse(cs.region_matches_country("美国", "河北省"))
        self.assertTrue(cs.region_matches_country("美国", "加利福尼亚州 · Los Angeles"))
        self.assertTrue(cs.region_matches_country("中国", "河北省"))
        self.assertFalse(cs.region_matches_country("中国", "加利福尼亚州 · Los Angeles"))

    def test_04_ambiguous_city_is_not_wrongly_assigned(self):
        # Houston 在多个州都有：只写城市名不能猜；候选里可以看到多个州
        self.assertIsNone(cs.canonical_region("美国", "Houston"))
        rows = cs.search_regions("美国", "Houston", 20)
        self.assertGreaterEqual(len({r["path"] for r in rows}), 2)
        self.assertTrue(any("Houston" in r["name"] for r in rows))
        # 带州名/选择完整标签后可唯一落库
        label = next(r["name"] for r in rows if "得克萨斯州" in r["name"] or "德克萨斯州" in r["name"])
        self.assertEqual(cs.canonical_region("美国", label), label)

    def test_05_china_region_data_untouched(self):
        rows = region_service.search("肥乡", 20)
        self.assertTrue(any(r["name"] == "肥乡区" for r in rows), rows[:5])
        self.assertEqual(cs.canonical_region("中国", "肥乡区"), "肥乡区")


class TestCountryEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False
            cls.admin_id = admin.id
            from extensions import db
            db.session.commit()

    def client(self):
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.admin_id)
            sess["_fresh"] = True
        return c

    def test_06_http_search_countries_and_regions(self):
        anon = self.app.test_client()
        self.assertEqual(anon.get("/regions/countries/search?q=美国").status_code, 302)

        c = self.client()
        resp = c.get("/regions/countries/search?q=美国")
        self.assertEqual(resp.status_code, 200)
        names = [r["name"] for r in resp.get_json()["data"]]
        self.assertIn("美国", names)

        resp = c.get("/regions/search?q=Los%20Angeles&country=美国")
        self.assertEqual(resp.status_code, 200)
        names = [r["name"] for r in resp.get_json()["data"]]
        self.assertIn("加利福尼亚州 · Los Angeles", names)

        # 在美国里搜中国河北：无结果
        resp = c.get("/regions/search?q=肥乡&country=美国")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["data"], [])
        # 不传 country：仍是国内区划
        resp = c.get("/regions/search?q=肥乡")
        names = [r["name"] for r in resp.get_json()["data"]]
        self.assertIn("肥乡区", names)


if __name__ == "__main__":
    unittest.main(verbosity=2)
