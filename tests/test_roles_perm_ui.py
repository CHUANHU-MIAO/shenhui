"""角色收敛与权限页交互口径。

覆盖：
1. 角色只有四个：超管 / 总经理 / 部门经理 / 员工
2. 旧角色（部门管理员/合同经办/普通成员/只读访客）被归并：账号迁到新角色，旧行删除
3. 身份由角色决定：总经理→gm、部门经理→manager、员工→staff，布尔列同步回写
4. 权限矩阵默认只读：fieldset 带 disabled，编辑按钮与保存条按需出现
"""
import re
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_roles_test")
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
    def test_matrix_moved_to_second_level_page(self):
        """2026-12-16 权限收敛：矩阵页下线，/admin/permissions 重定向角色管理。"""
        home = self.client.get("/admin").get_data(as_text=True)
        self.assertNotIn('class="mx-box"', home, "一级页不应再出现权限勾选框")
        self.assertIn("/admin/roles", home)
        self.assertRegex(home, r">\s*角色管理\s*<")

        page = self.client.get("/admin/permissions", follow_redirects=False)
        self.assertEqual(page.status_code, 302)
        self.assertIn("/admin/roles", page.headers.get("Location", ""))

        roles_html = self.client.get("/admin/roles").get_data(as_text=True)
        # 角色管理页：权限明细复选框 + 发布按钮
        self.assertIn("发布权限", roles_html)
        self.assertIn("perm_customer_view", roles_html)

    def test_permission_page_admin_only(self):
        """非超管（部门经理）打不开权限设置页。"""
        mgr_id = self._user(DEPT_MANAGER)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(mgr_id)
            sess["_fresh"] = True
        self.assertEqual(client.get("/admin/permissions").status_code, 403)

    def test_view_off_keeps_edit_locked(self):
        """角色口径下同样执行「查看未开、编辑无效」的从属判定。"""
        with self.app.app_context():
            from models import RolePermission
            from services import role_permission_service as rp_svc
            role = Role.query.filter_by(name="员工").first()
            # 只开 supplier.edit，不开 supplier.view → 编辑判定必须为无权
            rp_svc.save_bindings(role.id, {("supplier", "edit")}, actor="测试")
            db.session.commit()
            member = User.query.filter_by(username="RTVIEWLOCK").first()
            if member is None:
                member = User(username="RTVIEWLOCK", real_name="从属判定员工",
                              password_hash="x", status="启用",
                              role_id=role.id, dept_id=self.dept_id)
                db.session.add(member)
            member.role_id = role.id
            member.must_change_password = False
            db.session.commit()
            self.assertFalse(member.has_permission("supplier", "view"),
                             "查看未开")
            self.assertFalse(member.has_permission("supplier", "edit"),
                             "编辑从属查看：查看未开时编辑一律无权")
            # 恢复：查看开启后编辑生效
            rp_svc.save_bindings(
                role.id, {("supplier", "view"), ("supplier", "edit")},
                actor="测试")
            db.session.commit()
            self.assertTrue(member.has_permission("supplier", "edit"))

