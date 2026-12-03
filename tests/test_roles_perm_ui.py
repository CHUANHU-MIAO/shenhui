"""角色收敛与权限页交互口径。

覆盖：
1. 角色只有四个：超管 / 总经理 / 部门经理 / 员工
2. 旧角色（部门管理员/合同经办/普通成员/只读访客）被归并：账号迁到新角色，旧行删除
3. 身份由角色决定：总经理→gm、部门经理→manager、员工→staff，布尔列同步回写
4. 权限矩阵默认只读：fieldset 带 disabled，编辑按钮与保存条按需出现
"""
import os
import re
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("SHENHUI_DATA_DIR", str(ROOT / "runtime_roles_test"))
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from cli.db_init import normalize_roles  # noqa: E402
from config import (  # noqa: E402
    DEPT_MANAGER, GENERAL_MANAGER, LEGACY_ROLES, STAFF, SUPER_ADMIN,
)
from extensions import db  # noqa: E402
from models import Dept, Permission, Role, User  # noqa: E402
from utils.customer_scope import role_of  # noqa: E402

EXPECTED_ROLES = {SUPER_ADMIN, GENERAL_MANAGER, DEPT_MANAGER, STAFF}


class RolesAndPermissionUITest(unittest.TestCase):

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
            cls.dept_id = admin.dept_id
        cls.client = cls.app.test_client()
        with cls.client.session_transaction() as sess:
            sess["_user_id"] = str(cls.admin_id)
            sess["_fresh"] = True

    def _user(self, role_name, flags=None):
        """造一个账号，返回 id（跨 context 只传 id）。"""
        with self.app.app_context():
            role = Role.query.filter_by(name=role_name).first()
            user = User(
                username="RT" + uuid.uuid4().hex[:8],
                real_name="角色测试",
                dept_id=self.dept_id,
                role_id=role.id if role else None,
                password_hash="x",
                status="启用",
            )
            for key, value in (flags or {}).items():
                setattr(user, key, value)
            db.session.add(user)
            db.session.commit()
            return user.id

    # ------------------------------------------------------------ 角色
    def test_only_four_roles(self):
        """四个内置角色都在，旧角色一个不剩（测试可能另建临时角色，故按包含判断）。"""
        with self.app.app_context():
            names = {r.name for r in Role.query.all()}
        self.assertTrue(EXPECTED_ROLES.issubset(names), names)
        self.assertFalse(names & set(LEGACY_ROLES), names)

    def test_legacy_roles_merged_into_staff(self):
        with self.app.app_context():
            legacy = Role(name="合同经办", remark="旧角色")
            db.session.add(legacy)
            db.session.flush()
            user = User(
                username="RTLEGACY", real_name="旧角色员工", dept_id=self.dept_id,
                role_id=legacy.id, password_hash="x", status="启用",
            )
            db.session.add(user)
            db.session.commit()
            user_id = user.id

            normalize_roles()
            db.session.commit()

            self.assertIsNone(Role.query.filter_by(name="合同经办").first())
            moved = db.session.get(User, user_id)
            self.assertEqual(moved.role.name, STAFF)
            self.assertFalse(moved.is_dept_manager)
            self.assertFalse(moved.is_general_manager)
            db.session.delete(moved)
            db.session.commit()

    def test_legacy_member_with_gm_flag_promoted(self):
        """旧库靠布尔列标记的总经理，归并为员工前要先升到总经理角色，不能丢身份。"""
        with self.app.app_context():
            legacy = Role(name="普通成员", remark="旧角色")
            db.session.add(legacy)
            db.session.flush()
            user = User(
                username="RTOLDGM", real_name="旧总经理", dept_id=self.dept_id,
                role_id=legacy.id, password_hash="x", status="启用",
                is_general_manager=True,
            )
            db.session.add(user)
            db.session.commit()
            user_id = user.id

            normalize_roles()
            db.session.commit()

            moved = db.session.get(User, user_id)
            self.assertEqual(moved.role.name, GENERAL_MANAGER)
            self.assertTrue(moved.is_general_manager)
            db.session.delete(moved)
            db.session.commit()

    def test_identity_comes_from_role(self):
        gm_id = self._user(GENERAL_MANAGER)
        mgr_id = self._user(DEPT_MANAGER)
        staff_id = self._user(STAFF)
        with self.app.app_context():
            self.assertEqual(role_of(db.session.get(User, gm_id)), "gm")
            self.assertEqual(role_of(db.session.get(User, mgr_id)), "manager")
            self.assertEqual(role_of(db.session.get(User, staff_id)), "staff")

    def test_normalize_backfills_identity_flags(self):
        """布尔列跟着角色走：总经理自动置 is_general_manager，部门经理置 is_dept_manager。"""
        gm_id = self._user(GENERAL_MANAGER, {"is_general_manager": False})
        mgr_id = self._user(DEPT_MANAGER, {"is_dept_manager": False})
        with self.app.app_context():
            normalize_roles()
            db.session.commit()
            gm = db.session.get(User, gm_id)
            mgr = db.session.get(User, mgr_id)
            self.assertTrue(gm.is_general_manager)
            self.assertFalse(gm.is_dept_manager)
            self.assertTrue(mgr.is_dept_manager)
            self.assertFalse(mgr.is_general_manager)

    # ------------------------------------------------------------ 权限页
    def test_matrix_readonly_until_edit(self):
        html = self.client.get("/admin").get_data(as_text=True)
        # 默认整表禁用
        fieldset = re.search(r'<fieldset[^>]*id="permField"[^>]*>', html)
        self.assertIsNotNone(fieldset, "未找到权限矩阵容器")
        self.assertIn("disabled", fieldset.group(0))
        # 编辑入口存在，保存条默认隐藏
        self.assertIn('id="permEdit"', html)
        self.assertIn('class="perm-save" hidden', html)
        # 复选框带 aria 标签，便于读屏
        self.assertRegex(html, r'class="mx-box"[^>]*aria-label="[^"]+ 查看"')

    def test_view_off_keeps_edit_locked(self):
        """只读态下也不能出现「查看未开、编辑却可勾」的格子。"""
        with self.app.app_context():
            dept = db.session.get(Dept, self.dept_id)
            for action in ("view", "edit"):
                row = Permission.query.filter_by(
                    dept_id=dept.id, module="supplier", action=action
                ).first()
                if row is None:
                    row = Permission(dept_id=dept.id, module="supplier", action=action)
                    db.session.add(row)
                row.allowed = False
            db.session.commit()
            dept_id = dept.id

        html = self.client.get("/admin").get_data(as_text=True)
        pattern = (
            r'<input[^>]*data-dept="%d"[^>]*data-module="supplier"'
            r'[^>]*data-action="edit"[^>]*>' % dept_id
        )
        tag = re.search(pattern, html)
        self.assertIsNotNone(tag, "未找到供应商模块的编辑格")
        self.assertIn("disabled", tag.group(0))
        self.assertNotIn("checked", tag.group(0))


if __name__ == "__main__":
    unittest.main()
