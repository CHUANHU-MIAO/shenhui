"""权限矩阵口径：编辑从属于查看（不可查看即不可编辑）。

覆盖：
1. 保存时 view 未勾选 → 同模块 edit 强制落库 False（后端硬约束，不靠前端）
2. view 勾选 + edit 勾选 → 两者都保留
3. 判定层兜底：库里存在 view=False / edit=True 的脏行时，has_permission 仍判无权
4. 矩阵渲染：查看关闭的模块，编辑开关呈锁定态（disabled、不勾选）
5. init-db 清洗：历史脏行被拉回一致口径
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_perm_test")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from cli.db_init import _enforce_edit_requires_view  # noqa: E402
from extensions import db  # noqa: E402
from models import Dept, Permission, Role, User  # noqa: E402

DEPT_NAME = "权限测试部"
USERNAME = "PM0001"


class PermissionMatrixTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            admin.must_change_password = False

            dept = Dept.query.filter_by(name=DEPT_NAME).first()
            if dept is None:
                dept = Dept(name=DEPT_NAME, sort=99)
                db.session.add(dept)
                db.session.commit()
            cls.dept_id = dept.id

            member_role = Role.query.filter_by(name="员工").first()
            member = User.query.filter_by(username=USERNAME).first()
            if member is None:
                member = User(
                    username=USERNAME, real_name="权限测试员工", dept_id=dept.id,
                    role_id=member_role.id if member_role else None,
                    password_hash="x", status="启用",
                )
                db.session.add(member)
            member.dept_id = dept.id
            member.must_change_password = False
            db.session.commit()
            cls.member_id = member.id
            cls.admin_id = admin.id

        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    def setUp(self):
        """每个用例前把测试部门的 customer 权限复位为 view=True / edit=True。"""
        with self.app.app_context():
            for action in ("view", "edit"):
                p = Permission.query.filter_by(
                    dept_id=self.dept_id, module="customer", action=action
                ).first()
                if p is None:
                    p = Permission(dept_id=self.dept_id, module="customer", action=action)
                    db.session.add(p)
                p.allowed = True
            db.session.commit()

    # ------------------------------------------------------------ helpers
    def _payload(self):
        """把库里现有权限整体还原成表单（POST 是全量覆盖，漏字段等于取消）。"""
        data = {}
        with self.app.app_context():
            for p in Permission.query.all():
                if p.allowed:
                    data[f"perm_{p.dept_id}_{p.module}_{p.action}"] = "1"
        return data

    def _allowed(self, module, action):
        with self.app.app_context():
            p = Permission.query.filter_by(
                dept_id=self.dept_id, module=module, action=action
            ).first()
            return bool(p and p.allowed)

    def _set_rows(self, module, view, edit):
        """直接写库，模拟历史脏数据。"""
        with self.app.app_context():
            for action, value in (("view", view), ("edit", edit)):
                p = Permission.query.filter_by(
                    dept_id=self.dept_id, module=module, action=action
                ).first()
                if p is None:
                    p = Permission(dept_id=self.dept_id, module=module, action=action)
                    db.session.add(p)
                p.allowed = value
            db.session.commit()

    # ------------------------------------------------------------ cases
    def test_save_forces_edit_off_when_view_off(self):
        """取消查看但仍提交编辑 → 编辑必须落库为 False。"""
        data = self._payload()
        data.pop(f"perm_{self.dept_id}_customer_view", None)   # 取消查看
        data[f"perm_{self.dept_id}_customer_edit"] = "1"        # 仍勾着编辑
        r = self.client.post("/admin/permissions", data=data)
        self.assertEqual(r.status_code, 302)
        self.assertFalse(self._allowed("customer", "view"))
        self.assertFalse(self._allowed("customer", "edit"))

    def test_save_keeps_edit_when_view_on(self):
        """查看 + 编辑都勾选 → 两者都保留。"""
        data = self._payload()
        data[f"perm_{self.dept_id}_customer_view"] = "1"
        data[f"perm_{self.dept_id}_customer_edit"] = "1"
        r = self.client.post("/admin/permissions", data=data)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(self._allowed("customer", "view"))
        self.assertTrue(self._allowed("customer", "edit"))

    def test_has_permission_blocks_edit_without_view(self):
        """矩阵回退口径下 view=False / edit=True 时，判定层仍判编辑无权。

        2026-12-16 权限收敛：member 无 user_roles 分配行、其角色无绑定行时
        走矩阵回退；本用例锁定回退路径的 edit 从属 view 语义（迁移兜底）。
        """
        with self.app.app_context():
            from models import RolePermission, UserRole
            RolePermission.query.delete()
            UserRole.query.delete()
            db.session.commit()
        self._set_rows("supplier", view=False, edit=True)
        with self.app.app_context():
            member = db.session.get(User, self.member_id)
            self.assertFalse(member.has_permission("supplier", "view"))
            self.assertFalse(member.has_permission("supplier", "edit"))

    def test_matrix_renders_locked_edit_switch(self):
        """2026-12-16 收敛：矩阵页下线，验证 /admin/permissions 重定向。"""
        resp = self.client.get("/admin/permissions", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/roles", resp.headers.get("Location", ""))

    def test_init_db_cleans_dirty_rows(self):
        """init-db 的清洗把 view 关闭却有 edit 的历史行置 False。"""
        self._set_rows("customer", view=False, edit=True)
        with self.app.app_context():
            fixed = _enforce_edit_requires_view()
            self.assertGreaterEqual(fixed, 1)
        self.assertFalse(self._allowed("customer", "edit"))


if __name__ == "__main__":
    unittest.main()
