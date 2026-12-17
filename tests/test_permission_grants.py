"""T5：超管授权点下发（D96 / 客户 2026-12-08 A1 裁定）。

覆盖客户裁定要求的**写入链路**：`permission_grants` 原先只有读取路径，超管
"给其他参与人员授予权限"系统里做不到。本文件锁以下行为：

1. 授予后该账号**立刻**具备该授权点 —— 断言用的是真实
   `utils/context_factory.build_permission_context`（不是服务层自说自话），
   并额外用真实路由 `/customers/export` 做端到端验证（T5 验收门）；
2. 撤销立刻失效；过期授权不生效，且 `effective_grants` 与 `context_factory`
   **两侧口径一致**（边界值也一起锁住）；
3. 非法 `code` 拒绝；非超管 HTTP 写入 403，服务层拒绝不写授权表但写拒绝审计
   （服务层 + 路由层各测一遍）；
4. 重复授予幂等：唯一约束下**只有一行**，续期/改备注走更新；
5. 授予与撤销都在 `op_logs` 留痕（操作人、对象、授权点、有效期、原值→新值、时间）。

蓝图接线：`app.py` 尚未注册 `blueprints.grants`（T2 正在改同一个文件），
本测试按 Lead 给的接入方式**自行注册**，等价于最终 `app.py` 里那两行。
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_t5_grants")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from blueprints.grants import bp as grants_bp  # noqa: E402
from domain.context import (GM, MANAGER, STAFF, SUPER,  # noqa: E402
                            PermissionCode)
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer, Dept, OpLog, Permission, PermissionGrant, Role, User,
)
from services import crm_agent_service  # noqa: E402
from services import permission_grant_service as svc  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402

DEPT_A = "T5授权甲部"
CODE = PermissionCode.CUSTOMER_EXPORT
AGENT_CODE = "agent.customer_agent"


class PermissionGrantBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        # app.py 已正式注册 grants 蓝图（Lead 2026-12-08 接入）；这里仅在缺省时补注册，
        # 保证测试既能在「已接入」的应用上跑，也不会重复注册报错。
        if "grants" not in cls.app.blueprints:
            cls.app.register_blueprint(grants_bp)

        with cls.app.app_context():
            init_db()

            roles = {}
            for name in ("员工", "部门经理", "总经理", "超级管理员"):
                role = Role.query.filter_by(name=name).first()
                if role is None:
                    role = Role(name=name)
                    db.session.add(role)
                    db.session.flush()
                roles[name] = role

            dept = Dept.query.filter_by(name=DEPT_A).first()
            if dept is None:
                dept = Dept(name=DEPT_A, dept_type="sales", sort=195)
                db.session.add(dept)
                db.session.flush()
            for module in ("customer", "dept"):
                for action in ("view", "edit"):
                    exists = Permission.query.filter_by(
                        dept_id=dept.id, module=module, action=action).first()
                    if exists is None:
                        db.session.add(Permission(dept_id=dept.id, module=module,
                                                  action=action, allowed=True))
            db.session.commit()

            def _user(username, real_name, role_name):
                user = User.query.filter_by(username=username).first()
                if user is None:
                    user = User(username=username, real_name=real_name,
                                password_hash="x", status="启用")
                    db.session.add(user)
                user.dept_id = dept.id
                user.role_id = roles[role_name].id
                user.must_change_password = False
                db.session.commit()
                return user

            cls.super = _user("t5_super", "T5超管", "超级管理员")
            cls.super2 = _user("t5_super2", "T5超管乙", "超级管理员")
            cls.gm = _user("t5_gm", "T5总经理", "总经理")
            cls.mgr = _user("t5_mgr", "T5甲部经理", "部门经理")
            cls.staff = _user("t5_staff", "T5员工", "员工")
            cls.staff2 = _user("t5_staff2", "T5员工乙", "员工")
            cls.ids = {key: getattr(cls, key).id for key in
                       ("super", "super2", "gm", "mgr", "staff", "staff2")}
            cls.dept_id = dept.id

            # 授权点跨用例不残留：本文件从"零授权点"基线出发
            PermissionGrant.query.filter(
                PermissionGrant.subject_type == "user",
                PermissionGrant.subject_id.in_(list(cls.ids.values())),
            ).delete(synchronize_session=False)
            db.session.commit()

    def setUp(self):
        with self.app.app_context():
            self._reset_grants_and_audit()
        self.super_client = self._client(self.ids["super"])

    def tearDown(self):
        with self.app.app_context():
            self._reset_grants_and_audit()

    @classmethod
    def _reset_grants_and_audit(cls):
        """每个用例从"零授权点、零授权审计"出发（授权点跨用例不残留）。"""
        subject_ids = [str(value) for value in cls.ids.values()]
        PermissionGrant.query.filter(
            PermissionGrant.subject_type == "user",
            PermissionGrant.subject_id.in_(list(cls.ids.values())),
        ).delete(synchronize_session=False)
        OpLog.query.filter(
            OpLog.object_type == svc.OBJECT_TYPE,
            OpLog.object_id.in_(subject_ids),
        ).delete(synchronize_session=False)
        db.session.commit()

    def _client(self, uid):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
        return client

    # ---------------- 查询帮手（都在 app_context 内调用） ----------------

    def _user(self, key):
        return db.session.get(User, self.ids[key])

    def _grant_rows(self, key="staff"):
        return PermissionGrant.query.filter_by(
            subject_type="user", subject_id=self.ids[key]).all()

    def _audit_logs(self, key="staff"):
        return (OpLog.query
                .filter(OpLog.object_type == svc.OBJECT_TYPE,
                        OpLog.object_id == str(self.ids[key]))
                .order_by(OpLog.id).all())

    def _export_status(self, key):
        return self._client(self.ids[key]).get("/customers/export").status_code


class GrantEffectTest(PermissionGrantBase):
    """授予/撤销/过期：真实 context_factory + 真实路由的端到端效果。"""

    def setUp(self):
        # D98 起导出随可见性：清掉本类造的客户，避免上一个用例的可见客户串场。
        with self.app.app_context():
            Customer.query.filter(
                Customer.customer_no.like("D4PG-%")
            ).delete(synchronize_session=False)
            db.session.commit()

    def test_01_grant_takes_effect_in_real_context_factory(self):
        with self.app.app_context():
            user = self._user("staff")
            self.assertFalse(build_permission_context(user).has_grant(CODE),
                             "基线：未授予时不该有该授权点")
            svc.grant(self.ids["staff"], CODE, actor=self._user("super"))
            ctx = build_permission_context(user)
            self.assertTrue(ctx.has_grant(CODE), "授予后 context_factory 必须能读到")
            # 口径一致：个人授权点集合 == 上下文里的授权点集合
            self.assertEqual(svc.effective_grants(self.ids["staff"]), set(ctx.grants))
            self.assertEqual(ctx.grants, {CODE})

    def test_02_export_follows_visibility_not_grant(self):
        """D98：私有客户“能看就能导”，授权点不再是导出的前提。"""
        self.assertEqual(self._export_status("staff"), 403, "没有可见客户时导出 403")
        with self.app.app_context():
            Customer.query.filter_by(customer_no="D4PG-EXPORT-001").delete()
            db.session.add(Customer(
                customer_no="D4PG-EXPORT-001", name="D4 授权导出客户",
                std_name="D4 授权导出客户", owner_id=self.ids["staff"],
                status="合作中", stage="线索", pool_status="private",
            ))
            db.session.commit()
            self.assertEqual(svc.effective_grants(self.ids["staff"]), set(),
                             "本用例不依赖任何授权点")
        resp = self._client(self.ids["staff"]).get("/customers/export")
        self.assertEqual(resp.status_code, 200, "有可见客户即可导出")
        self.assertGreater(len(resp.data), 0, "应返回真实的 xlsx 字节")
        self.assertEqual(self._export_status("staff2"), 403, "不可见的人仍不可导")

    def test_03_export_lost_when_visibility_lost(self):
        """D98：失去可见性（客户转给别人）后导出立即 403。"""
        with self.app.app_context():
            Customer.query.filter_by(customer_no="D4PG-EXPORT-002").delete()
            customer = Customer(
                customer_no="D4PG-EXPORT-002", name="D4 可见性导出客户",
                std_name="D4 可见性导出客户", owner_id=self.ids["staff"],
                status="合作中", stage="线索", pool_status="private",
            )
            db.session.add(customer)
            db.session.commit()
            customer_id = customer.id
        self.assertEqual(self._export_status("staff"), 200)
        with self.app.app_context():
            row = db.session.get(Customer, customer_id)
            row.owner_id = self.ids["staff2"]
            db.session.commit()
        self.assertEqual(self._export_status("staff"), 403, "失去可见性后导出 403")

    def test_04_expired_grant_does_not_take_effect_both_sides(self):
        """过期过滤：effective_grants 与 context_factory 同口径（含边界值）。"""
        now = datetime.now()
        until = now + timedelta(days=30)
        with self.app.app_context():
            user = self._user("staff")
            svc.grant(self.ids["staff"], CODE, expires_at=until, actor=self._user("super"))
            self.assertTrue(build_permission_context(user, _now=now).has_grant(CODE))
            self.assertIn(CODE, svc.effective_grants(self.ids["staff"], now=now))
            # 到期后（now == expire_at 也是失效，两侧都用严格大于）
            for moment in (until, until + timedelta(seconds=1)):
                self.assertFalse(build_permission_context(user, _now=moment).has_grant(CODE),
                                 f"context_factory 在 {moment} 应已失效")
                self.assertNotIn(CODE, svc.effective_grants(self.ids["staff"], now=moment),
                                 f"effective_grants 在 {moment} 应已失效")
            # 台账仍保留行，但状态是「已过期」，不再是有效授权
            row = svc.list_grants(self.ids["staff"], now=until + timedelta(seconds=1))[0]
            self.assertEqual(row["status"], "已过期")
            self.assertFalse(row["effective"])

        # 真落到过去（模拟"授权放久了"）：路由也立刻收回权限
        with self.app.app_context():
            record = self._grant_rows()[0]
            record.expire_at = now - timedelta(hours=1)
            db.session.commit()
        self.assertEqual(self._export_status("staff"), 403)

    def test_05_super_admin_grants_are_never_needed(self):
        """有意翻转 + 理由改写：2026-12-08 之后的超管授权点语义。

        原用例 ``test_05_super_admin_grants_are_never_read`` 断言的是旧口径
        「`has_grant` 对 super 恒为 False，故下发到超管无意义」。新口径（同日客户
        裁定「超管参与业务且拥有最高权限」）分两件事：
          1. `has_grant` 对 super **恒返回 True**（无需逐项授权）；
          2. 向超管账号下发仍**拒绝** —— 理由不再是「has_grant 恒 False」，而是
             「超管已拥有全部权限，逐项下发无意义且会造成假状态」。
        """
        with self.app.app_context():
            ctx = build_permission_context(self._user("super"))
            self.assertEqual(ctx.role, SUPER)
            # （1）context_factory 仍不为超管加载 grants（性能短路），
            #     但 has_grant 不再依赖 grants 集合。
            self.assertEqual(ctx.grants, frozenset())
            self.assertTrue(ctx.has_grant(CODE), "has_grant 对 super 恒为 True")
            # （2）下发仍拒绝，理由已改写
            with self.assertRaises(svc.PermissionDenied) as caught:
                svc.grant(self.ids["super"], CODE, actor=self._user("super"))
            self.assertIn("超管已拥有全部权限", str(caught.exception))
            self.assertIn("假状态", str(caught.exception))
            self.assertIn("不能修改自己的授权", str(caught.exception))
            self.assertEqual(self._grant_rows("super"), [],
                             "拒绝下发到超管，不得留下'显示生效、实际不读'的假行")
            denied = self._audit_logs("super")[-1]
            self.assertEqual(denied.result, "拒绝")
            self.assertIn("不能修改自己的授权", denied.detail)


class GrantValidationTest(PermissionGrantBase):
    """非法输入与非超管：拒绝且零写库。"""

    def test_01_illegal_code_rejected_with_zero_writes(self):
        with self.app.app_context():
            before_rows = PermissionGrant.query.count()
            before_logs = OpLog.query.count()
            for bad in ("customer.hack", "CUSTOMER.EXPORT", "admin", "", None, 12345,
                        "任意中文字符串", "customer.export; drop table"):
                with self.assertRaises(svc.ValidationError, msg=repr(bad)):
                    svc.grant(self.ids["staff"], bad, actor=self._user("super"))
            self.assertEqual(PermissionGrant.query.count(), before_rows,
                             "非法编码不得写库")
            self.assertEqual(OpLog.query.count(), before_logs,
                             "非法编码不得留痕（参数都没通过校验）")

    def test_02_non_super_denied_at_service_layer_with_zero_writes(self):
        with self.app.app_context():
            before_rows = PermissionGrant.query.count()
            before_logs = OpLog.query.count()
            for key in ("gm", "mgr", "staff"):
                actor = self._user(key)
                with self.assertRaises(svc.PermissionDenied, msg=key):
                    svc.grant(self.ids["staff"], CODE, actor=actor)
                with self.assertRaises(svc.PermissionDenied, msg=key):
                    svc.revoke(self.ids["staff"], CODE, actor=actor)
            with self.assertRaises(svc.PermissionDenied, msg="无操作人（无请求上下文）"):
                svc.grant(self.ids["staff"], CODE)
            self.assertEqual(PermissionGrant.query.count(), before_rows,
                             "拒绝请求不得写授权表")
            self.assertEqual(
                OpLog.query.count(), before_logs + 7,
                "非超管的 6 次写入尝试 + 1 次无操作人尝试均须留拒绝审计",
            )

    def test_03_non_super_http_403_with_zero_writes(self):
        """总经理/部门经理/员工访问下发接口：403，且库里零变化（不靠隐藏按钮）。"""
        with self.app.app_context():
            before_rows = PermissionGrant.query.count()
            before_logs = OpLog.query.count()
        urls = [
            ("get", f"/admin/grants", None),
            ("get", f"/admin/grants/{self.ids['staff']}", None),
            ("post", f"/admin/grants/{self.ids['staff']}/grant",
             {"permission_code": CODE}),
            ("post", f"/admin/grants/{self.ids['staff']}/revoke",
             {"permission_code": CODE}),
            ("post", f"/admin/grants/{self.ids['staff']}/save",
             {"permission_code": [CODE]}),
        ]
        for key in ("gm", "mgr", "staff"):
            client = self._client(self.ids[key])
            for method, url, data in urls:
                resp = getattr(client, method)(url, data=data or {})
                self.assertEqual(resp.status_code, 403, f"{key} {method} {url}")
        with self.app.app_context():
            self.assertEqual(PermissionGrant.query.count(), before_rows)
            self.assertEqual(OpLog.query.count(), before_logs, "被拒请求不得留痕/写库")

    def test_04_anonymous_redirected_to_login(self):
        client = self.app.test_client()
        resp = client.get("/admin/grants")
        self.assertIn(resp.status_code, (302, 401), "未登录不得进入授权点页面")

    def test_05_unknown_user_and_bad_id_rejected(self):
        with self.app.app_context():
            for bad in (10 ** 8, "abc", None):
                with self.assertRaises(svc.ValidationError):
                    svc.grant(bad, CODE, actor=self._user("super"))

    def test_06_invalid_expiry_rejected(self):
        with self.app.app_context():
            actor = self._user("super")
            for bad in ("昨天", "2026-13-45", "not-a-date"):
                with self.assertRaises(svc.ValidationError, msg=repr(bad)):
                    svc.grant(self.ids["staff"], CODE, expires_at=bad, actor=actor)
            # 已经过去的时间不得落库（否则一落库就是死授权）
            with self.assertRaises(svc.ValidationError):
                svc.grant(self.ids["staff"], CODE,
                          expires_at=datetime.now() - timedelta(days=1), actor=actor)
            self.assertEqual(self._grant_rows(), [])


class GrantIdempotencyTest(PermissionGrantBase):
    """重复授予幂等：一行 + 更新，不新增。"""

    def test_01_repeat_grant_updates_single_row(self):
        later = datetime.now() + timedelta(days=60)
        with self.app.app_context():
            actor = self._user("super")
            svc.grant(self.ids["staff"], CODE, actor=actor)
            self.assertEqual(len(self._grant_rows()), 1)
            svc.grant(self.ids["staff"], CODE, expires_at=later,
                      note="续期到年底", actor=actor)
            rows = self._grant_rows()
            self.assertEqual(len(rows), 1, "同用户同授权点只能有一行（唯一约束）")
            self.assertEqual(rows[0].expire_at, later)
            self.assertTrue(rows[0].enabled)
            self.assertEqual(rows[0].granted_by, self.ids["super"])
            # 完全相同入参再授予一次：仍然一行
            svc.grant(self.ids["staff"], CODE, expires_at=later, actor=actor)
            self.assertEqual(len(self._grant_rows()), 1)

    def test_02_revoke_then_regrant_reuses_row(self):
        with self.app.app_context():
            actor = self._user("super")
            svc.grant(self.ids["staff"], CODE, actor=actor)
            row_id = self._grant_rows()[0].id
            svc.revoke(self.ids["staff"], CODE, actor=actor)
            self.assertFalse(self._grant_rows()[0].enabled, "撤销是软撤销，保留历史行")
            svc.grant(self.ids["staff"], CODE, actor=actor)
            rows = self._grant_rows()
            self.assertEqual(len(rows), 1, "再次授予复用同一行，不产生重复")
            self.assertEqual(rows[0].id, row_id)
            self.assertTrue(rows[0].enabled)
            self.assertEqual(svc.effective_grants(self.ids["staff"]), {CODE})

    def test_03_multiple_codes_are_independent_rows(self):
        with self.app.app_context():
            actor = self._user("super")
            svc.grant(self.ids["staff"], CODE, actor=actor)
            svc.grant(self.ids["staff"], PermissionCode.CUSTOMER_FOLLOWUP, actor=actor)
            svc.grant(self.ids["staff"], AGENT_CODE, actor=actor)
            self.assertEqual(len(self._grant_rows()), 3)
            self.assertEqual(
                svc.effective_grants(self.ids["staff"]),
                {CODE, PermissionCode.CUSTOMER_FOLLOWUP, AGENT_CODE})
            # 撤销其中一项不影响其余
            svc.revoke(self.ids["staff"], CODE, actor=actor)
            self.assertEqual(
                svc.effective_grants(self.ids["staff"]),
                {PermissionCode.CUSTOMER_FOLLOWUP, AGENT_CODE})

    def test_04_grants_do_not_leak_to_other_user(self):
        with self.app.app_context():
            svc.grant(self.ids["staff"], CODE, actor=self._user("super"))
            self.assertEqual(self._grant_rows("staff2"), [])
            self.assertEqual(svc.effective_grants(self.ids["staff2"]), set())


class GrantAuditTest(PermissionGrantBase):
    """授予/撤销都在 op_logs 留痕（AGENTS §2.6「授权调整」）。"""

    def test_01_grant_and_revoke_leave_audit_rows(self):
        with self.app.app_context():
            actor = self._user("super")
            before = len(self._audit_logs())
            svc.grant(self.ids["staff"], CODE, expires_at="2026-12-31",
                      note="白名单外临时导出", actor=actor)
            logs = self._audit_logs()
            self.assertEqual(len(logs), before + 1)
            log = logs[-1]
            self.assertEqual(log.action, svc.ACTION_GRANT)
            self.assertEqual(log.object_type, svc.OBJECT_TYPE)
            self.assertEqual(log.object_id, str(self.ids["staff"]), "对象=被授权账号")
            self.assertEqual(log.operator, "T5超管", "操作人=超管姓名")
            self.assertIsNotNone(log.created_at, "时间必须落库")
            for needle in (CODE, "T5员工(t5_staff)", "原值：未授予", "新值：生效至",
                           "2026-12-31 23:59:59", "白名单外临时导出"):
                self.assertIn(needle, log.detail, f"审计 detail 缺 {needle}")

            svc.revoke(self.ids["staff"], CODE, note="导出任务结束", actor=actor)
            logs = self._audit_logs()
            self.assertEqual(len(logs), before + 2)
            log = logs[-1]
            self.assertEqual(log.action, svc.ACTION_REVOKE)
            self.assertIn("原值：生效至", log.detail)
            self.assertIn("新值：已撤销", log.detail)
            self.assertIn("导出任务结束", log.detail)

    def test_02_idempotent_call_is_marked_in_audit(self):
        with self.app.app_context():
            actor = self._user("super")
            svc.grant(self.ids["staff"], CODE, actor=actor)
            svc.grant(self.ids["staff"], CODE, actor=actor)  # 完全重复
            logs = self._audit_logs()
            self.assertEqual(len(logs), 2, "每次调用都留痕，便于回答'谁按过这个键'")
            self.assertIn("幂等调用", logs[-1].detail)

    def test_03_revoke_without_existing_grant_does_not_create_row(self):
        with self.app.app_context():
            result = svc.revoke(self.ids["staff"], CODE, actor=self._user("super"))
            self.assertIsNone(result, "从未授予过：不凭空建行")
            self.assertEqual(self._grant_rows(), [])
            logs = self._audit_logs()
            self.assertEqual(len(logs), 1, "但要有留痕，说明有人尝试撤销过")
            self.assertEqual(logs[0].action, svc.ACTION_REVOKE)
            self.assertIn("未授予", logs[0].detail)

    def test_04_audit_isolated_per_target(self):
        with self.app.app_context():
            actor = self._user("super")
            svc.grant(self.ids["staff"], CODE, actor=actor)
            self.assertEqual(len(self._audit_logs("staff")), 1)
            self.assertEqual(self._audit_logs("staff2"), [])


class GrantRouteTest(PermissionGrantBase):
    """界面链路：超管可下发/撤销，页面列出有效授权点；未接线时入口自动隐藏。"""

    def _detail_url(self, uid=None):
        return f"/admin/grants/{uid or self.ids['staff']}"

    def test_01_super_opens_pages(self):
        # 2026-12-16 收敛：/admin/grants 重做为「成员授权」（分配角色）；
        # 个人授权点详情页保留（grant_detail）。
        resp = self.super_client.get("/admin/grants")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("成员授权", body)
        self.assertIn("T5员工", body)

        resp = self.super_client.get(self._detail_url())
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn(svc.label_of(CODE), body)
        self.assertIn(CODE, body)
        self.assertIn("下发 / 续期", body)

    def test_02_save_form_grants_and_revokes(self):
        """勾选式表单：勾选即授予（含有效期），取消勾选即撤销。"""
        resp = self.super_client.post(
            self._detail_url() + "/save",
            data={"permission_code": [CODE],
                  f"expire_{CODE}": "2026-12-31",
                  f"note_{CODE}": "导出白名单外临时开放"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            rows = self._grant_rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].expire_at, datetime(2026, 12, 31, 23, 59, 59))
            self.assertIn("导出白名单外临时开放", self._audit_logs()[-1].detail)
        # 页面把已生效的项勾上，并回填有效期（原样保存不会清掉到期时间）
        body = self.super_client.get(self._detail_url()).get_data(as_text=True)
        self.assertIn(f'value="{CODE}"', body)
        self.assertIn('value="2026-12-31"', body)
        # 取消勾选 → 撤销
        resp = self.super_client.post(self._detail_url() + "/save", data={})
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertFalse(self._grant_rows()[0].enabled)
            self.assertEqual(svc.effective_grants(self.ids["staff"]), set())
            self.assertEqual(self._audit_logs()[-1].action, svc.ACTION_REVOKE)

    def test_03_single_grant_and_revoke_routes(self):
        resp = self.super_client.post(
            self._detail_url() + "/grant",
            data={"permission_code": CODE, "expires_at": "2026-12-31", "note": "单项下发"})
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(svc.effective_grants(self.ids["staff"]), {CODE})
            self.assertEqual(self._audit_logs()[-1].action, svc.ACTION_GRANT)
        # 明细页能看到"当前授权点"里这一行 + 撤销按钮
        body = self.super_client.get(self._detail_url()).get_data(as_text=True)
        self.assertIn("撤销", body)
        self.assertIn(self._detail_url() + "/revoke", body)

        resp = self.super_client.post(self._detail_url() + "/revoke",
                                      data={"permission_code": CODE})
        self.assertEqual(resp.status_code, 302)
        with self.app.app_context():
            self.assertEqual(svc.effective_grants(self.ids["staff"]), set())
            self.assertEqual(self._audit_logs()[-1].action, svc.ACTION_REVOKE)

    def test_04_illegal_code_via_route_is_rejected_without_writes(self):
        resp = self.super_client.post(self._detail_url() + "/grant",
                                      data={"permission_code": "customer.hack"},
                                      follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("未登记的授权点编码", resp.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(self._grant_rows(), [])

    def test_05_admin_page_entry_visible_only_for_super(self):
        """2026-12-17 导航收口：成员授权入口在权限设置顶部页签，随角色显隐。"""
        super_html = self.super_client.get("/admin").get_data(as_text=True)
        self.assertIn('aria-label="权限设置页签"', super_html)
        self.assertRegex(
            super_html, r'href="/admin/grants[^"]*"[^>]*>成员授权<',
            "超管在权限设置页签中看得到成员授权入口",
        )
        mgr_html = self._client(self.ids["mgr"]).get("/admin").get_data(as_text=True)
        self.assertIn('aria-label="权限设置页签"', mgr_html)
        self.assertNotRegex(mgr_html, r'href="/admin/grants[^"]*"[^>]*>成员授权<',
                            "部门经理不显示成员授权（且直达 403）")

    def _extract_nav(self, resp):
        html = resp.get_data(as_text=True)
        return html.split('<nav>', 1)[1].split('</nav>', 1)[0]

    def test_06_admin_page_still_renders_without_blueprint_registered(self):
        """app.py 尚未接入时的安全性：入口变量缺失 → 隐藏，而不是 url_for 崩成 500。

        模拟方式：临时摘掉本蓝图注册的上下文处理器（等价于"蓝图未注册"）。
        Lead 把 `grants` 接进 app.py 后本用例仍然成立（那时无 500 也成立）。
        """
        processors = self.app.template_context_processors[None]
        saved = list(processors)
        processors[:] = [f for f in processors
                         if getattr(f, "__name__", "") != "_nav"]
        try:
            resp = self.super_client.get("/admin")
        finally:
            processors[:] = saved
        self.assertEqual(resp.status_code, 200, "未接线时必须仍能打开 /admin")
        self.assertNotIn("/admin/grants", resp.get_data(as_text=True))

    def test_07_grants_page_404_when_dept_module_off(self):
        """交付裁剪：关掉 dept 模块时直达 URL 404（docs/交付范围-V1.3.md）。"""
        saved = os.environ.get("SHENHUI_OFF_MODULES")
        os.environ["SHENHUI_OFF_MODULES"] = "dept"
        try:
            self.assertEqual(self.super_client.get("/admin/grants").status_code, 404)
            self.assertEqual(self.super_client.get(self._detail_url()).status_code, 404)
        finally:
            if saved is None:
                os.environ.pop("SHENHUI_OFF_MODULES", None)
            else:
                os.environ["SHENHUI_OFF_MODULES"] = saved
        self.assertEqual(self.super_client.get("/admin/grants").status_code, 200)


class GrantCatalogTest(PermissionGrantBase):
    """授权点登记表：17 个 PermissionCode + 显式登记的扩展编码，无自由字符串。"""

    def test_01_catalog_covers_all_domain_codes(self):
        domain_codes = [value for name, value in vars(PermissionCode).items()
                        if not name.startswith("_") and isinstance(value, str)]
        self.assertEqual(len(domain_codes), 17, "V1.3 定义 17 个授权点")
        for code in domain_codes:
            self.assertTrue(svc.is_valid_code(code), code)
            self.assertIn(code, svc.known_codes())
        self.assertEqual(set(svc.known_codes()),
                         set(domain_codes) | {AGENT_CODE})
        self.assertTrue(all(item["label"] for item in svc.catalog()),
                        "每一项都要有中文标签（界面不给裸编码）")

    def test_02_extra_agent_code_is_wired_end_to_end(self):
        """§12.5 智能体授权点：超管下发后，员工的智能体闸门立刻打开。"""
        with self.app.app_context():
            user = self._user("staff")
            self.assertFalse(crm_agent_service.agent_authorized(build_permission_context(user)))
            svc.grant(self.ids["staff"], AGENT_CODE, actor=self._user("super"))
            self.assertTrue(crm_agent_service.agent_authorized(build_permission_context(user)))

    def test_03_catalog_groups_and_labels(self):
        groups = {item["code"]: item["group"] for item in svc.catalog()}
        self.assertEqual(groups[CODE], "客户维护")
        self.assertEqual(groups[AGENT_CODE], "智能体")
        self.assertEqual(svc.label_of(CODE), "导出客户")


if __name__ == "__main__":
    unittest.main(verbosity=2)
