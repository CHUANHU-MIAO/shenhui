"""客户分布地图（ECharts + region_service）测试：省市归并、数据范围隔离、下钻与页面接口。

使用独立 PostgreSQL 库 runtime_crm_map_test。
"""
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_crm_map_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, Dept, Permission, Role, User,  # noqa: E402
                    set_setting)
from services import customer_map_service as map_svc  # noqa: E402
from services import region_service  # noqa: E402


class TestRegionResolve(unittest.TestCase):
    """复用 region_service 的省市解析与 china.json 省级口径一致性。"""

    def test_provinces_match_china_geojson(self):
        provs = set(region_service.list_provinces())
        self.assertEqual(len(provs), 34)
        geo_path = ROOT / "shenhui_app" / "static" / "js" / "china.json"
        geo = json.loads(geo_path.read_text(encoding="utf-8"))
        geo_names = {
            f["properties"]["name"]
            for f in geo.get("features", [])
            if f.get("properties", {}).get("name")
        }
        self.assertEqual(provs, geo_names)

    def test_resolve_various_inputs(self):
        cases = [
            (("河北省", None, None), ("河北省", "", True)),
            (("石家庄", None, None), ("河北省", "石家庄市", True)),
            (("肥乡", None, None), ("河北省", "邯郸市", True)),
            (("河北 肥乡", None, None), ("河北省", "邯郸市", True)),
            (("广东深圳", None, None), ("广东省", "深圳市", True)),
            (("北京", None, None), ("北京市", "北京市", True)),
            (("朝阳区", "220104", None), ("吉林省", "长春市", True)),
            (("朝阳区", None, "北京市朝阳区建国路"), ("北京市", "朝阳区", True)),
            (("", "130400", None), ("河北省", "", True)),
            (("海外新加坡", None, None), ("", "", False)),
            (("", None, None), ("", "", False)),
        ]
        for (reg, code, addr), (exp_p, exp_c, exp_m) in cases:
            with self.subTest(reg=reg, code=code, addr=addr):
                res = region_service.resolve_province_city(reg, region_code=code, address=addr)
                self.assertEqual(res["province"], exp_p)
                self.assertEqual(res["city"], exp_c)
                self.assertEqual(res["matched"], exp_m)


class TestCrmMap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls._seed()

    @classmethod
    def _seed(cls):
        CustomerCoOwner.query.delete()
        Customer.query.filter(Customer.customer_no.like("MAP-%")).delete(
            synchronize_session=False)
        db.session.commit()
        set_setting("crm_sales_depts", "")
        db.session.commit()

        def ensure_role(name):
            row = Role.query.filter_by(name=name).first()
            if row is None:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        r_staff = ensure_role("员工")
        r_mgr = ensure_role("部门经理")
        r_gm = ensure_role("总经理")
        ensure_role(SUPER_ADMIN)

        def ensure_dept(name):
            d = Dept.query.filter_by(name=name).first()
            if d is None:
                d = Dept(name=name, dept_type="sales", sort=95)
                db.session.add(d)
                db.session.commit()
            return d

        cls.d1 = ensure_dept("地图测试一部")
        cls.d2 = ensure_dept("地图测试二部")
        cls.d_other = ensure_dept("地图测试非销售")

        for dept in (cls.d1, cls.d2, cls.d_other):
            for act in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=dept.id, module="customer", action=act).first():
                    db.session.add(Permission(
                        dept_id=dept.id, module="customer", action=act, allowed=True))
        db.session.commit()

        def ensure_user(username, real_name, role_row, dept_row, mgr=False, gm=False):
            u = User.query.filter_by(username=username).first()
            if u is None:
                u = User(username=username, real_name=real_name, password_hash="x",
                         must_change_password=False, status="启用")
                db.session.add(u)
            u.real_name = real_name
            u.role_id = role_row.id
            u.dept_id = dept_row.id
            u.is_dept_manager = mgr
            u.is_general_manager = gm
            u.status = "启用"
            db.session.commit()
            return u

        cls.u_s1_id = ensure_user("map_s1", "一部小王", r_staff, cls.d1).id
        cls.u_s2_id = ensure_user("map_s2", "二部小李", r_staff, cls.d2).id
        cls.u_m1_id = ensure_user("map_m1", "一部经理", r_mgr, cls.d1, mgr=True).id
        cls.u_gm_id = ensure_user("map_gm", "张总", r_gm, cls.d1, gm=True).id
        cls.u_out_id = ensure_user("map_out", "外部门", r_staff, cls.d_other).id
        cls.d1_id = cls.d1.id
        cls.d2_id = cls.d2.id

        u_s1 = db.session.get(User, cls.u_s1_id)
        u_s2 = db.session.get(User, cls.u_s2_id)
        u_m1 = db.session.get(User, cls.u_m1_id)

        def add_cust(no, name, owner, dept, *, region="", region_code="", stage="线索",
                     pool="private", is_deleted=False, ctype="企业"):
            c = Customer(
                customer_no=no, name=name, owner_id=owner.id if owner else None,
                owner_name=owner.real_name if owner else "",
                dept_id=dept.id if dept else None,
                region=region, region_code=region_code, stage=stage,
                type=ctype, pool_status=pool, is_deleted=is_deleted,
            )
            db.session.add(c)
            db.session.flush()
            return c

        # 一部私有：河北肥乡(意向)、河北石家庄(成交)、未填地区(线索)
        cls.c1 = add_cust("MAP-001", "肥乡客户", u_s1, cls.d1, region="肥乡", stage="意向")
        add_cust("MAP-002", "石家庄客户", u_m1, cls.d1, region="石家庄市", stage="成交")
        add_cust("MAP-003", "无地区客户", u_s1, cls.d1, region="", stage="线索")
        # 二部私有：广东深圳(成交)、海外(线索)
        cls.c4 = add_cust("MAP-004", "深圳客户", u_s2, cls.d2, region="广东深圳", stage="成交", ctype="政府/事业单位")
        add_cust("MAP-005", "海外客户", u_s2, cls.d2, region="新加坡", stage="线索")
        # 公共池 / 锁定 / 已删 —— 均不能进入地图统计
        add_cust("MAP-006", "公共池客户", None, None, region="上海市", pool="public")
        add_cust("MAP-007", "锁定客户", None, None, region="北京市", pool="locked")
        add_cust("MAP-008", "已删客户", u_s1, cls.d1, region="浙江省", is_deleted=True)

        # 跨部门协办：二部深圳客户协办给一部小王
        db.session.add(CustomerCoOwner(
            customer_id=cls.c4.id, user_id=cls.u_s1_id, status="active",
            added_by=cls.u_s2_id))
        db.session.commit()

    def _login(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def test_scope_isolation_and_drilldown(self):
        with self.app.app_context():
            u_gm = db.session.get(User, self.u_gm_id)
            u_s1 = db.session.get(User, self.u_s1_id)
            u_m1 = db.session.get(User, self.u_m1_id)

            # 总经理：全局可见 5 家私有（排除公共池/锁定/已删）
            gm_data = map_svc.build_map_data(u_gm)
            self.assertEqual(gm_data["summary"]["total"], 5)
            self.assertEqual(gm_data["summary"]["mapped"], 3)
            self.assertEqual(gm_data["summary"]["unfilled"], 1)
            self.assertEqual(gm_data["summary"]["unmatched"], 1)
            self.assertEqual(gm_data["summary"]["covered_provinces"], 2)
            self.assertEqual(gm_data["summary"]["total_provinces"], 34)
            self.assertEqual(len(gm_data["summary"]["blank_provinces"]), 32)

            # 省份聚合：河北省 2，广东省 1
            prov_map = {p["name"]: p["value"] for p in gm_data["provinces"]}
            self.assertEqual(prov_map["河北省"], 2)
            self.assertEqual(prov_map["广东省"], 1)
            self.assertEqual(prov_map["上海市"], 0)  # 公共池不统计

            # 下钻河北省 → 城市(邯郸市 1, 石家庄市 1) + 部门(一部 2) + 主负责人(一部小王 1, 一部经理 1)
            hb = map_svc.build_map_data(u_gm, province="河北省")
            self.assertEqual({c["name"]: c["value"] for c in hb["cities"]},
                             {"邯郸市": 1, "石家庄市": 1})
            self.assertEqual([d["dept_name"] for d in hb["departments"]], ["地图测试一部"])
            self.assertEqual({o["owner_name"]: o["count"] for o in hb["owners"]},
                             {"一部小王": 1, "一部经理": 1})

            # 进一步按城市 + 阶段筛选
            hb_deal = map_svc.build_map_data(u_gm, province="河北省", city="石家庄市", stage="成交")
            self.assertEqual([c["customer_no"] for c in hb_deal["customers"]], ["MAP-002"])

            # 员工小王：仅本人 2 家 + 协办 1 家 = 3 家（含广东省深圳的协办客户）
            s1_data = map_svc.build_map_data(u_s1)
            self.assertEqual(s1_data["summary"]["total"], 3)
            s1_nos = {c["customer_no"] for c in s1_data["customers"]}
            self.assertEqual(s1_nos, {"MAP-001", "MAP-003", "MAP-004"})

            # 部门经理：仅本部门 3 家；传二部 dept_id 也绝不能越权返回二部客户
            m1_cross = map_svc.build_map_data(u_m1, dept_id=self.d2_id)
            self.assertEqual(m1_cross["customers_total"], 0)

    def test_biz_segment_filter_uses_customer_segment(self):
        """业务板块筛选（V1.3 C1）：按 ``customers.segment``（国内/国外/未分类）。

        移植时补：原实现读的是不存在的 ``business_segment`` 列（恒取空 → 筛选恒真），
        等于死代码；这里改为真实列并钉住行为。
        """
        with self.app.app_context():
            u_gm = db.session.get(User, self.u_gm_id)
            c1 = Customer.query.filter_by(customer_no="MAP-001").one()
            c2 = Customer.query.filter_by(customer_no="MAP-002").one()
            c1.segment = "国内"
            c2.segment = "国外"
            db.session.commit()

            try:
                dom = map_svc.build_map_data(u_gm, biz_segment="国内")
                self.assertEqual([c["customer_no"] for c in dom["customers"]], ["MAP-001"])
                self.assertEqual(dom["filters"]["biz_segment"], "国内")

                out = map_svc.build_map_data(u_gm, biz_segment="国外")
                self.assertEqual([c["customer_no"] for c in out["customers"]], ["MAP-002"])

                # 未选板块时不受影响（仍含未分类客户）
                all_data = map_svc.build_map_data(u_gm)
                self.assertGreater(all_data["summary"]["total"], 2)

                # 选项来自 models.SEGMENT_VALUES（单一真源）
                values = [o["value"] for o in all_data["options"]["biz_segments"]]
                self.assertEqual(values, ["", "国内", "国外", "未分类"])
            finally:
                c1.segment = "未分类"
                c2.segment = "未分类"
                db.session.commit()

        # 页面要渲染出板块下拉，JSON 接口要接受该参数
        client = self._login(self.u_gm_id)
        html = client.get("/crm/map?biz_segment=国内").get_data(as_text=True)
        self.assertIn("mapFilterBizSegment", html)
        payload = client.get("/crm/map/data?biz_segment=国外").get_json()
        self.assertEqual(payload["filters"]["biz_segment"], "国外")

        # 世界模式页面可直接以 ?mode=world 初始化（刷新保留模式）
        world_page = client.get("/crm/map?mode=world")
        self.assertEqual(world_page.status_code, 200)
        world_html = world_page.get_data(as_text=True)
        self.assertIn('data-initial-mode="world"', world_html)
        self.assertIn('id="worldSummary"', world_html)
        self.assertIn('id="worldTableHead"', world_html)
        world_payload = client.get("/crm/map/data?mode=world")
        self.assertEqual(world_payload.status_code, 200)
        self.assertEqual(world_payload.get_json()["mode"], "world")
        self.assertIn("summary", world_payload.get_json())

    def test_http_routes_and_assets(self):
        # 未登录跳登录页
        anon = self.app.test_client()
        self.assertEqual(anon.get("/crm/map").status_code, 302)
        self.assertEqual(anon.get("/crm/map/data").status_code, 302)

        client = self._login(self.u_gm_id)
        # 进展看板保留入口链接
        board_resp = client.get("/crm/board")
        self.assertEqual(board_resp.status_code, 200)
        self.assertIn("/crm/map", board_resp.get_data(as_text=True))

        # 地图页渲染与资源引用
        map_resp = client.get("/crm/map")
        self.assertEqual(map_resp.status_code, 200)
        html = map_resp.get_data(as_text=True)
        self.assertIn("crmMapApp", html)
        self.assertIn("crm-map.js", html)
        self.assertIn("echarts.min.js", html)
        self.assertIn("china.json", html)

        # JSON 接口 + 静态文件可正常拉取
        data_resp = client.get("/crm/map/data?stage=成交")
        self.assertEqual(data_resp.status_code, 200)
        payload = data_resp.get_json()
        self.assertEqual(payload["summary"]["total"], 2)

        for asset_path in ("/static/js/crm-map.js", "/static/js/echarts.min.js", "/static/js/china.json"):
            r = client.get(asset_path)
            self.assertEqual(r.status_code, 200, asset_path)

        # 非销售部门白名单拦截
        os.environ["SHENHUI_CRM_SALES_DEPTS"] = f"{self.d1_id},{self.d2_id}"
        try:
            out_client = self._login(self.u_out_id)
            self.assertEqual(out_client.get("/crm/map").status_code, 404)
            self.assertEqual(out_client.get("/crm/map/data").status_code, 404)
        finally:
            os.environ.pop("SHENHUI_CRM_SALES_DEPTS", None)


class TestCrmMapAssetContract(unittest.TestCase):
    def test_normalize_filters_does_not_read_uninitialized_state(self):
        """回归：初始化 state 时 normalizeFilters 不得反向读尚未赋值的 state.mode。"""
        js = (ROOT / "shenhui_app" / "static" / "js" / "crm-map.js").read_text(
            encoding="utf-8")
        self.assertIn(
            "var state = normalizeFilters(currentData.filters || {}, 'china');", js)
        self.assertIn("function normalizeFilters(f, fallbackMode)", js)
        self.assertIn("mode: f.mode || fallbackMode || 'china'", js)
        self.assertNotIn("f.mode || state.mode", js)
        context = (ROOT / "shenhui_app" / "web" / "context.py").read_text(
            encoding="utf-8")
        self.assertIn('"js/crm-map.js": "20261218a"', context,
                      "修了旧脚本必须 bump 版本，避免浏览器继续用坏缓存")
        self.assertIn('"js/world.json": "20261217a"', context)
        self.assertIn('"js/region-picker.js": "20261218a"', context)
        js = (ROOT / "shenhui_app" / "static" / "js" / "crm-map.js").read_text(
            encoding="utf-8")
        self.assertIn("coordinateSystem: 'geo'", js)
        self.assertIn("type: 'scatter'", js)
        self.assertIn("data-country", js)


if __name__ == "__main__":
    unittest.main()
