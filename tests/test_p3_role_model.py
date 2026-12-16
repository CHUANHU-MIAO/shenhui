"""角色权限模型（2026-12-16 权限收敛，对齐 GoodJob）。

锁以下行为：

1. ``has_permission`` 以 ``role_permissions`` 为判定源：角色绑定行存在即以角色
   为准（部门矩阵行不再影响）；角色无该模块绑定行时回退旧矩阵（迁移兜底）；
2. 多角色并集：user_roles 多角色任一允许即允许；过期/停用行不生效；
   user_roles 无行回退 User.role_id；
3. 保护基线：预设角色 customer.view 不可关（发布/关模块时服务端强制）；
   超管角色整表锁定；
4. 界面开通 toggle_module：整开/整关幂等，只写增量；关闭含基线的预设模块报错；
5. assign_roles：多角色全量替换、同步主角色 role_id、bump 会话纪元、审计留痕；
   临时授权过期后失效；
6. context_factory：多角色授权点层并集（任一角色授予即授予）。
"""
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_p3_role_model")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Dept, Employee, OpLog, Permission, PermissionGrant, Role, RolePermission,
    User, UserRole,
)
from services import role_permission_service as rp  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402

CODE = "customer.export"


class RoleModelBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        with cls.app.app_context():
            init_db()
            cls.dept = Dept.query.order_by(Dept.id).first()
            if cls.dept is None:
                cls.dept = Dept(name="角色测试部", dept_type="general", sort=990)
                db.session.add(cls.dept)
                db.session.commit()
            cls.dept_id = cls.dept.id
            cls.roles = {r.name: r for r in Role.query.all()}

            def _user(username, role_name):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, real_name=username,
                                password_hash="x", status="启用")
                    db.session.add(user)
                user.role_id = cls.roles[role_name].id
                user.dept_id = cls.dept_id
                user.must_change_password = False
                UserRole.query.filter_by(user_id=user.id).delete()
                db.session.flush()
                return user

            cls.mk_user = staticmethod(_user)
            cls.super = _user("rm_admin", "超级管理员")
            cls.staff = _user("rm_staff", "员工")
            cls.super_id = cls.super.id
        cls.client = cls.app.test_client()

    def _login(self, user_id):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            for u in User.query.filter(User.username.like("rm_%")).all():
                UserRole.query.filter_by(user_id=u.id).delete()
                Employee.query.filter_by(employee_no=u.username).delete()
                db.session.delete(u)
            for r in Role.query.filter(~Role.name.in_(rp.PRESET_ROLE_NAMES)).all():
                RolePermission.query.filter_by(role_id=r.id).delete()
                UserRole.query.filter_by(role_id=r.id).delete()
                db.session.delete(r)
            db.session.commit()


class TestRoleBinding(RoleModelBase):
    def test_01_role_binding_overrides_matrix(self):
        """角色绑定行存在即以角色为准：矩阵放行也被拒绝（customer.view 是基线恒真，改测 supplier）。"""
        with self.app.app_context():
            user = self.mk_user("rm_b01", "员工")
            # 矩阵放行 supplier.view（历史口径；幂等，多跑不撞唯一约束）
            if not Permission.query.filter_by(
                    dept_id=self.dept_id, module="supplier",
                    action="view").first():
                db.session.add(Permission(
                    dept_id=self.dept_id, module="supplier",
                    action="view", allowed=True))
                db.session.flush()
            # 角色绑定：supplier.view 未勾（False），矩阵虽有放行但以角色为准
            rp.save_bindings(
                self.roles["员工"].id, {("employee", "view"),
                                        ("dept", "view"), ("customer", "edit")},
                actor="测试")
            db.session.commit()
            self.assertFalse(user.has_permission("supplier", "view"),
                             "角色绑定 False 压过矩阵 True")
            self.assertTrue(user.has_permission("customer", "view"),
                             "保护基线恒 True")
            self.assertTrue(user.has_permission("customer", "edit"),
                             "角色绑定 True 生效")
            self.assertFalse(user.has_permission("supplier", "edit"),
                             "supplier.edit 未勾选应拒绝")

    def test_02_fallback_to_matrix_when_no_bindings(self):
        """角色无绑定行 → 回退旧矩阵口径（迁移兜底）。"""
        with self.app.app_context():
            user = self.mk_user("rm_b02", "员工")
            role = self.roles["员工"]
            RolePermission.query.filter_by(role_id=role.id).delete()
            db.session.commit()
            if not Permission.query.filter_by(
                    dept_id=self.dept_id, module="supplier",
                    action="view").first():
                db.session.add(Permission(
                    dept_id=self.dept_id, module="supplier", action="view",
                    allowed=True))
            db.session.commit()
            try:
                self.assertTrue(user.has_permission("supplier", "view"),
                                "无绑定行时矩阵放行应生效（回退口径）")
            finally:
                # 无论成败都恢复基线，避免污染同库后续运行
                rp.save_bindings(role.id, set(), actor="测试")
                db.session.commit()


class TestMultiRole(RoleModelBase):
    def test_03_union_of_roles(self):
        """多角色并集：任一角色允许即允许。"""
        with self.app.app_context():
            custom = rp.create_role("并集测试角色A", actor="测试")
            db.session.commit()
            rp.save_bindings(custom.id, {("customer", "view")}, actor="测试")
            user = self.mk_user("rm_m01", "员工")
            # 员工基线有 supplier/employee/dept view + customer edit/view
            rp.save_bindings(self.roles["员工"].id,
                             {("customer", "view"), ("customer", "edit"),
                              ("supplier", "view"), ("employee", "view"),
                              ("dept", "view")}, actor="测试")
            rp.assign_roles(user, [self.roles["员工"].id, custom.id],
                            actor="测试")
            db.session.commit()
            self.assertTrue(user.has_permission("customer", "view"))
            ids = set(user.effective_role_ids())
            self.assertIn(custom.id, ids)
            self.assertIn(self.roles["员工"].id, ids)

    def test_04_expired_temp_role_not_effective(self):
        """过期临时授权不生效；user_roles 为空回退主角色。"""
        with self.app.app_context():
            custom = rp.create_role("过期角色B", actor="测试")
            db.session.commit()
            rp.save_bindings(custom.id, {("customer", "view")}, actor="测试")
            user = self.mk_user("rm_m02", "员工")
            rp.assign_roles(
                user, [custom.id], actor="测试", reason="临时顶岗",
                expires_at=datetime.now() - timedelta(hours=1))
            db.session.commit()
            self.assertEqual(user.effective_role_ids(), [],
                             "临时授权过期即失效：user_roles 有行（即使全过期）不回退主角色")

    def test_05_grants_union_across_roles(self):
        """context_factory：任一角色授予的授权点即生效。"""
        with self.app.app_context():
            r1 = rp.create_role("授权并集C1", actor="测试")
            r2 = rp.create_role("授权并集C2", actor="测试")
            db.session.commit()
            db.session.add(PermissionGrant(
                subject_type="role", subject_id=r1.id,
                permission_code=CODE, enabled=True))
            db.session.add(PermissionGrant(
                subject_type="role", subject_id=r2.id,
                permission_code=CODE, enabled=False))
            user = self.mk_user("rm_m03", "员工")
            UserRole.query.filter_by(user_id=user.id).delete()
            db.session.flush()
            rp.assign_roles(user, [r1.id, r2.id], actor="测试")
            db.session.commit()
            ctx = build_permission_context(user)
            self.assertIn(CODE, ctx.grants,
                          "角色层任一授予即授予（层内并集）")


class TestProtectionBaseline(RoleModelBase):
    def test_06_preset_role_baseline_locked(self):
        """预设角色 customer.view 是保护基线：发布时强制保留并提示。"""
        with self.app.app_context():
            role = self.roles["员工"]
            changed, locked = rp.save_bindings(
                role.id, {("supplier", "view")}, actor="测试")
            self.assertIn(("customer", "view"), locked)
            rows = {(r.module, r.action): r.allowed for r in
                    RolePermission.query.filter_by(role_id=role.id).all()}
            self.assertTrue(rows[("customer", "view")], "基线被强制 True")

    def test_07_close_module_with_baseline_rejected(self):
        """关闭含基线的预设角色模块 → 报错拒绝。"""
        with self.app.app_context():
            with self.assertRaises(rp.RolePermissionError):
                rp.toggle_module(self.roles["员工"].id, "customer",
                                 on=False, actor="测试")

    def test_08_custom_role_no_baseline(self):
        """自定义角色无保护基线：可自由关闭。"""
        with self.app.app_context():
            custom = rp.create_role("自由角色D", actor="测试")
            db.session.commit()
            rp.save_bindings(custom.id, {("customer", "view"), ("customer", "edit")},
                             actor="测试")
            db.session.commit()
            rp.toggle_module(custom.id, "customer", on=False, actor="测试")
            db.session.commit()
            rows = {(r.module, r.action): r.allowed for r in
                    RolePermission.query.filter_by(role_id=custom.id).all()}
            self.assertFalse(rows[("customer", "view")])

    def test_09_toggle_module_idempotent(self):
        """整模块开关幂等：重复操作不产生第二次变更。"""
        with self.app.app_context():
            custom = rp.create_role("幂等角色E", actor="测试")
            db.session.commit()
            first = rp.toggle_module(custom.id, "supplier", on=True, actor="测试")
            db.session.commit()
            logs_before = OpLog.query.filter_by(action="开通界面模块：supplier").count()
            second = rp.toggle_module(custom.id, "supplier", on=True, actor="测试")
            db.session.commit()
            logs_after = OpLog.query.filter_by(action="开通界面模块：supplier").count()
            self.assertTrue(first)
            self.assertFalse(second, "已是目标状态应返回 False")
            self.assertEqual(logs_before, logs_after, "幂等不刷审计")


class TestAssignRoles(RoleModelBase):
    def test_10_assign_syncs_primary_role_and_epoch(self):
        """分配角色同步主角色与会话纪元，并写审计。"""
        with self.app.app_context():
            custom = rp.create_role("分配角色F", actor="测试")
            db.session.commit()
            user = self.mk_user("rm_a01", "员工")
            old_epoch = user.session_epoch
            rp.assign_roles(user, [custom.id], actor="测试")
            db.session.commit()
            self.assertEqual(user.role_id, custom.id, "主角色同步为第一个启用角色")
            self.assertGreater(user.session_epoch, old_epoch,
                               "角色变更应 bump 会话纪元")
            log = OpLog.query.filter_by(
                action="分配角色", object_id=str(user.id)).order_by(
                OpLog.id.desc()).first()
            self.assertIsNotNone(log)

    def test_11_preset_role_not_deletable(self):
        """预设角色不可删除；有成员的自定义角色也不可删。"""
        with self.app.app_context():
            with self.assertRaises(rp.RolePermissionError):
                rp.delete_role(self.roles["员工"].id, actor="测试")
            custom = rp.create_role("删除受限G", actor="测试")
            db.session.commit()
            user = self.mk_user("rm_a02", "员工")
            rp.assign_roles(user, [custom.id], actor="测试")
            db.session.commit()
            with self.assertRaises(rp.RolePermissionError):
                rp.delete_role(custom.id, actor="测试")


if __name__ == "__main__":
    unittest.main()
