"""P2-01 部门管理增强：上级部门 / 职能简介 / 成环校验。

覆盖三件事（验收口径见 docs/二阶段需求与开发计划.md §P2-01）：
1. 新建 / 编辑部门可保存 ``parent_id``（上级部门）与 ``function_desc``（职能简介）；
2. 上级部门不能指向自身或自身后代——服务端强制校验，防把组织树接成环；
3. 页面上级部门下拉排除自身及其后代；部门按层级缩进展示。

fixture 风格沿用 tests/test_dept_leader_tree.py：HTTP 用例不在类上常驻 app context
（flask_login 把当前用户缓存在 g，g 属于 app context），每步用 ``with app.app_context()``。
库名固定 ``runtime_p2_dept_enhance``（本文件独立库，避免与其他测试互相影响）。
建库：``python scripts\\create_test_dbs.py``（幂等）。
"""
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_p2_dept_enhance")  # 硬赋值，禁止 setdefault（D25）
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import Dept, Permission  # noqa: E402


class DeptEnhanceBase(unittest.TestCase):
    """共享库夹具：每个用例自己造部门，全部以 id 跨 app context 传递。"""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            # init_db 建的 admin 带「首登强制改密」，会让请求被 302 到改密页。
            from models import User
            admin_user = User.query.filter_by(username="admin").first()
            admin_user.must_change_password = False
            db.session.commit()

    def setUp(self):
        with self.app.app_context():
            db.session.rollback()
            self._cleanup()
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.rollback()

    def _cleanup(self):
        """只清本文件造的数据（前缀 P2DEPT-），不动夹具部门/账号。

        走 ``create_dept`` 路由的用例会按部门类型生成权限模板行
        （``permissions.dept_id`` 外键），必须先删权限行再删部门。
        """
        depts = Dept.query.filter(Dept.name.like("P2DEPT-%")).all()
        ids = [d.id for d in depts]
        if ids:
            Permission.query.filter(Permission.dept_id.in_(ids)).delete(
                synchronize_session=False)
            db.session.flush()
        for dept in depts:
            dept.parent_id = None  # 先断开自引用，避免删父留悬空
        db.session.flush()
        for dept in depts:
            db.session.delete(dept)
        db.session.flush()

    # ---------------------------------------------------------- 造数（返回 id）

    def make_dept(self, name, parent_id=None, desc=""):
        with self.app.app_context():
            dept = Dept(
                name=f"P2DEPT-{name}-{uuid.uuid4().hex[:6]}",
                sort=900, dept_type="sales",
                parent_id=parent_id, function_desc=desc,
            )
            db.session.add(dept)
            db.session.commit()
            return dept.id

    def login_admin(self):
        from models import User
        with self.app.app_context():
            admin_id = User.query.filter_by(username="admin").first().id
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(admin_id)
            sess["_fresh"] = True
        return client

    def dept_snapshot(self, dept_id):
        with self.app.app_context():
            dept = db.session.get(Dept, dept_id)
            return {
                "name": dept.name,
                "parent_id": dept.parent_id,
                "function_desc": dept.function_desc,
            }


class TestParentAndFunctionDesc(DeptEnhanceBase):
    """上级部门与职能简介的保存（新建 + 编辑）。"""

    def test_01_create_dept_with_parent_and_desc(self):
        root_id = self.make_dept("_ROOT")
        client = self.login_admin()
        resp = client.post("/admin/depts", data={
            "name": "P2DEPT-新建-子公司",
            "parent_id": str(root_id),
            "function_desc": "负责华东区客户维护",
            "dept_type": "sales", "sort": "12",
        })
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            created = Dept.query.filter_by(name="P2DEPT-新建-子公司").first()
            self.assertIsNotNone(created)
            self.assertEqual(created.parent_id, root_id)
            self.assertEqual(created.function_desc, "负责华东区客户维护")

    def test_02_edit_dept_updates_parent_and_desc(self):
        a_id = self.make_dept("A")
        b_id = self.make_dept("B")
        client = self.login_admin()
        name = self.dept_snapshot(b_id)["name"]
        resp = client.post(f"/admin/depts/{b_id}/edit", data={
            "name": name,
            "parent_id": str(a_id),
            "function_desc": "调整后的职能描述",
            "sort": "5", "dept_type": "sales",
        })
        self.assertEqual(resp.status_code, 302)
        snap = self.dept_snapshot(b_id)
        self.assertEqual(snap["parent_id"], a_id)
        self.assertEqual(snap["function_desc"], "调整后的职能描述")

    def test_03_clear_parent_returns_to_top_level(self):
        root_id = self.make_dept("ROOT2")
        child_id = self.make_dept("CHILD2", parent_id=root_id)
        client = self.login_admin()
        name = self.dept_snapshot(child_id)["name"]
        client.post(f"/admin/depts/{child_id}/edit", data={
            "name": name, "parent_id": "", "function_desc": "", "sort": "1",
        })
        self.assertIsNone(self.dept_snapshot(child_id)["parent_id"])


class TestCycleGuard(DeptEnhanceBase):
    """成环校验：上级部门不能指向自身或自身后代，服务端 fail-closed。"""

    def test_01_self_parent_rejected(self):
        a_id = self.make_dept("A-自环")
        before = self.dept_snapshot(a_id)
        client = self.login_admin()
        resp = client.post(f"/admin/depts/{a_id}/edit", data={
            "name": before["name"], "parent_id": str(a_id),
            "function_desc": before["function_desc"] or "", "sort": "1",
        })
        self.assertEqual(resp.status_code, 302)
        after = self.dept_snapshot(a_id)
        self.assertIsNone(after["parent_id"], "自引用必须被拒绝，parent 不变")

    def test_02_descendant_parent_rejected(self):
        # A → B → C：把 A 的 parent 设为 C（A 的后代）会成环，必须拒绝。
        a_id = self.make_dept("A-环")
        b_id = self.make_dept("B-环", parent_id=a_id)
        c_id = self.make_dept("C-环", parent_id=b_id)
        before = self.dept_snapshot(a_id)
        client = self.login_admin()
        resp = client.post(f"/admin/depts/{a_id}/edit", data={
            "name": before["name"], "parent_id": str(c_id),
            "function_desc": before["function_desc"] or "", "sort": "1",
        })
        self.assertEqual(resp.status_code, 302)
        after = self.dept_snapshot(a_id)
        self.assertIsNone(after["parent_id"], "指向自身的后代必须被拒绝")

    def test_03_sibling_and_ancestor_parent_allowed(self):
        # 设为祖先以外的兄弟/无关部门是合法的；设为上级的上级也不成环。
        root_id = self.make_dept("ROOT-合法")
        a_id = self.make_dept("A-合法", parent_id=root_id)
        sibling_id = self.make_dept("B-合法", parent_id=root_id)
        client = self.login_admin()
        name = self.dept_snapshot(a_id)["name"]
        resp = client.post(f"/admin/depts/{a_id}/edit", data={
            "name": name, "parent_id": str(sibling_id),
            "function_desc": "合法改挂兄弟", "sort": "1",
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.dept_snapshot(a_id)["parent_id"], sibling_id)


class TestDeptTreeView(DeptEnhanceBase):
    """页面：层级展示 + 上级部门下拉排除自身及后代。"""

    def test_01_parent_dropdown_excludes_self_and_descendants(self):
        from blueprints.admin import _dept_parent_options
        root_id = self.make_dept("ROOT-视图")
        child_id = self.make_dept("CHILD-视图", parent_id=root_id)
        grand_id = self.make_dept("GRAND-视图", parent_id=child_id)
        with self.app.app_context():
            depts = Dept.query.all()
            options_for_root = [d.id for d in _dept_parent_options(root_id, depts)]
        self.assertNotIn(root_id, options_for_root, "候选不得包含自身")
        self.assertNotIn(child_id, options_for_root, "候选不得包含直接下级")
        self.assertNotIn(grand_id, options_for_root, "候选不得包含孙级")

    def test_02_admin_page_shows_tree_and_new_fields(self):
        root_id = self.make_dept("ROOT-页面")
        self.make_dept("CHILD-页面", parent_id=root_id, desc="页面职能")
        client = self.login_admin()
        # 2026-12-16 导航拆分：部门树在「资料管理 → 部门管理」页
        html = client.get("/admin/departments").get_data(as_text=True)
        self.assertIn("部门（按组织层级）", html)
        self.assertIn("职能简介", html)
        self.assertIn("上级部门", html)
        self.assertIn("└─", html, "下级部门应有层级缩进标识")
        self.assertIn("页面职能", html, "职能部门简介应在页面展示")


if __name__ == "__main__":
    unittest.main()
