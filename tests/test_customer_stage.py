"""W5a 阶段流转与进展记录专项测试（V1.3 §4 R1-5/R1-6/R1-13/R1-14、§4.5、§八 R5-1~R5-5）。

覆盖派单的 13 项验证中除「迁移三态」外的全部条目（迁移三态在报告里用真实命令
与输出单列：空库 upgrade head / 旧库 upgrade head 含回填 / downgrade -1 后
upgrade head / alembic check）：

1. 阶段六值均可写入；非法值被拒且保持原值。
2. 每次阶段变更写 1 行流水（前后值 / 操作人 / 来源 manual / 原因）。
3. R1-6：协办人改阶段被拒；主负责人成交缺日期或依据被拒；经理代本部门员工允许；
   修改他人已标记的阶段未填原因被拒。
4. R1-13：成交→意向 / 停业→活跃未经经理确认被拒、确认后通过；线索→无效未填原因
   被拒、填了通过且进公共池无效分区（清归属 + 无效区释放原因 + 归属流水）。
5. R1-14：普通改阶段前后 owner_id / dept_id 不变，且不写归属流水。
6. R5-1：缺跟进方式 / 缺内容 / 缺下次时间 / 内容 9 字 → 全部拒绝；10 字 → 通过。
7. R5-2：填写人记录为实际提交人；表单试图指定他人填写人 → 无效。
8. R5-5：更正保留原内容与更正原因（corrected_from 串链）；物理删除被拒（只允许作废）。
9. R5-4：填「已报价」类进展 → 返回升级提示（不落库）；确认后阶段变意向且写流水；
   不确认则阶段不变（进展照常保存）。
10. last_followup_at：新增更晚进展后等于最大时间；作废最新一条后回退到次大值。

环境隔离按 D25／tests/_env.py：``setup_env`` 硬赋值 ``SHENHUI_DATA_DIR`` 到
``runtime_w5a_stage`` 并清污染变量，发生在 ``import app`` 之前。
"""
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_w5a_stage")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from werkzeug.datastructures import MultiDict  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain import customer as rules  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from domain.context import PermissionCode  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerCoOwner, CustomerFollowup,  # noqa: E402
                    CustomerStageHistory, CustomerTransfer, Dept, OpLog,
                    Permission, PermissionGrant, Role, User, set_setting)
from services import customer_service as svc  # noqa: E402
from services import customer_stage_service as stage_svc  # noqa: E402

PREFIX = "W5A-"
FOLLOWUP_MIN = svc.FOLLOWUP_MIN_CONTENT


def valid_payload(**overrides):
    """R5-1 合规的进展提交体（10 字内容 + 方式 + 下次跟进时间）。"""
    payload = {
        "follow_date": date.today().isoformat(),
        "way": "电话",
        "content": "一二三四五六七八九十",
        "next_at": (date.today() + timedelta(days=7)).isoformat(),
    }
    payload.update(overrides)
    return payload


class StageBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
            cls._seed()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise
        cls._seq = 0

    @classmethod
    def tearDownClass(cls):
        try:
            cls._clean()
            db.session.commit()
        finally:
            db.session.remove()
            cls._ctx.pop()

    # ------------------------------------------------------------ 夹具
    @classmethod
    def _clean(cls):
        ids = [row.id for row in Customer.query.filter(
            Customer.name.like(PREFIX + "%")).all()]
        if ids:
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerStageHistory.query.filter(
                CustomerStageHistory.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerCoOwner.query.filter(
                CustomerCoOwner.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        OpLog.query.filter(OpLog.object_id.like("KH-W5A-%")).delete(
            synchronize_session=False)

    @classmethod
    def _seed(cls):
        set_setting("crm_sales_depts", "")
        set_setting("crm_stale_days", "30")
        cls._clean()
        db.session.commit()

        def ensure_role(name):
            row = Role.query.filter_by(name=name).first()
            if not row:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        def ensure_dept(name, sort):
            row = Dept.query.filter_by(name=name).first()
            if not row:
                row = Dept(name=name, sort=sort)
                db.session.add(row)
                db.session.commit()
            for action in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=row.id, module="customer", action=action).first():
                    db.session.add(Permission(
                        dept_id=row.id, module="customer", action=action, allowed=True))
            db.session.commit()
            return row

        cls.staff_role = ensure_role("员工")
        cls.mgr_role = ensure_role("部门经理")
        cls.gm_role = ensure_role("总经理")
        cls.super_role = ensure_role("超级管理员")
        cls.dept1 = ensure_dept("W5A销售一部", 71)
        cls.dept2 = ensure_dept("W5A销售二部", 72)

        def user(username, name, role_id, dept):
            row = User.query.filter_by(username=username).first()
            if row is None:
                row = User(username=username, real_name=name, dept_id=dept.id,
                           role_id=role_id, password_hash="x", status="启用",
                           must_change_password=False)
                db.session.add(row)
            row.dept_id = dept.id
            row.role_id = role_id
            db.session.commit()
            return row

        cls.owner_a = user("w5a_owner_a", "W5A主负责人甲", cls.staff_role.id, cls.dept1)
        cls.owner_b = user("w5a_owner_b", "W5A员工乙", cls.staff_role.id, cls.dept1)
        cls.co_user = user("w5a_co", "W5A协办丙", cls.staff_role.id, cls.dept1)
        cls.mgr1 = user("w5a_mgr1", "W5A一部经理", cls.mgr_role.id, cls.dept1)
        cls.mgr2 = user("w5a_mgr2", "W5A二部经理", cls.mgr_role.id, cls.dept2)
        cls.gm = user("w5a_gm", "W5A总经理", cls.gm_role.id, cls.dept1)
        cls.super_user = user("w5a_super", "W5A超管", cls.super_role.id, cls.dept1)
        cls.no_grant = user("w5a_no_grant", "W5A未授权员工", cls.staff_role.id, cls.dept1)

        # R5-5：一线人员更正/作废改为可配置授权点；夹具给老员工补授权，
        # 保留原有 R5-5 用例语义；`no_grant` 用于验证未授权即拒绝。
        for row in (cls.owner_a, cls.owner_b, cls.co_user):
            for code in (PermissionCode.CUSTOMER_FOLLOWUP_CORRECT,
                         PermissionCode.CUSTOMER_FOLLOWUP_VOID):
                exists = PermissionGrant.query.filter_by(
                    subject_type="user", subject_id=row.id,
                    permission_code=code,
                ).first()
                if exists is None:
                    db.session.add(PermissionGrant(
                        subject_type="user", subject_id=row.id,
                        permission_code=code, enabled=True,
                        granted_by=cls.super_user.id,
                    ))
        db.session.commit()

    # ------------------------------------------------------------ 工具
    def customer(self, owner=None, stage=rules.STAGE_DEFAULT, with_coowner=None,
                 dept=None):
        type(self)._seq += 1
        seq = type(self)._seq
        owner = owner if owner is not None else self.owner_a
        customer = Customer(
            customer_no=f"KH-W5A-{seq:04d}",
            name=f"{PREFIX}客户{seq:04d}",
            std_name=f"{PREFIX}客户{seq:04d}",
            type="企业",
            stage=stage,
            owner_id=owner.id,
            owner_name=owner.real_name,
            dept_id=(dept or owner.dept_id),
            pool_status=pool_rules.PRIVATE,
            is_deleted=False,
        )
        db.session.add(customer)
        db.session.flush()
        if with_coowner is not None:
            db.session.add(CustomerCoOwner(
                customer_id=customer.id, user_id=with_coowner.id,
                status="active", added_at=datetime.now()))
        db.session.commit()
        return customer

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def history(self, cid):
        return (CustomerStageHistory.query.filter_by(customer_id=cid)
                .order_by(CustomerStageHistory.id).all())

    def transfers(self, cid):
        return CustomerTransfer.query.filter_by(customer_id=cid).count()

    def _login(self, username):
        """登录态注入（本类长驻 app context，先清 Flask-Login 在 g 上的缓存）。"""
        from flask import g

        g.pop("_login_user", None)
        row = User.query.filter_by(username=username).one()
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(row.id)
            sess["_fresh"] = True
        return client

    def followups(self, cid, active_only=True):
        query = CustomerFollowup.query.filter_by(customer_id=cid)
        if active_only:
            query = query.filter(CustomerFollowup.status == "active")
        return query.order_by(CustomerFollowup.id).all()


# ------------------------------------------------------------------ 1. 阶段六值
class TestStageValues(StageBase):
    def test_01_six_values_write_and_illegal_rejected(self):
        """TC-P0-06-001：六值均可写入；非法值被拒且保持原值。"""
        cases = [
            (rules.STAGE_DEFAULT, {}),
            (rules.STAGE_INTENT, {}),
            (rules.STAGE_DEAL, {"deal_date": "2026-12-01", "basis": "已签合同"}),
            (rules.STAGE_LOST, {}),
            (rules.STAGE_CLOSED, {}),
            (rules.STAGE_INVALID, {"reason": "客户无需求"}),
        ]
        for target, kwargs in cases:
            customer = self.customer()
            history = stage_svc.change_stage(customer, target, self.owner_a, **kwargs)
            fresh = self.fresh(customer.id)
            self.assertEqual(fresh.stage, target, f"阶段 {target} 应写入")
            if target == rules.STAGE_DEFAULT:
                self.assertIsNone(history, "目标=当前阶段是幂等操作，不写流水")
                self.assertEqual(self.history(customer.id), [])
            else:
                self.assertIsNotNone(history)

        customer = self.customer()
        with self.assertRaises(stage_svc.StageError):
            stage_svc.change_stage(customer, "狐狸", self.owner_a)
        self.assertEqual(self.fresh(customer.id).stage, rules.STAGE_DEFAULT,
                         "非法值必须被拒且保持原值")
        self.assertEqual(self.history(customer.id), [], "被拒的非法值不得写流水")

    def test_02_history_row_carries_from_to_operator_source_reason(self):
        """TC-P0-06-002：阶段变更写 1 行流水，含前后值/操作人/来源/原因。"""
        customer = self.customer()
        stage_svc.change_stage(customer, rules.STAGE_INTENT, self.owner_a,
                               reason="业务洽谈推进")
        rows = self.history(customer.id)
        self.assertEqual(len(rows), 1, "每次变更只写 1 行")
        row = rows[0]
        self.assertEqual((row.from_stage, row.to_stage), ("线索", "意向"))
        self.assertEqual(row.operator_id, self.owner_a.id)
        self.assertEqual(row.operator_name, self.owner_a.real_name)
        self.assertEqual(row.source, "manual", "§4.5：一期 source 固定 manual")
        self.assertEqual(row.reason, "业务洽谈推进")
        self.assertIsNotNone(row.created_at, "流水必须记录时间")
        self.assertTrue(OpLog.query.filter_by(
            action="阶段变更", object_id=customer.customer_no).count())
        # 详情页能看出前后值（阶段流水表）
        body = self._login("w5a_owner_a").get(
            f"/customers/{customer.id}").get_data(as_text=True)
        self.assertIn("客户阶段", body)
        self.assertIn("线索", body)
        self.assertIn("意向", body)
        self.assertIn("业务洽谈推进", body)


# ------------------------------------------------------------------ 3. R1-6
class TestR16DealAndPermissions(StageBase):
    def test_03_deal_requires_date_and_basis(self):
        customer = self.customer()
        with self.assertRaises(stage_svc.StageError) as ctx:
            stage_svc.change_stage(customer, rules.STAGE_DEAL, self.owner_a,
                                   basis="已签合同")
        self.assertIn("成交日期", str(ctx.exception))
        with self.assertRaises(stage_svc.StageError) as ctx:
            stage_svc.change_stage(customer, rules.STAGE_DEAL, self.owner_a,
                                   deal_date="2026-12-01")
        self.assertIn("判定依据", str(ctx.exception))
        self.assertEqual(self.fresh(customer.id).stage, "线索")
        self.assertEqual(self.history(customer.id), [])

        stage_svc.change_stage(customer, rules.STAGE_DEAL, self.owner_a,
                               deal_date="2026-12-01", basis="已签合同")
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.stage, "成交")
        self.assertEqual(fresh.last_deal_date, date(2026, 12, 1),
                         "成交时写入 last_deal_date")

    def test_04_coowner_and_stranger_cannot_change_stage(self):
        """TC-P0-06-006：协办人直连阶段变更 → 拒绝，stage 不变、无流水。

        末尾的超管一段为有意翻转：原断言「超管不参与业务动作」编码的是
        2026-12-08 之前的旧口径；按该日客户裁定「超管参与业务、拥有最高权限、
        不受部门限制」，超管变更阶段成功。
        """
        customer = self.customer(with_coowner=self.co_user)
        for actor in (self.co_user, self.owner_b):
            with self.assertRaises(stage_svc.StagePermissionError):
                stage_svc.change_stage(customer, rules.STAGE_INTENT, actor)
        self.assertEqual(self.fresh(customer.id).stage, "线索")
        self.assertEqual(self.history(customer.id), [])
        # 超管允许（有意翻转：原断言「超管不参与业务动作」编码的是 2026-12-08
        # 之前的旧口径；该日客户裁定「超管参与业务、拥有最高权限、不受部门限制」）
        stage_svc.change_stage(customer, rules.STAGE_INTENT, self.super_user)
        self.assertEqual(self.fresh(customer.id).stage, "意向")
        self.assertEqual(len(self.history(customer.id)), 1)

    def test_05_manager_marks_deal_for_employee_with_reason(self):
        """R1-6：部门经理可代本部门员工标记（他人已标记阶段须填原因）。"""
        customer = self.customer(owner=self.owner_a)
        stage_svc.change_stage(customer, rules.STAGE_DEAL, self.mgr1,
                               reason="代员工标记成交", deal_date="2026-12-02",
                               basis="客户已付定金")
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.stage, "成交")
        self.assertEqual(fresh.owner_id, self.owner_a.id, "经理代标记不改归属")
        rows = self.history(customer.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].operator_id, self.mgr1.id)
        self.assertEqual(rows[0].reason, "代员工标记成交")
        # 跨部门经理不行
        customer2 = self.customer(owner=self.owner_a)
        with self.assertRaises(stage_svc.StagePermissionError):
            stage_svc.change_stage(customer2, rules.STAGE_DEAL, self.mgr2,
                                   reason="跨部门", deal_date="2026-12-02",
                                   basis="越权")

    def test_06_reason_required_when_modifying_others_marked_stage(self):
        """R1-6：修改他人已标记的阶段未填原因 → 拒绝；填了 → 通过。"""
        customer = self.customer(owner=self.owner_a)
        stage_svc.change_stage(customer, rules.STAGE_INTENT, self.owner_a,
                               reason="主负责人标记意向")
        with self.assertRaises(stage_svc.StageError) as ctx:
            stage_svc.change_stage(customer, rules.STAGE_DEAL, self.mgr1,
                                   deal_date="2026-12-03", basis="已签合同")
        self.assertIn("原因", str(ctx.exception))
        self.assertEqual(self.fresh(customer.id).stage, "意向")
        self.assertEqual(len(self.history(customer.id)), 1, "被拒不得写流水")

        stage_svc.change_stage(customer, rules.STAGE_DEAL, self.mgr1,
                               reason="经理代标记成交", deal_date="2026-12-03",
                               basis="已签合同")
        self.assertEqual(self.fresh(customer.id).stage, "成交")


# ------------------------------------------------------------------ 4. R1-13
class TestR113RollbackAndInvalid(StageBase):
    def test_07_deal_to_intent_requires_manager_confirm(self):
        customer = self.customer(stage=rules.STAGE_DEAL)
        # 未经确认 → 拒绝
        with self.assertRaises(stage_svc.StageError) as ctx:
            stage_svc.change_stage(customer, rules.STAGE_INTENT, self.owner_a,
                                   reason="客户反悔")
        self.assertIn("确认", str(ctx.exception))
        self.assertEqual(self.fresh(customer.id).stage, "成交")
        # 员工自己勾选"经理确认"也无效：确认人必须确为经理/总经理
        with self.assertRaises(stage_svc.StagePermissionError):
            stage_svc.change_stage(customer, rules.STAGE_INTENT, self.owner_a,
                                   reason="客户反悔", manager_confirmed=True)
        self.assertEqual(self.fresh(customer.id).stage, "成交")
        # 本部门经理确认 → 通过
        stage_svc.change_stage(customer, rules.STAGE_INTENT, self.mgr1,
                               reason="客户反悔，经理确认回退",
                               manager_confirmed=True)
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.stage, "意向")
        rows = self.history(customer.id)
        self.assertEqual((rows[-1].from_stage, rows[-1].to_stage), ("成交", "意向"))
        self.assertEqual(rows[-1].source, "manual")

    def test_08_closed_to_active_requires_manager_confirm(self):
        customer = self.customer(stage=rules.STAGE_CLOSED)
        with self.assertRaises(stage_svc.StageError):
            stage_svc.change_stage(customer, rules.STAGE_DEFAULT, self.owner_a)
        self.assertEqual(self.fresh(customer.id).stage, "停业")
        stage_svc.change_stage(customer, rules.STAGE_DEFAULT, self.mgr1,
                               reason="客户恢复生产", manager_confirmed=True)
        self.assertEqual(self.fresh(customer.id).stage, "线索")

    def test_09_lead_to_invalid_requires_reason_and_enters_invalid_zone(self):
        customer = self.customer()
        with self.assertRaises(stage_svc.StageError) as ctx:
            stage_svc.change_stage(customer, rules.STAGE_INVALID, self.owner_a)
        self.assertIn("原因", str(ctx.exception))
        self.assertEqual(self.fresh(customer.id).stage, "线索")
        self.assertEqual(self.history(customer.id), [])

        transfers_before = self.transfers(customer.id)
        stage_svc.change_stage(customer, rules.STAGE_INVALID, self.owner_a,
                               reason="客户无需求")
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.stage, "无效")
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC,
                         "R1-13：判无效必须进公共池")
        self.assertIn(fresh.release_reason, pool_rules.INVALID_ZONE_CODES)
        self.assertEqual(pool_rules.release_zone(fresh.release_reason),
                         pool_rules.ZONE_INVALID, "必须落在无效客户区")
        self.assertIsNone(fresh.owner_id, "释放后无归属（公共池语义）")
        self.assertEqual(self.transfers(customer.id), transfers_before + 1,
                         "释放写 1 行归属流水")
        rows = self.history(customer.id)
        self.assertEqual(len(rows), 1, "阶段流水与阶段字段同事务写入")
        self.assertEqual((rows[0].from_stage, rows[0].to_stage), ("线索", "无效"))
        self.assertEqual(rows[0].reason, "客户无需求")


# ------------------------------------------------------------------ 5. R1-14
class TestR114OwnershipIndependent(StageBase):
    def test_10_stage_change_keeps_owner_and_dept_and_writes_no_transfer(self):
        customer = self.customer(owner=self.owner_a)
        owner_id, dept_id, transfers = (
            customer.owner_id, customer.dept_id, self.transfers(customer.id))
        for target, kwargs in ((rules.STAGE_INTENT, {}),
                               (rules.STAGE_DEAL, {"deal_date": "2026-12-04",
                                                   "basis": "已签合同"})):
            stage_svc.change_stage(customer, target, self.owner_a, **kwargs)
            fresh = self.fresh(customer.id)
            self.assertEqual(fresh.owner_id, owner_id, "R1-14：改阶段不得改主负责人")
            self.assertEqual(fresh.dept_id, dept_id, "R1-14：改阶段不得改归属部门")
        self.assertEqual(self.transfers(customer.id), transfers,
                         "R1-14：改阶段不写归属流水")

    def test_11_same_stage_is_idempotent(self):
        customer = self.customer(stage=rules.STAGE_INTENT)
        self.assertIsNone(
            stage_svc.change_stage(customer, rules.STAGE_INTENT, self.owner_a))
        self.assertEqual(self.history(customer.id), [])


# ------------------------------------------------------------------ 6/7. R5-1/R5-2
class TestFollowupValidationAndFiller(StageBase):
    def test_12_r5_1_required_fields_and_min_length(self):
        """R5-1：缺方式/缺内容/缺下次时间/内容 9 字全部拒绝；10 字通过。"""
        customer = self.customer()
        client = self._login("w5a_owner_a")
        url = f"/customers/{customer.id}/followups"

        bad_cases = [
            ("缺跟进方式", valid_payload(way="")),
            ("缺内容", valid_payload(content="")),
            ("缺下次跟进时间", valid_payload(next_at="")),
            ("内容 9 字", valid_payload(content="一二三四五六七八九")),
        ]
        for label, payload in bad_cases:
            resp = client.post(url, data=payload, follow_redirects=True)
            self.assertEqual(resp.status_code, 200, label)
            body = resp.get_data(as_text=True)
            self.assertTrue(
                ("必填" in body) or ("不少于" in body),
                f"{label} 必须给出服务端校验提示")
            self.assertEqual(
                CustomerFollowup.query.filter_by(customer_id=customer.id).count(), 0,
                f"{label} 不得落库")

        resp = client.post(url, data=valid_payload(), follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        rows = self.followups(customer.id)
        self.assertEqual(len(rows), 1, "10 字内容必须通过")
        row = rows[0]
        self.assertEqual(row.way, "电话")
        self.assertEqual(row.content, "一二三四五六七八九十")
        self.assertEqual(row.user_id, self.owner_a.id)
        self.assertEqual(len(row.content), FOLLOWUP_MIN)
        # 时间轴（含填写人、时间、内容）
        body = client.get(f"/customers/{customer.id}").get_data(as_text=True)
        self.assertIn("填写人", body)
        self.assertIn(self.owner_a.real_name, body)
        self.assertIn("一二三四五六七八九十", body)
        self.assertIn("下次跟进", body)

    def test_13_r5_2_filler_is_actual_submitter(self):
        """R5-2：填写人记录实际提交人；表单指定他人填写人无效。"""
        customer = self.customer()
        client = self._login("w5a_owner_a")
        payload = valid_payload(owner_id=str(self.owner_b.id),
                                user_id=str(self.owner_b.id),
                                owner_name=self.owner_b.real_name)
        resp = client.post(f"/customers/{customer.id}/followups", data=payload,
                           follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        row = self.followups(customer.id)[0]
        self.assertEqual(row.user_id, self.owner_a.id,
                         "user_id 必须是实际提交人（不可伪造）")
        self.assertEqual(row.owner_id, self.owner_a.id,
                         "旧填写人字段同步为实际提交人")
        self.assertEqual(row.owner_name, self.owner_a.real_name)

    def test_14_coowner_can_write_but_not_change_stage(self):
        """R5-2：协办人可写进展；协办人改阶段 403（服务端强制）。"""
        customer = self.customer(with_coowner=self.co_user)
        client = self._login("w5a_co")
        resp = client.post(f"/customers/{customer.id}/followups",
                           data=valid_payload(), follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        row = self.followups(customer.id)[0]
        self.assertEqual(row.user_id, self.co_user.id)
        resp = client.post(f"/customers/{customer.id}/stage",
                           data={"stage": "意向", "reason": "协办越权"})
        self.assertEqual(resp.status_code, 403, "TC-P0-06-006：协办人改阶段 403")
        self.assertEqual(self.fresh(customer.id).stage, "线索")
        self.assertEqual(self.history(customer.id), [])
        # 阶段变更入口按权限显隐（服务端仍然强制）
        co_body = client.get(f"/customers/{customer.id}").get_data(as_text=True)
        self.assertNotIn("推进阶段", co_body, "协办人看不到阶段变更入口")
        owner_body = self._login("w5a_owner_a").get(
            f"/customers/{customer.id}").get_data(as_text=True)
        self.assertIn("推进阶段", owner_body, "主负责人可见阶段变更入口")


# ------------------------------------------------------------------ 8. R5-5
class TestFollowupCorrection(StageBase):
    def setUp(self):
        # test_17b 会在库里留下 no_grant 的授权行（correct/void）；不清理的话
        # 同一 runtime 库上重跑时「未授权即拒绝」会被残留授权放行。
        PermissionGrant.query.filter_by(
            subject_type="user", subject_id=self.no_grant.id,
        ).delete(synchronize_session=False)
        db.session.commit()

    def _add(self, customer, actor=None, **overrides):
        actor = actor or self.owner_a
        return svc.add_followup(customer, MultiDict(valid_payload(**overrides)), actor)

    def test_15_correction_keeps_original_and_reason(self):
        """R5-5：更正保留原内容与更正原因，corrected_from 串链。"""
        customer = self.customer()
        original = self._add(customer, content="一二三四五六七八九十")
        client = self._login("w5a_owner_a")
        resp = client.post(
            f"/customers/{customer.id}/followups/{original.id}/correct",
            data={"way": "走访", "next_at": (date.today() + timedelta(days=9)).isoformat(),
                  "content": "更正后的内容摘要甲乙丙丁戊己",
                  "correction_reason": "原记录金额写错"},
            follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        rows = self.followups(customer.id)
        self.assertEqual(len(rows), 2, "更正追加一条版本，不覆盖原记录")
        self.assertEqual(self.fresh(customer.id) is not None, True)
        origin = db.session.get(CustomerFollowup, original.id)
        self.assertEqual(origin.content, "一二三四五六七八九十",
                         "原内容必须保留（R5-5）")
        self.assertEqual(origin.status, "active")
        corrected = [r for r in rows if r.corrected_from == original.id][0]
        self.assertEqual(corrected.content, "更正后的内容摘要甲乙丙丁戊己")
        self.assertEqual(corrected.correction_reason, "原记录金额写错")
        self.assertEqual(corrected.user_id, self.owner_a.id)

        body = client.get(f"/customers/{customer.id}").get_data(as_text=True)
        self.assertIn("更正记录", body)
        self.assertIn("原记录金额写错", body)
        self.assertIn("一二三四五六七八九十", body, "原内容在时间轴可查")

    def test_16_correction_requires_reason(self):
        customer = self.customer()
        original = self._add(customer)
        with self.assertRaises(svc.ValidationError) as ctx:
            svc.correct_followup(customer, original.id, MultiDict(
                valid_payload(content="更正后的内容摘要甲乙丙丁戊己")), self.owner_a)
        self.assertIn("更正原因", str(ctx.exception))
        self.assertEqual(len(self.followups(customer.id)), 1)

    def test_17_physical_delete_rejected_only_void_allowed(self):
        """TC-P0-06-007：物理删除被拒；只能作废（软删，行仍在）。"""
        customer = self.customer()
        follow = self._add(customer)
        client = self._login("w5a_owner_a")
        url = f"/customers/{customer.id}/followups/{follow.id}/delete"

        resp = client.delete(url)
        self.assertEqual(resp.status_code, 405, "没有物理删除入口（只允许作废）")
        self.assertEqual(len(self.followups(customer.id, active_only=False)), 1)

        resp = client.post(url, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        rows = self.followups(customer.id, active_only=False)
        self.assertEqual(len(rows), 1, "作废不得物理删除")
        self.assertEqual(rows[0].status, "deleted")
        self.assertIsNotNone(rows[0].deleted_at)
        self.assertEqual(self.followups(customer.id), [], "作废后不在有效列表")

    def _set_grant(self, user, code, enabled):
        row = PermissionGrant.query.filter_by(
            subject_type="user", subject_id=user.id, permission_code=code,
        ).first()
        if row is None:
            row = PermissionGrant(
                subject_type="user", subject_id=user.id, permission_code=code,
                granted_by=self.super_user.id,
            )
            db.session.add(row)
        row.enabled = enabled
        db.session.commit()
        return row

    def test_17b_followup_correction_and_void_require_grant(self):
        """R5-5 授权点：一线人员未授权不可更正/作废，授予可用、收回即拒绝。"""
        customer = self.customer(owner=self.no_grant)
        follow = self._add(customer, actor=self.no_grant)
        payload = MultiDict(valid_payload(
            content="更正后的内容摘要甲乙丙丁戊己",
            correction_reason="补充关键信息"))

        with self.assertRaises(svc.ValidationError) as ctx:
            svc.correct_followup(customer, follow.id, payload, self.no_grant)
        self.assertIn("授权点", str(ctx.exception))
        with self.assertRaises(svc.ValidationError) as ctx:
            svc.delete_followup(customer, follow.id, self.no_grant)
        self.assertIn("授权点", str(ctx.exception))

        self._set_grant(self.no_grant, PermissionCode.CUSTOMER_FOLLOWUP_CORRECT, True)
        corrected = svc.correct_followup(customer, follow.id, payload, self.no_grant)
        self.assertEqual(corrected.corrected_from, follow.id)

        self._set_grant(self.no_grant, PermissionCode.CUSTOMER_FOLLOWUP_CORRECT, False)
        with self.assertRaises(svc.ValidationError):
            svc.correct_followup(customer, follow.id, payload, self.no_grant)

        self._set_grant(self.no_grant, PermissionCode.CUSTOMER_FOLLOWUP_VOID, True)
        voided = svc.delete_followup(customer, follow.id, self.no_grant)
        self.assertEqual(voided.status, rules.FOLLOWUP_DELETED)
        self.assertIsNotNone(voided.deleted_at)


# ------------------------------------------------------------------ 9. R5-4
class TestR54UpgradePrompt(StageBase):
    def test_18_upgrade_prompt_then_confirm_changes_stage(self):
        """R5-4：返回升级提示（不落库）→ 确认后阶段变意向且写流水。"""
        customer = self.customer()
        client = self._login("w5a_owner_a")
        url = f"/customers/{customer.id}/followups"
        payload = valid_payload(content="本次已报价，客户要求下周确认订单")

        resp = client.post(url, data=payload)
        self.assertEqual(resp.status_code, 200, "第一次提交不落库，回显确认面板")
        body = resp.get_data(as_text=True)
        self.assertIn("是否升级为意向", body)
        self.assertIn("确认升级为意向并保存进展", body)
        self.assertEqual(
            CustomerFollowup.query.filter_by(customer_id=customer.id).count(), 0,
            "确认前不得落库")
        self.assertEqual(self.fresh(customer.id).stage, "线索")

        # 不确认（仅保存）：阶段不变，进展照常落库
        resp = client.post(url, data=dict(payload, upgrade_choice="no"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(self.followups(customer.id)), 1)
        self.assertEqual(self.fresh(customer.id).stage, "线索", "不确认则阶段不变")
        self.assertEqual(self.history(customer.id), [])

    def test_19_upgrade_confirm_writes_stage_and_history_in_one_commit(self):
        customer = self.customer()
        client = self._login("w5a_owner_a")
        url = f"/customers/{customer.id}/followups"
        payload = valid_payload(content="已打样并寄送样品给客户确认")
        resp = client.post(url, data=dict(payload, upgrade_choice="yes"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(customer.id).stage, "意向")
        rows = self.history(customer.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].from_stage, rows[0].to_stage), ("线索", "意向"))
        self.assertEqual(rows[0].source, "manual")
        self.assertIn("R5-4", rows[0].reason or "")
        self.assertEqual(len(self.followups(customer.id)), 1, "进展与阶段同事务写入")

    def test_20_no_prompt_when_already_intent_or_deal(self):
        customer = self.customer(stage=rules.STAGE_INTENT)
        follow = svc.add_followup(
            customer, MultiDict(valid_payload(content="本次已报价，客户要确认")),
            self.owner_a)
        self.assertIsNotNone(follow, "已是意向时不再提示升级")
        self.assertEqual(self.fresh(customer.id).stage, "意向")

    def test_20b_coowner_gets_no_upgrade_prompt(self):
        """协办人可写进展但不得改阶段：命中升级信号时不提示、不升级（R5-2/R5-4）。"""
        customer = self.customer(with_coowner=self.co_user)
        follow = svc.add_followup(
            customer, MultiDict(valid_payload(content="本次已报价，客户要确认")),
            self.co_user)
        self.assertIsNotNone(follow, "协办人进展照常落库")
        self.assertEqual(self.fresh(customer.id).stage, "线索", "协办人不得改阶段")
        self.assertEqual(self.history(customer.id), [])


# ------------------------------------------------------------------ 10. last_followup_at
class TestLastFollowupAt(StageBase):
    def test_21_recompute_and_rollback_on_void(self):
        """D16/§5.7：last_followup_at = 有效进展最大时间；作废最新一条后回退。"""
        customer = self.customer()
        older = date.today() - timedelta(days=10)
        newer = date.today() - timedelta(days=3)
        svc.add_followup(customer, MultiDict(valid_payload(
            follow_date=older.isoformat())), self.owner_a)
        svc.add_followup(customer, MultiDict(valid_payload(
            follow_date=newer.isoformat())), self.owner_a)
        fresh = self.fresh(customer.id)
        expected = datetime(newer.year, newer.month, newer.day)
        self.assertEqual(fresh.last_followup_at, expected)
        self.assertEqual(fresh.last_followup_date, newer)

        latest_row = [r for r in self.followups(customer.id)
                      if r.follow_date == newer][0]
        svc.delete_followup(customer, latest_row.id, self.owner_a)
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.last_followup_at,
                         datetime(older.year, older.month, older.day),
                         "作废最新一条后必须回退到次大值")
        self.assertEqual(fresh.last_followup_date, older)

    def test_22_correction_recomputes_last_followup(self):
        customer = self.customer()
        older = date.today() - timedelta(days=8)
        original = svc.add_followup(customer, MultiDict(valid_payload(
            follow_date=older.isoformat())), self.owner_a)
        corrected = svc.correct_followup(customer, original.id, MultiDict(
            valid_payload(follow_date=older.isoformat(),
                          content="更正后的内容摘要甲乙丙丁戊己",
                          correction_reason="补充关键信息")), self.owner_a)
        self.assertEqual(corrected.corrected_from, original.id)
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.last_followup_at,
                         datetime(older.year, older.month, older.day))


# ------------------------------------------------------------------ 11. HTTP 阶段入口
class TestStageHttp(StageBase):
    def test_26_create_at_deal_stage_requires_evidence(self):
        """R1-6 一致性（B1）：建档即判成交同样必须给成交日期与判定依据。"""
        client = self._login("w5a_owner_a")
        base = {
            "name": f"{PREFIX}建档成交客户", "type": "企业", "stage": "成交",
            "status": "合作中", "level": "B",
            "owner_id": str(self.owner_a.id), "dept_id": str(self.dept1.id),
        }
        # 缺成交日期
        resp = client.post("/customers/new", data=dict(base, basis="已签合同"),
                           follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("成交日期", resp.get_data(as_text=True))
        # 缺判定依据
        resp = client.post("/customers/new",
                           data=dict(base, deal_date="2026-11-20"),
                           follow_redirects=True)
        self.assertIn("判定依据", resp.get_data(as_text=True))
        self.assertIsNone(Customer.query.filter_by(name=base["name"]).first(),
                          "缺 R1-6 两要素时不得建档")
        # 两要素齐备 → 建档成功且写 last_deal_date
        resp = client.post("/customers/new",
                           data=dict(base, deal_date="2026-11-20", basis="已签合同"),
                           follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        row = Customer.query.filter_by(name=base["name"]).first()
        self.assertIsNotNone(row, "补全后必须建档成功")
        self.assertEqual(row.stage, "成交")
        self.assertEqual(row.last_deal_date, date(2026, 11, 20))

    def test_23_http_stage_change_and_rejections(self):
        customer = self.customer()
        client = self._login("w5a_owner_a")
        url = f"/customers/{customer.id}/stage"

        # 非法值：不落库、无流水
        resp = client.post(url, data={"stage": "狐狸"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("不在允许范围", resp.get_data(as_text=True))
        self.assertEqual(self.fresh(customer.id).stage, "线索")
        self.assertEqual(self.history(customer.id), [])

        # 成交缺日期：拒绝
        resp = client.post(url, data={"stage": "成交", "basis": "已签合同"},
                           follow_redirects=True)
        self.assertIn("成交日期", resp.get_data(as_text=True))
        self.assertEqual(self.fresh(customer.id).stage, "线索")

        # 正常推进：302 + 流水 + 提示
        resp = client.post(url, data={"stage": "意向", "reason": "已洽谈推进"},
                           follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("阶段已变更", resp.get_data(as_text=True))
        self.assertEqual(self.fresh(customer.id).stage, "意向")
        self.assertEqual(len(self.history(customer.id)), 1)

        # 同值再提交：幂等提示，不新增流水
        resp = client.post(url, data={"stage": "意向"}, follow_redirects=True)
        self.assertIn("阶段未变化", resp.get_data(as_text=True))
        self.assertEqual(len(self.history(customer.id)), 1)

    def test_24_http_rollback_requires_manager(self):
        customer = self.customer(stage="成交")
        owner_client = self._login("w5a_owner_a")
        url = f"/customers/{customer.id}/stage"
        resp = owner_client.post(url, data={"stage": "意向", "reason": "客户反悔",
                                            "manager_confirmed": "1"},
                                 follow_redirects=True)
        self.assertEqual(resp.status_code, 403, "员工不能自行确认回退")
        self.assertEqual(self.fresh(customer.id).stage, "成交")
        mgr_client = self._login("w5a_mgr1")
        resp = mgr_client.post(url, data={"stage": "意向", "reason": "经理确认回退",
                                          "manager_confirmed": "1"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(customer.id).stage, "意向")
        self.assertEqual(len(self.history(customer.id)), 1)

    def test_25_generic_edit_cannot_bypass_stage_rules(self):
        """D53：通用编辑里的阶段变更也要过服务端规则并写流水。"""
        customer = self.customer()
        client = self._login("w5a_owner_a")
        form = {
            "customer_no": customer.customer_no, "name": customer.name,
            "credit_code": "", "tax_no": "", "type": "企业",
            "industry": "", "region": "", "region_code": "", "level": "B",
            "status": "合作中", "owner_id": str(self.owner_a.id),
            "dept_id": str(self.dept1.id), "address": "", "remark": "",
        }
        # 编辑表单直接标成交但没带日期/依据 → 拒绝（不能经 setattr 绕过 R1-6）
        resp = client.post(f"/customers/{customer.id}/edit",
                           data=dict(form, stage="成交"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("成交日期", resp.get_data(as_text=True))
        self.assertEqual(self.fresh(customer.id).stage, "线索")
        self.assertEqual(self.history(customer.id), [])

        # 普通推进（主负责人改自己的阶段）允许，并写 1 行流水
        resp = client.post(f"/customers/{customer.id}/edit",
                           data=dict(form, stage="意向"))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(customer.id).stage, "意向")
        self.assertEqual(len(self.history(customer.id)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
