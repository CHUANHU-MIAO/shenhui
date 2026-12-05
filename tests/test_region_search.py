"""地区检索：行政区划数据与 /regions/search 接口。

覆盖：
1. 数据规模（省/市/区县三级齐全，含港澳台省级条目）
2. 单关键字：省级、地级、区县都能命中，名称完全一致排第一
3. 多关键字（空格/逗号分隔）要求同时命中路径
4. 搜不到时返回空，页面提示手填
5. 接口走登录态、支持 limit、空关键字返回空数组
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_region_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import User  # noqa: E402
from services import region_service  # noqa: E402


class RegionSearchTest(unittest.TestCase):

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

    def _search(self, keyword, limit=20):
        with self.app.app_context():
            return region_service.search(keyword, limit)

    # ------------------------------------------------------------ 数据集
    def test_dataset_has_three_levels(self):
        with self.app.app_context():
            rows = region_service._builtin()
        levels = {}
        for _name, _path, level in rows:
            levels[level] = levels.get(level, 0) + 1
        self.assertGreater(len(rows), 3000, "全国区县应有三千条以上")
        self.assertGreaterEqual(levels.get(1, 0), 31, "省级不少于 31 个")
        self.assertGreater(levels.get(2, 0), 300, "地级市应有三百多个")
        self.assertGreater(levels.get(3, 0), 2800, "区县应有近三千个")

    def test_hong_kong_macao_taiwan_present(self):
        names = {row[0] for row in region_service._builtin()}
        for name in ("香港特别行政区", "澳门特别行政区", "台湾省"):
            self.assertIn(name, names)

    # ------------------------------------------------------------ 匹配
    def test_city_beats_districts(self):
        """搜"邯郸"先给邯郸市，再给下辖区县。"""
        rows = self._search("邯郸")
        self.assertTrue(rows)
        self.assertEqual(rows[0]["name"], "邯郸市")
        self.assertEqual(rows[0]["path"], "河北省 邯郸市")
        self.assertIn("肥乡区", [r["name"] for r in rows])

    def test_district_by_name(self):
        rows = self._search("肥乡")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "肥乡区")
        self.assertEqual(rows[0]["path"], "河北省 邯郸市 肥乡区")

    def test_multi_terms(self):
        """多个词要求同时出现在完整路径里，"河北 肥乡"才命中邯郸的肥乡区。"""
        for keyword in ("河北 肥乡", "河北,肥乡", "肥乡 河北"):
            rows = self._search(keyword)
            self.assertEqual(rows[0]["name"], "肥乡区", keyword)
        self.assertEqual(self._search("河北 浦东"), [])

    def test_duplicate_district_names_kept(self):
        """同名区县（北京朝阳区 / 长春朝阳区）都要保留，靠路径区分。"""
        rows = self._search("朝阳区")
        paths = {r["path"] for r in rows}
        self.assertIn("北京市 朝阳区", paths)
        self.assertIn("吉林省 长春市 朝阳区", paths)

    def test_no_match_returns_empty(self):
        self.assertEqual(self._search("这个地名不存在"), [])

    def test_blank_keyword_returns_empty(self):
        self.assertEqual(self._search("   "), [])

    # ------------------------------------------------------------ 接口
    def test_api_requires_login(self):
        anon = self.app.test_client()
        r = anon.get("/regions/search?q=肥乡")
        self.assertEqual(r.status_code, 302)

    def test_api_payload_and_limit(self):
        r = self.client.get("/regions/search?q=邯郸&limit=3")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(len(body["data"]), 3)
        self.assertEqual(set(body["data"][0]), {"name", "path", "level"})

    def test_api_empty_query(self):
        r = self.client.get("/regions/search?q=")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["data"], [])


if __name__ == "__main__":
    unittest.main()
