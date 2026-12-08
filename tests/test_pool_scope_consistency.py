"""看板与全局搜索对客户改用统一客户范围（关闭 D83 / D65）。

背景
----
改造前 ``services/dashboard_service.py`` 与 ``blueprints/search.py`` 对 Customer
用的是旧壳 ``utils.scope.apply_scope``（只按 ``dept_id/owner_id`` 过滤）。超管与
总经理是不受限的 ``ALL``，于是**公共池客户**（``dept_id`` 已清空、``owner_id``
为空）会出现在首页统计与全局搜索结果里，点详情却被 V1.3 §5.1 挡回池列表
（302）——D83（看板）与 D65（搜索）。

正确口径：客户取数走统一客户范围 ``utils.customer_scope.customer_query``，
默认 ``include_public=False``，SQL 层恒排除软删；公共池只在 ``/crm/public``。

本文件守三件事：
1. 超管 / 总经理：首页客户总数**不含**公共池与软删；全局搜索**搜不到**这两类；
2. 员工：结果与改造前一致（本部门 ∪ 本人），仍不含公共池 / 软删；
3. 反例守位：公共池页面 ``/crm/public`` 仍能看到池内客户（不能把池子也关掉）。

独立 PostgreSQL 库 ``runtime_pool_scope``（先跑 ``python scripts\\create_test_dbs.py``）。
"""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_pool_scope")
# 公共池页面要求 CRM 分级模式开启；必须在 setup_env 之后设，避免被它清掉。
os.environ["SHENHUI_CRM_ENABLED"] = "1"
sys.path.insert(0, str(ROOT / "shenhui_app"))

from flask_login import login_user  # noqa: E402

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Customer, Dept, Permission, Role, User  # noqa: E402
from services.dashboard_service import build_dashboard  # noqa: E402

NO = "POOL-SCOPE-"
DEPT_NAME = "池范围测试部"
PRIVATE_NAME = "池范围私有客户"
PUBLIC_NAME = "池范围公共客户"
DELETED_NAME = "池范围软删客户"


class PoolScopeConsistencyTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls._seed_org()
            cls._seed_customers()

    # ------------------------------------------------------------ 夹具
    @classmethod
    def _seed_org(cls):
        dept = Dept.query.filter_by(name=DEPT_NAME).first()
        if dept is None:
            dept = Dept(name=DEPT_NAME, sort=95, dept_type="sales")
            db.session.add(dept)
            db.session.flush()
        dept.dept_type = "sales"
        # 保持「未分类」：公共池板块闸门对本部门返回 True（不是本用例的验证点）。
        cls.dept_id = dept.id

        # 部门建在 init_db 之后，权限矩阵不会自动补，这里显式给客户 view/edit。
        for action in ("view", "edit"):
            row = Permission.query.filter_by(
                dept_id=dept.id, module="customer", action=action).first()
            if row is None:
                db.session.add(Permission(dept_id=dept.id, module="customer",
                                          action=action, allowed=True))
            else:
                row.allowed = True

        cls.super_id = cls._user("ps_super", "池范围超管", "超级管理员", dept)
        cls.gm_id = cls._user("ps_gm", "池范围总经理", "总经理", dept)
        cls.staff_id = cls._user("ps_staff", "池范围员工", "员工", dept)
        db.session.commit()

    @classmethod
    def _user(cls, username, real_name, role_name, dept):
        role = Role.query.filter_by(name=role_name).first()
        if role is None:
            role = Role(name=role_name)
            db.session.add(role)
            db.session.flush()
        row = User.query.filter_by(username=username).first()
        if row is None:
            row = User(username=username, password_hash="x")
            db.session.add(row)
        row.real_name = real_name
        row.role_id = role.id
        row.dept_id = dept.id
        row.status = "启用"
        row.must_change_password = False
        db.session.flush()
        return row.id

    @classmethod
    def _seed_customers(cls):
        # 幂等：先按编号前缀清掉历史夹具（含软删行，物理删除仅限测试库）。
        Customer.query.filter(Customer.customer_no.like(NO + "%")).delete(
            synchronize_session=False)
        db.session.commit()

        private = Customer(
            customer_no=NO + "PRI", name=PRIVATE_NAME, std_name=PRIVATE_NAME,
            owner_id=cls.staff_id, owner_name="池范围员工",
            dept_id=cls.dept_id, pool_status="private", stage="线索",
            segment="未分类", region="河北省 邯郸市")
        public = Customer(
            customer_no=NO + "PUB", name=PUBLIC_NAME, std_name=PUBLIC_NAME,
            owner_id=None, dept_id=None, pool_status="public", stage="意向",
            release_reason=None, segment="未分类", region="河北省 邯郸市")
        deleted = Customer(
            customer_no=NO + "DEL", name=DELETED_NAME, std_name=DELETED_NAME,
            owner_id=cls.staff_id, owner_name="池范围员工",
            dept_id=cls.dept_id, pool_status="private", stage="线索",
            segment="未分类", region="河北省 邯郸市", is_deleted=True)
        db.session.add_all([private, public, deleted])
        db.session.commit()

        cls.private_id = private.id
        cls.public_id = public.id
        cls.deleted_id = deleted.id

    # ------------------------------------------------------------ 助手
    def _dashboard(self, user_id):
        """在登录请求上下文里取首页统计（与 ``/`` 路由同一服务入口）。"""
        with self.app.test_request_context("/"):
            login_user(db.session.get(User, user_id), force=True)
            return build_dashboard()

    def _client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True
        return client

    def _search(self, keyword, user_id):
        resp = self._client(user_id).get("/search", query_string={"q": keyword})
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()["data"]

    def _customer_titles(self, hits):
        return [hit["title"] for hit in hits if hit["type"] == "customer"]

    # ------------------------------------------------------------ 首页统计
    def test_dashboard_totals_exclude_public_pool_and_deleted(self):
        """超管 / 总经理 / 员工：首页客户总数只含 1 个私有客户。

        改造前超管与总经理走 ``apply_scope`` 的 ALL，会把公共池与软删一起算进来
        （总数 3）；员工走「本部门 ∪ 本人」也会把软删算进来（总数 2）。
        """
        with self.app.app_context():
            fixture_count = Customer.query.filter(
                Customer.customer_no.like(NO + "%")).count()
        self.assertEqual(fixture_count, 3,
                         "夹具应为 1 私有 + 1 公共池 + 1 软删")

        for label, user_id in (("超管", self.super_id),
                               ("总经理", self.gm_id),
                               ("员工", self.staff_id)):
            with self.subTest(role=label):
                data = self._dashboard(user_id)
                self.assertEqual(data["total_customers"], 1, label)
                self.assertEqual(data["month_customers"], 1, label)
                # 首页「客户资料待补全」同样走统一客户范围：池内与软删客户不出现。
                todo_titles = {item["title"] for item in data["todos"]}
                self.assertNotIn(PUBLIC_NAME, todo_titles, label)
                self.assertNotIn(DELETED_NAME, todo_titles, label)

    def test_dashboard_page_still_renders(self):
        """首页路由本身不受影响（客户统计接新口径，页面仍 200）。"""
        resp = self._client(self.super_id).get("/")
        self.assertEqual(resp.status_code, 200)

    # ------------------------------------------------------------ 全局搜索
    def test_search_hides_public_pool_and_deleted_for_super_and_gm(self):
        for label, user_id in (("超管", self.super_id),
                               ("总经理", self.gm_id)):
            with self.subTest(role=label):
                public_hits = self._search("池范围公共", user_id)
                self.assertEqual(self._customer_titles(public_hits), [],
                                 f"{label}不应搜到公共池客户")

                deleted_hits = self._search("池范围软删", user_id)
                self.assertEqual(self._customer_titles(deleted_hits), [],
                                 f"{label}不应搜到软删客户")

                private_hits = self._search("池范围私有", user_id)
                self.assertEqual(self._customer_titles(private_hits), [PRIVATE_NAME],
                                 f"{label}应仍能搜到私有客户")

    def test_search_employee_result_unchanged(self):
        """员工：本部门 ∪ 本人（本夹具里私有客户两者都满足）。"""
        self.assertEqual(self._customer_titles(self._search("池范围私有", self.staff_id)),
                         [PRIVATE_NAME])
        self.assertEqual(self._customer_titles(self._search("池范围公共", self.staff_id)),
                         [])
        self.assertEqual(self._customer_titles(self._search("池范围软删", self.staff_id)),
                         [])

    # ------------------------------------------------------------ 反例守位
    def test_public_pool_page_still_lists_public_customer(self):
        """不能把公共池也一起关掉：员工在 /crm/public 仍能看到池内客户。"""
        resp = self._client(self.staff_id).get(
            "/crm/public", query_string={"q": "池范围公共"})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(PUBLIC_NAME, body,
                      "公共池页面必须仍展示该客户（D83/D65 只收口私有客户取数）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
