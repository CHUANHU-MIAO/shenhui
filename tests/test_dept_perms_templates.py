"""部门类型 + 权限模板 + 钉钉组织投影（改名/停用不删）。

覆盖：
1. 模板不变量：任何类型下「编辑」都不会脱离「查看」独立存在
2. 部门名猜类型：销售/财务/技术/综合/其他
3. 老库补类型：dept_type 为空才补，用户选过的值不被覆盖
4. 新建部门按类型套模板（销售部：供应商只看不改）
5. 权限页「按类型套用」覆盖式重设，且可一键恢复模板
6. 权限设置二级页能渲染类型下拉与模板数据
7. 钉钉同步：部门改名跟着改、钉钉删掉只置停用不删除、层级用 parent_id 保留
8. 钉钉同步：全量同步时通讯录里没有的账号置停用（不删账号）
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_deptperm_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from cli.db_init import backfill_dept_types  # noqa: E402
from config import MODULE_KEYS, DEPT_TYPE_TEMPLATES  # noqa: E402
from domain import dept_perms  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Dept, Employee, ExternalIdMap, Permission, User,
)
from services import dingtalk_client as client  # noqa: E402
from services import dingtalk_sync_service as sync_svc  # noqa: E402


class DeptPermsPureTest(unittest.TestCase):
    """纯函数：不碰数据库。"""

    def test_edit_never_without_view(self):
        for key in DEPT_TYPE_TEMPLATES:
            tpl = dept_perms.template(key)
            self.assertEqual(set(tpl), set(MODULE_KEYS))
            for module, acts in tpl.items():
                if acts["edit"]:
                    self.assertTrue(acts["view"], f"{key}/{module} 有编辑却没有查看")

    def test_unknown_type_falls_back(self):
        self.assertEqual(dept_perms.normalize_type(""), "other")
        self.assertEqual(dept_perms.normalize_type("乱填的"), "other")
        self.assertEqual(dept_perms.type_label("sales"), "销售")

    def test_infer_type_by_name(self):
        self.assertEqual(dept_perms.infer_type("销售一部"), "sales")
        self.assertEqual(dept_perms.infer_type("财务部"), "finance")
        self.assertEqual(dept_perms.infer_type("技术部"), "tech")
        self.assertEqual(dept_perms.infer_type("综合部"), "general")
        self.assertEqual(dept_perms.infer_type("三车间"), "other")

    def test_sales_template_supplier_readonly(self):
        tpl = dept_perms.template("sales")
        self.assertTrue(tpl["customer"]["edit"])
        self.assertTrue(tpl["supplier"]["view"])
        self.assertFalse(tpl["supplier"]["edit"])

    def test_seed_defaults_shape(self):
        defaults = dept_perms.seed_defaults("tech")
        for module in MODULE_KEYS:
            self.assertEqual(set(defaults[module]), {"view", "edit"})

    def test_manager_can_still_manage_accounts(self):
        """业务类部门也要给「部门与账号」：否则本部门经理管不了自己部门的人。

        普通员工不会因此看到管理入口——路由与导航都按角色再判一次。
        """
        for key in ("sales", "finance", "tech"):
            tpl = dept_perms.template(key)
            self.assertTrue(tpl["dept"]["view"], key)
            self.assertTrue(tpl["dept"]["edit"], key)


class DeptPermsDbTest(unittest.TestCase):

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

    # ---------------------------------------------------------- 类型回填
    def test_backfill_only_fills_blank(self):
        with self.app.app_context():
            for name in ("回归待补类型部", "回归销售部"):
                stale = Dept.query.filter_by(name=name).first()
                if stale is not None:
                    Permission.query.filter_by(dept_id=stale.id).delete(
                        synchronize_session=False)
                    db.session.delete(stale)
            db.session.commit()
            blank = Dept(name="回归待补类型部", sort=88, dept_type=None)
            kept = Dept(name="回归销售部", sort=89, dept_type="tech")
            db.session.add_all([blank, kept])
            db.session.commit()
            blank_id, kept_id = blank.id, kept.id

            backfill_dept_types()
            db.session.commit()

            self.assertEqual(db.session.get(Dept, blank_id).dept_type, "other")
            # 用户/历史选过的值不被覆盖（即使名字像销售）
            self.assertEqual(db.session.get(Dept, kept_id).dept_type, "tech")
            db.session.delete(db.session.get(Dept, blank_id))
            db.session.delete(db.session.get(Dept, kept_id))
            db.session.commit()

    # ---------------------------------------------------------- 新建部门套模板
    def test_create_dept_applies_template(self):
        r = self.client.post("/admin/depts", data={
            "name": "回归新建销售部", "sort": "77", "dept_type": "sales",
        })
        self.assertEqual(r.status_code, 302)
        with self.app.app_context():
            dept = Dept.query.filter_by(name="回归新建销售部").first()
            self.assertIsNotNone(dept)
            self.assertEqual(dept.dept_type, "sales")
            matrix = {
                (p.module, p.action): p.allowed
                for p in Permission.query.filter_by(dept_id=dept.id)
            }
            self.assertTrue(matrix[("customer", "edit")])
            self.assertTrue(matrix[("supplier", "view")])
            self.assertFalse(matrix[("supplier", "edit")])
            dept_id = dept.id
        self.client.post(f"/admin/depts/{dept_id}/delete")

    # ---------------------------------------------------------- 套用模板
    def test_apply_template_overwrites(self):
        with self.app.app_context():
            stale = Dept.query.filter_by(name="回归财务部").first()
            if stale is not None:  # 上一轮中断留下的，先清干净再建
                Permission.query.filter_by(dept_id=stale.id).delete(
                    synchronize_session=False)
                db.session.delete(stale)
                db.session.commit()
            dept = Dept(name="回归财务部", sort=76, dept_type="finance")
            db.session.add(dept)
            db.session.flush()
            for module in MODULE_KEYS:
                for action in ("view", "edit"):
                    db.session.add(Permission(
                        dept_id=dept.id, module=module, action=action, allowed=True))
            db.session.commit()
            dept_id = dept.id

        self.client.post("/admin/permissions/apply-template",
                         data={"dept_id": str(dept_id)})
        with self.app.app_context():
            matrix = {
                (p.module, p.action): p.allowed
                for p in Permission.query.filter_by(dept_id=dept_id)
            }
            finance = dept_perms.template("finance")
            for module in MODULE_KEYS:
                for action in ("view", "edit"):
                    self.assertEqual(matrix[(module, action)],
                                     finance[module][action], f"{module}/{action}")

    # ---------------------------------------------------------- 二级页
    def test_permission_page_has_types_and_templates(self):
        """2026-12-16 收敛：矩阵页下线，模板能力转为纯函数 + 角色管理发布。"""
        resp = self.client.get("/admin/permissions", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/roles", resp.headers.get("Location", ""))
        # 类型模板纯函数仍可用（新建部门套模板与角色基线口径共用）
        for key in ("general", "sales"):
            tpl = dept_perms.template(key)
            self.assertIn("customer", tpl)

    def test_home_has_no_checkboxes(self):
        html = self.client.get("/admin").get_data(as_text=True)
        self.assertNotIn('class="mx-box"', html)


class DingTalkOrgProjectionTest(unittest.TestCase):
    """组织同步：钉钉是唯一来源，本地只做投影（改名 / 停用不删 / 层级）。"""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        with cls.app.app_context():
            init_db()

    def setUp(self):
        self._orig = {
            "fetch_departments": client.fetch_departments,
            "fetch_dept_members": client.fetch_dept_members,
            "fetch_user_detail": client.fetch_user_detail,
        }
        with self.app.app_context():
            # 清理上轮同步产物：先摘掉 users 外键与权限行，再删部门，
            # 否则下一轮同名的钉钉部门会撞 name 唯一约束
            rows = Dept.query.filter(Dept.dingtalk_dept_id.isnot(None)).all()
            ids = [d.id for d in rows]
            if ids:
                # 同步会联动建立员工档案（employees 外键引用部门），一并清理
                Employee.query.filter(Employee.dept_id.in_(ids)).delete(
                    synchronize_session=False)
            Employee.query.filter(
                Employee.employee_no.like("dt\\_%", escape="\\")
            ).delete(synchronize_session=False)
            for dept in rows:
                User.query.filter_by(dept_id=dept.id).update(
                    {"dept_id": None}, synchronize_session=False)
                Permission.query.filter_by(dept_id=dept.id).delete(
                    synchronize_session=False)
                db.session.delete(dept)
            ExternalIdMap.query.filter_by(source="dingtalk").delete(
                synchronize_session=False)
            # 同步建的同步账号（dt_ 前缀）一起清掉，避免 username 撞唯一约束
            User.query.filter(User.username.like("dt\\_%", escape="\\")).filter(
                User.role_id.is_(None)
            ).delete(synchronize_session=False)
            db.session.commit()

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(client, name, fn)

    def test_rename_and_deactivate_not_delete(self):
        client.fetch_departments = lambda: [
            {"deptId": 1001, "name": "销售一部", "order": 1},
            {"deptId": 1002, "name": "销售二部", "order": 2, "parentId": 1001},
            {"deptId": 1003, "name": "老部门", "order": 3},
        ]
        with self.app.app_context():
            sync_svc.sync_departments()
            self.assertEqual(Dept.query.filter_by(dingtalk_dept_id="1001").first().name, "销售一部")

        # 钉钉侧：1001 改名、1003 被删掉
        client.fetch_departments = lambda: [
            {"deptId": 1001, "name": "销售中心", "order": 1},
            {"deptId": 1002, "name": "销售二部", "order": 2, "parentId": 1001},
        ]
        with self.app.app_context():
            sync_svc.sync_departments()
            one = Dept.query.filter_by(dingtalk_dept_id="1001").first()
            two = Dept.query.filter_by(dingtalk_dept_id="1002").first()
            gone = Dept.query.filter_by(dingtalk_dept_id="1003").first()
            self.assertEqual(one.name, "销售中心")     # 改名跟着改
            self.assertEqual(two.parent_id, one.id)    # 层级保留
            self.assertIsNotNone(gone, "钉钉删除的部门不能物理删除")
            self.assertEqual(gone.status, "停用")

    def test_empty_fetch_does_not_deactivate(self):
        """接口返回空（权限没配好/网络异常）时绝不能把部门全停用。"""
        client.fetch_departments = lambda: [{"deptId": 2001, "name": "测试部"}]
        with self.app.app_context():
            sync_svc.sync_departments()
        client.fetch_departments = lambda: []
        with self.app.app_context():
            sync_svc.sync_departments()
            dept = Dept.query.filter_by(dingtalk_dept_id="2001").first()
            self.assertEqual(dept.status, "启用")

    def test_duplicate_department_name_gets_parent_suffix(self):
        """钉钉不同分支允许同名；本地 name 唯一，重名时加父部门后缀。"""
        client.fetch_departments = lambda: [
            {"deptId": 4101, "name": "甲事业部"},
            {"deptId": 4102, "name": "财务共享"},
            {"deptId": 4103, "name": "财务共享", "parentId": 4101},
        ]
        with self.app.app_context():
            sync_svc.sync_departments()
            first = Dept.query.filter_by(dingtalk_dept_id="4102").first()
            second = Dept.query.filter_by(dingtalk_dept_id="4103").first()
            parent = Dept.query.filter_by(dingtalk_dept_id="4101").first()
            self.assertEqual(first.name, "财务共享")
            self.assertEqual(second.name, "财务共享（甲事业部）")
            self.assertEqual(second.parent_id, parent.id)
            # 新部门同时按类型套用权限模板
            self.assertGreater(
                Permission.query.filter_by(dept_id=second.id).count(), 0)

    def test_member_missing_gets_disabled(self):
        """全量同步时通讯录里已经没有的人 → 停用登录，不删账号。"""
        client.fetch_departments = lambda: [{"deptId": 3001, "name": "同步部"}]
        members = [
            {"unionid": "u-abc", "name": "张三"},
            {"unionid": "u-def", "name": "李四"},
        ]
        client.fetch_dept_members = lambda dept_id, cursor=0: (members, None)
        client.fetch_user_detail = lambda unionid: {
            "name": "张三" if unionid == "u-abc" else "李四",
            "deptIdList": [3001],
        }

        def _local(unionid):
            link = ExternalIdMap.query.filter_by(
                source="dingtalk", external_id=unionid, biz_type="employee").first()
            return db.session.get(User, link.biz_id) if link else None

        with self.app.app_context():
            sync_svc.sync_departments()
            sync_svc.sync_members()
            stayed = _local("u-abc")
            left = _local("u-def")
            for emp in (stayed, left):
                emp.status = "启用"
            db.session.commit()
            stayed_id, left_id = stayed.id, left.id

            # 钉钉侧李四离职/调走：全量同步只剩张三
            client.fetch_dept_members = lambda dept_id, cursor=0: (members[:1], None)
            sync_svc.sync_members()
            self.assertEqual(db.session.get(User, left_id).status, "停用")
            self.assertEqual(db.session.get(User, stayed_id).status, "启用")
            self.assertIsNotNone(db.session.get(User, left_id), "只停用不删账号")


if __name__ == "__main__":
    unittest.main()
