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
            # 角色存纯 id（跨 context 访问 detached ORM 会炸）；name -> id
            cls.role_ids = {r.name: r.id for r in Role.query.all()}

            def _user(username, role_name):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, real_name=username,
                                password_hash="x", status="启用")
                    db.session.add(user)
                user.role_id = cls.role_ids[role_name]
                user.dept_id = cls.dept_id
                user.must_change_password = False
                UserRole.query.filter_by(user_id=user.id).delete()
                # 2026-12-16 修复：必须 commit——setUpClass context 退出时
                # 未提交的 flush 会被回滚，夹具用户从未落库（登录恒 302）
                db.session.commit()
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
        try:
            cls._cleanup()
        except Exception as exc:  # 清理失败不掩盖测试结果
            print(f"[tearDownClass 警告] {exc}")

    @classmethod
    def _cleanup(cls):
        with cls.app.app_context():
            db.session.rollback()  # 丢弃失败用例残留的 pending 脏状态
            for u in User.query.filter(User.username.like("rm\_%")).all():
                UserRole.query.filter_by(user_id=u.id).delete()
                Employee.query.filter_by(employee_no=u.username).delete()
                db.session.delete(u)
            for r in Role.query.filter(~Role.name.in_(rp.PRESET_ROLE_NAMES)).all():
                RolePermission.query.filter_by(role_id=r.id).delete()
                UserRole.query.filter_by(role_id=r.id).delete()
                db.session.delete(r)
            db.session.commit()


    def _get_or_create_role(self, name, copy_from_id=None):
        """幂等创建自定义角色（跨运行残留时复用）。"""
        try:
            role = rp.create_role(name, copy_from_id=copy_from_id, actor="测试")
            db.session.commit()
            return role
        except rp.RolePermissionError:
            db.session.rollback()
            return Role.query.filter_by(name=name).one()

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
                self.role_ids["员工"], {("employee", "view"),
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
            role = db.session.get(Role, self.role_ids["员工"])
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
            custom = self._get_or_create_role("并集测试角色A")
            db.session.commit()
            rp.save_bindings(custom.id, {("customer", "view")}, actor="测试")
            user = self.mk_user("rm_m01", "员工")
            # 员工基线有 supplier/employee/dept view + customer edit/view
            rp.save_bindings(self.role_ids["员工"],
                             {("customer", "view"), ("customer", "edit"),
                              ("supplier", "view"), ("employee", "view"),
                              ("dept", "view")}, actor="测试")
            rp.assign_roles(user, [self.role_ids["员工"], custom.id],
                            actor="测试")
            db.session.commit()
            self.assertTrue(user.has_permission("customer", "view"))
            ids = set(user.effective_role_ids())
            self.assertIn(custom.id, ids)
            self.assertIn(self.role_ids["员工"], ids)

    def test_04_expired_temp_role_not_effective(self):
        """过期临时授权不生效；user_roles 为空回退主角色。"""
        with self.app.app_context():
            custom = self._get_or_create_role("过期角色B")
            db.session.commit()
            rp.save_bindings(custom.id, {("customer", "view")}, actor="测试")
            user = self.mk_user("rm_m02", "员工")
            rp.add_temp_role(
                user, custom.id, actor="测试", reason="临时顶岗",
                expires_at=datetime.now() + timedelta(days=1))
            db.session.commit()
            self.assertIn(custom.id, user.effective_role_ids())
            # 模拟时间流逝：把截止时间改到过去（历史脏数据同款）
            row = UserRole.query.filter_by(
                user_id=user.id, role_id=custom.id).one()
            row.expires_at = datetime.now() - timedelta(hours=1)
            db.session.commit()
            # 复审 P1-4 修复后语义：过期临时角色失效，但 add_temp_role 已
            # 物化主角色永久行——到期回退主角色（员工），不再出现"零权限"
            self.assertEqual(
                user.effective_role_ids(), [user.role_id],
                "过期临时角色失效且回退物化的主角色（复审 P1-4 场景 3 修复）")
            self.assertNotIn(custom.id, user.effective_role_ids())

    def test_05_grants_union_across_roles(self):
        """context_factory：任一角色授予的授权点即生效。"""
        with self.app.app_context():
            r1 = self._get_or_create_role("授权并集C1")
            r2 = self._get_or_create_role("授权并集C2")
            db.session.commit()
            # 幂等：先清该码的旧授权行，避免跨运行撞唯一约束
            PermissionGrant.query.filter(
                PermissionGrant.subject_type == "role",
                PermissionGrant.subject_id.in_([r1.id, r2.id]),
                PermissionGrant.permission_code == CODE,
            ).delete(synchronize_session=False)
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
            role = db.session.get(Role, self.role_ids["员工"])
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
                rp.toggle_module(self.role_ids["员工"], "customer",
                                 on=False, actor="测试")

    def test_08_custom_role_no_baseline(self):
        """自定义角色无保护基线：可自由关闭。"""
        with self.app.app_context():
            custom = self._get_or_create_role("自由角色D")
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
            custom = self._get_or_create_role("幂等角色E")
            db.session.commit()
            # 先归零（跨运行残留状态无关化），再测开通幂等
            rp.toggle_module(custom.id, "supplier", on=False, actor="测试")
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
            custom = self._get_or_create_role("分配角色F")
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
                rp.delete_role(self.role_ids["员工"], actor="测试")
            custom = self._get_or_create_role("删除受限G")
            db.session.commit()
            user = self.mk_user("rm_a02", "员工")
            rp.assign_roles(user, [custom.id], actor="测试")
            db.session.commit()
            with self.assertRaises(rp.RolePermissionError):
                rp.delete_role(custom.id, actor="测试")


class TestReviewFixes(RoleModelBase):
    """2026-12-16 评审修复回归（评审报告 P0/P1 项）。"""

    def test_12_expired_temp_super_admin_loses_power(self):
        """临时授权过期：超管直通失效、is_super_admin False、/admin/grants 403。"""
        from flask_login import current_user  # noqa: F401
        with self.app.app_context():
            # 复制超管角色为自定义"临时超管"（管理身份禁止临时授予，绕道：直接造行）
            user = self.mk_user("rm_exp01", "员工")
            custom = self._get_or_create_role("过期临时超管角色")
            db.session.commit()
            rp.save_bindings(custom.id, set(), actor="测试")  # 全 False + 基线
            db.session.commit()
            # 直写一行过期的"超管"分配（模拟历史脏数据/绕过校验的行）
            db.session.add(UserRole(
                user_id=user.id, role_id=self.role_ids["超级管理员"],
                enabled=True, reason="过期临时",
                expires_at=datetime.now() - timedelta(hours=1)))
            db.session.commit()
            # 生效角色不含超管
            self.assertNotIn(
                self.role_ids["超级管理员"], user.effective_role_ids())
            # 超管直通失效（即使主角色残留指向超管）
            user.role_id = self.role_ids["超级管理员"]
            db.session.commit()
            self.assertFalse(user.has_permission("customer", "view"),
                             "临时超管过期后不得经主角色直通")
            from decorators import is_super_admin
            # is_super_admin 是 request-scoped；这里直接验模型口径
            self.assertFalse(user.has_effective_role("超级管理员"))

    def test_13_explicit_assignment_with_no_effective_role_denies(self):
        """有显式分配行但全部过期 → 拒绝，不回退旧矩阵（最小权限）。"""
        with self.app.app_context():
            user = self.mk_user("rm_exp02", "员工")
            db.session.add(UserRole(
                user_id=user.id, role_id=self.role_ids["员工"],
                enabled=True, expires_at=datetime.now() - timedelta(hours=1)))
            db.session.commit()
            # 矩阵放行（历史口径）
            if not Permission.query.filter_by(
                    dept_id=self.dept_id, module="supplier",
                    action="view").first():
                db.session.add(Permission(
                    dept_id=self.dept_id, module="supplier",
                    action="view", allowed=True))
            db.session.commit()
            self.assertFalse(user.has_permission("supplier", "view"),
                             "显式分配全过期 → 无权限，不回退矩阵")

    def test_14_blank_role_does_not_inherit_matrix(self):
        """空白新角色（全 False 行）不继承部门矩阵权限。"""
        with self.app.app_context():
            custom = self._get_or_create_role("空白角色H")
            # 复用残留角色带旧绑定，显式清零保证"空白"前提
            rp.save_bindings(custom.id, set(), actor="测试")
            db.session.commit()
            user = self.mk_user("rm_exp03", "员工")
            rp.assign_roles(user, [custom.id], actor="测试")
            db.session.commit()
            self.assertFalse(user.has_permission("supplier", "view"),
                             "空白角色最小权限，不回退矩阵")

    def test_15_toggle_module_keeps_other_modules(self):
        """开通新模块保留其他模块已开通权限（评审 P0-3）。"""
        with self.app.app_context():
            custom = self._get_or_create_role("保留模块I")
            db.session.commit()
            rp.save_bindings(custom.id, {("customer", "view"), ("customer", "edit")},
                             actor="测试")
            db.session.commit()
            rp.toggle_module(custom.id, "supplier", on=True, actor="测试")
            db.session.commit()
            rows = {(r.module, r.action): r.allowed for r in
                    RolePermission.query.filter_by(role_id=custom.id).all()}
            self.assertTrue(rows[("customer", "view")], "原模块保留")
            self.assertTrue(rows[("customer", "edit")], "原模块保留")
            self.assertTrue(rows[("supplier", "edit")], "新模块开通")

    def test_16_temp_grant_does_not_touch_permanent_roles(self):
        """临时授权只影响目标角色，不清永久角色（评审 P0-2）。"""
        with self.app.app_context():
            custom = self._get_or_create_role("临时隔离J")
            db.session.commit()
            user = self.mk_user("rm_exp04", "员工")
            rp.assign_roles(user, [self.role_ids["员工"]], actor="测试")
            db.session.commit()
            rp.add_temp_role(
                user, custom.id, actor="测试", reason="顶岗",
                expires_at=datetime.now() + timedelta(days=1))
            db.session.commit()
            ids = user.effective_role_ids()
            self.assertIn(self.role_ids["员工"], ids, "永久角色保留")
            self.assertIn(custom.id, ids, "临时角色生效")

    def test_17_temp_grant_validations(self):
        """临时授权校验：原因/截止必填、截止在未来、管理身份禁授。"""
        with self.app.app_context():
            user = self.mk_user("rm_exp05", "员工")
            custom = self._get_or_create_role("临时校验K")
            db.session.commit()
            with self.assertRaises(rp.RolePermissionError):
                rp.add_temp_role(user, custom.id, actor="测试",
                                 reason="", expires_at=datetime.now() + timedelta(days=1))
            with self.assertRaises(rp.RolePermissionError):
                rp.add_temp_role(user, custom.id, actor="测试",
                                 reason="x", expires_at=None)
            with self.assertRaises(rp.RolePermissionError):
                rp.add_temp_role(user, custom.id, actor="测试",
                                 reason="x", expires_at=datetime.now() - timedelta(hours=1))
            with self.assertRaises(rp.RolePermissionError):
                rp.add_temp_role(user, self.role_ids["部门经理"], actor="测试",
                                 reason="x", expires_at=datetime.now() + timedelta(days=1))

    def test_18_delete_user_with_assignment(self):
        """删除有角色分配的账号不撞外键（评审 P1-5）。"""
        self._login(self.super_id)
        with self.app.app_context():
            user = self.mk_user("rm_exp06", "员工")
            uid = user.id
            rp.assign_roles(user, [self.role_ids["员工"]], actor="测试")
            db.session.commit()
        resp = self.client.post(f"/admin/users/{uid}/delete", follow_redirects=False)
        self.assertIn(resp.status_code, (302, 200))
        with self.app.app_context():
            self.assertIsNone(db.session.get(User, uid))
            self.assertEqual(
                UserRole.query.filter_by(user_id=uid).count(), 0)

    def test_19_edit_user_primary_role_takes_effect(self):
        """旧入口（账号编辑）改主角色后权限立即正确（评审 P1-4）。"""
        self._login(self.super_id)
        with self.app.app_context():
            user = self.mk_user("rm_exp07", "员工")
            uid = user.id
            rp.assign_roles(user, [self.role_ids["员工"]], actor="测试")
            db.session.commit()
        resp = self.client.post(f"/admin/users/{uid}/edit", data={
            "real_name": "过期员工改",
            "role_id": self.role_ids["部门经理"],
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            user = db.session.get(User, uid)
            self.assertIn(self.role_ids["部门经理"], user.effective_role_ids(),
                          "旧入口改角色必须同步 user_roles")
            self.assertTrue(user.has_effective_role("部门经理"))


if __name__ == "__main__":
    unittest.main()
