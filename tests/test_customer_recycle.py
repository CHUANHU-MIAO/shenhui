"""W5b 回收候选与二次复核专项测试（V1.3 §5.4 / §5.6、表 4-3、表 5-3、表 5-4）。

覆盖派单要求的验证项：

1. 停滞阈值：未配置时 ``crm_stale_days()`` == **30**；改配置立即生效；非法值 fail-safe 回默认。
2. 阶段期限：改配置后超期判定随之变化，无需改代码。
3. 回收候选生成幂等：连跑两次不产生重复；只有超期客户进候选。
4. 复核三选一：释放（走 ``release`` + 表 5-4 编码）／延长（客户状态不变、候选关闭）／
   改派（归属变更 + 归属流水）。
5. 复核前状态不变：生成候选后、复核前，``pool_status`` / ``owner_id`` / ``dept_id`` 未被改动。
6. 权限：员工 403、本部门经理允许、跨部门经理 403、总经理允许（服务端强制）。
7. 候选≠释放：仅有候选记录不会让客户进公共池。
8. D68/D69：建档页阶段选「成交」时出现日期/依据控件，其它阶段不出现；编辑页阶段只读。
9. D71：死代码已委托唯一入口，``last_followup_at`` 全仓只有一个写入点。

用独立 PostgreSQL 库 runtime_w5b_recycle（D25：setup_env 硬赋值 DATA_DIR 并清污染变量）。
"""
import ast
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_w5b_recycle")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from config import (crm_followup_recent_days, crm_recycle_extend_max_days,  # noqa: E402
                    crm_stage_deadline_days, crm_stale_days)
from domain import customer as rules  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerFollowup, CustomerRecycleCandidate,  # noqa: E402
                    CustomerTransfer, Dept, NotificationLog, OpLog, Permission,
                    Role, Setting, User, set_setting)
from services import customer_health_service as health  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402
from services import recycle_service as recycle  # noqa: E402

NO = "W5B-"

# 建档助手用：区分「没传 owner」（默认挂到员工甲）与「显式 owner=None」（公共池客户）
_UNSET = object()

STALE_KEY = "crm_stale_days"
INTENT_KEY = "crm_stage_intent_days"


def _drop_setting(key):
    """删掉一个设置项并清掉请求级缓存，模拟"未配置"状态（set_setting 只写不删）。"""
    from flask import g

    row = db.session.get(Setting, key)
    if row is not None:
        db.session.delete(row)
        db.session.commit()
    g._settings_cache = None


# ---------------------------------------------------------------- 纯领域

class TestStageDeadlineDomain(unittest.TestCase):
    """表 4-3 期限口径：不触库、不碰 settings。"""

    def test_baseline_defaults_are_verbatim(self):
        self.assertEqual(rules.STAGE_DEADLINE_DEFAULTS[rules.STAGE_DEFAULT], 90)
        self.assertEqual(rules.STAGE_DEADLINE_DEFAULTS[rules.STAGE_INTENT], 180)
        self.assertEqual(rules.STAGE_DEADLINE_DEFAULTS[rules.STAGE_DEAL], 180)
        self.assertEqual(set(rules.DEADLINE_STAGES),
                         {rules.STAGE_DEFAULT, rules.STAGE_INTENT, rules.STAGE_DEAL})

    def test_lead_overdue_from_last_followup(self):
        today = date(2026, 12, 5)
        base = datetime(2026, 8, 1)
        status = rules.stage_deadline_status(
            rules.STAGE_DEFAULT, 90, last_followup_at=base, today=today)
        self.assertTrue(status["has_deadline"])
        self.assertEqual(status["base"], base)
        self.assertEqual(status["deadline"], datetime(2026, 10, 30))
        self.assertEqual(status["remaining_days"], -36)
        self.assertTrue(status["overdue"])
        self.assertEqual(status["trigger_type"], rules.TRIGGER_LEAD_OVERDUE)

    def test_deal_uses_last_deal_date_not_followup(self):
        today = date(2026, 12, 5)
        status = rules.stage_deadline_status(
            rules.STAGE_DEAL, 180,
            last_followup_at=datetime(2026, 12, 1),
            last_deal_date=date(2026, 5, 1),
            today=today)
        self.assertEqual(status["base"], datetime(2026, 5, 1))
        self.assertTrue(status["overdue"])
        self.assertEqual(status["trigger_type"], rules.TRIGGER_DEAL_REPURCHASE)

    def test_not_overdue_and_no_deadline_stages(self):
        today = date(2026, 12, 5)
        ok = rules.stage_deadline_status(
            rules.STAGE_INTENT, 180, last_followup_at=datetime(2026, 11, 1), today=today)
        self.assertFalse(ok["overdue"])
        self.assertEqual(ok["remaining_days"], 146)
        self.assertIsNone(ok["trigger_type"])
        for stage in (rules.STAGE_LOST, rules.STAGE_CLOSED, rules.STAGE_INVALID):
            status = rules.stage_deadline_status(stage, 180, today=today)
            self.assertFalse(status["has_deadline"], f"{stage} 不在表 4-3 期限表内")
            self.assertFalse(status["overdue"])

    def test_created_at_fallback_and_missing_base(self):
        today = date(2026, 12, 5)
        fallback = rules.stage_deadline_status(
            rules.STAGE_INTENT, 180, created_at=datetime(2026, 1, 1), today=today)
        self.assertEqual(fallback["base"], datetime(2026, 1, 1))
        self.assertTrue(fallback["overdue"])
        missing = rules.stage_deadline_status(rules.STAGE_INTENT, 180, today=today)
        self.assertTrue(missing["has_deadline"])
        self.assertIsNone(missing["base"])
        self.assertIsNone(missing["remaining_days"])
        self.assertFalse(missing["overdue"], "起算点缺失时不得凭空判超期")

    def test_invalid_deadline_days_has_no_deadline(self):
        for bad in (None, "x", 0, -5):
            status = rules.stage_deadline_status(
                rules.STAGE_INTENT, bad, last_followup_at=datetime(2020, 1, 1))
            self.assertFalse(status["has_deadline"], f"非法期限 {bad!r} 不应参与判定")


# ---------------------------------------------------------------- 库级夹具

class RecycleBase(unittest.TestCase):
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

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    @classmethod
    def _seed(cls):
        set_setting("crm_sales_depts", "")
        cls._clean()
        db.session.commit()

        def ensure_role(name):
            row = Role.query.filter_by(name=name).first()
            if not row:
                row = Role(name=name)
                db.session.add(row)
                db.session.commit()
            return row

        staff_role = ensure_role("W5B员工")
        mgr_role = ensure_role("部门经理")
        gm_role = ensure_role("总经理")
        super_role = ensure_role("超级管理员")

        cls.dept_a = cls._dept("W5B销售一部", sort=91)
        cls.dept_b = cls._dept("W5B销售二部", sort=92)
        for dept in (cls.dept_a, cls.dept_b):
            for action in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=dept.id, module="customer", action=action).first():
                    db.session.add(Permission(
                        dept_id=dept.id, module="customer", action=action, allowed=True))
        db.session.commit()

        def user(username, name, role_id, dept, mgr=False):
            row = User.query.filter_by(username=username).first()
            if not row:
                row = User(username=username, real_name=name, password_hash="x",
                           must_change_password=False)
                db.session.add(row)
            row.real_name = name
            row.role_id = role_id
            row.dept_id = dept.id if dept else None
            row.is_dept_manager = mgr
            row.status = "启用"
            row.must_change_password = False
            db.session.commit()
            return row

        cls.u_staff_a = user("w5b_staff_a", "W5B员工甲", staff_role.id, cls.dept_a)
        cls.u_staff_a2 = user("w5b_staff_a2", "W5B员工甲二", staff_role.id, cls.dept_a)
        cls.u_staff_b = user("w5b_staff_b", "W5B员工乙", staff_role.id, cls.dept_b)
        cls.u_manager_a = user("w5b_manager_a", "W5B经理甲", mgr_role.id, cls.dept_a, mgr=True)
        cls.u_manager_b = user("w5b_manager_b", "W5B经理乙", mgr_role.id, cls.dept_b, mgr=True)
        cls.u_gm = user("w5b_gm", "W5B总经理", gm_role.id, cls.dept_a)
        cls.u_super = user("w5b_super", "W5B管理员", super_role.id, cls.dept_a)

    @classmethod
    def _dept(cls, name, sort=90):
        row = Dept.query.filter_by(name=name).first()
        if not row:
            row = Dept(name=name, sort=sort)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _clean(cls):
        ids = [c.id for c in Customer.query.filter(
            Customer.customer_no.like(NO + "%")).all()]
        if ids:
            CustomerRecycleCandidate.query.filter(
                CustomerRecycleCandidate.customer_id.in_(ids)).delete(
                synchronize_session=False)
            CustomerTransfer.query.filter(
                CustomerTransfer.customer_id.in_(ids)).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(synchronize_session=False)
        NotificationLog.query.filter(
            NotificationLog.object_id.like(NO + "%")).delete(synchronize_session=False)
        OpLog.query.filter(OpLog.object_id.like(NO + "%")).delete(synchronize_session=False)
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        self._clean()
        # 每个用例从"未配置"起步，避免用例间配置串味
        for key in (STALE_KEY, INTENT_KEY, "crm_stage_lead_days",
                    "crm_stage_deal_days", "crm_recycle_extend_max_days",
                    "crm_followup_recent_days"):
            _drop_setting(key)

    def users(self):
        return {
            "staff_a": db.session.get(User, self.u_staff_a.id),
            "staff_a2": db.session.get(User, self.u_staff_a2.id),
            "staff_b": db.session.get(User, self.u_staff_b.id),
            "manager_a": db.session.get(User, self.u_manager_a.id),
            "manager_b": db.session.get(User, self.u_manager_b.id),
            "gm": db.session.get(User, self.u_gm.id),
            "super": db.session.get(User, self.u_super.id),
        }

    def customer(self, no, name, *, stage=rules.STAGE_DEFAULT, owner=_UNSET,
                 dept=None, days_ago=None, deal_days_ago=None, status=None,
                 pool_version=None):
        """按 no 幂等建档：days_ago = 最近进展距今天数；deal_days_ago = 最近成交距今。

        ``owner`` 不传 = 挂到员工甲；显式 ``owner=None`` = 无归属的公共池客户。
        """
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if not row:
            row = Customer(customer_no=NO + no, name=name, std_name=name)
            db.session.add(row)
            db.session.flush()
        owner = self.u_staff_a if owner is _UNSET else owner
        owner = db.session.get(User, owner.id) if owner is not None else None
        row.name = name
        row.std_name = name
        row.stage = stage
        row.pool_status = status or (
            pool_rules.PUBLIC if owner is None else pool_rules.PRIVATE)
        row.owner_id = owner.id if owner else None
        row.owner_name = owner.real_name if owner else None
        row.dept_id = dept.id if dept is not None else (
            owner.dept_id if owner else None)
        row.release_reason = None
        now = datetime.now()
        row.created_at = now - timedelta(days=400)
        row.last_followup_at = (None if days_ago is None
                                else now - timedelta(days=days_ago))
        row.last_followup_date = None if days_ago is None else (
            now - timedelta(days=days_ago)).date()
        row.last_deal_date = (None if deal_days_ago is None
                              else (now - timedelta(days=deal_days_ago)).date())
        db.session.commit()
        fresh = db.session.get(Customer, row.id)
        if owner is not None:
            _ = fresh.owner  # 预加载关系，避免 release 后懒加载触发过早 autoflush。
        return fresh

    def fresh(self, cid):
        db.session.expire_all()
        return db.session.get(Customer, cid)

    def candidates(self, cid):
        db.session.expire_all()
        return CustomerRecycleCandidate.query.filter_by(customer_id=cid).all()

    def pending(self, cid):
        rows = [r for r in self.candidates(cid)
                if r.review_result == rules.REVIEW_PENDING]
        assert rows, f"客户 {cid} 没有待复核候选"
        return rows[0]


# ---------------------------------------------------------------- 1/2. 配置

class TestThresholdConfig(RecycleBase):
    """验证项 1/2：阈值与期限都是配置项，改配置立即生效，非法值 fail-safe。"""

    def test_stale_default_is_30_when_unset(self):
        self.assertIsNone(db.session.get(Setting, STALE_KEY), "前置：该键未配置")
        self.assertEqual(crm_stale_days(), 30, "R5-3：停滞阈值默认 30 天（不是 180）")

    def test_stale_config_takes_effect_immediately(self):
        set_setting(STALE_KEY, "45")
        db.session.commit()
        self.assertEqual(crm_stale_days(), 45)
        set_setting(STALE_KEY, "7")
        db.session.commit()
        self.assertEqual(crm_stale_days(), 7, "改配置立即生效，无需改代码或重启")

    def test_stale_invalid_values_fail_safe(self):
        for bad in ("abc", "", "0", "-5", "3.5"):
            set_setting(STALE_KEY, bad)
            db.session.commit()
            self.assertEqual(crm_stale_days(), 30, f"非法值 {bad!r} 应回默认 30")

    def test_followup_recent_window_is_configurable(self):
        self.assertEqual(crm_followup_recent_days(), 90, "D58：原先硬编码 90，默认值不变")
        set_setting("crm_followup_recent_days", "30")
        db.session.commit()
        self.assertEqual(crm_followup_recent_days(), 30)
        set_setting("crm_followup_recent_days", "bogus")
        db.session.commit()
        self.assertEqual(crm_followup_recent_days(), 90, "非法值回默认")

    def test_stage_deadlines_are_configurable(self):
        self.assertEqual(crm_stage_deadline_days(rules.STAGE_DEFAULT), 90)
        self.assertEqual(crm_stage_deadline_days(rules.STAGE_INTENT), 180)
        self.assertEqual(crm_stage_deadline_days(rules.STAGE_DEAL), 180)
        self.assertIsNone(crm_stage_deadline_days(rules.STAGE_LOST),
                          "流失不在表 4-3 期限表内")
        set_setting("crm_stage_lead_days", "10")
        set_setting(INTENT_KEY, "20")
        set_setting("crm_stage_deal_days", "30")
        db.session.commit()
        self.assertEqual(crm_stage_deadline_days(rules.STAGE_DEFAULT), 10)
        self.assertEqual(crm_stage_deadline_days(rules.STAGE_INTENT), 20)
        self.assertEqual(crm_stage_deadline_days(rules.STAGE_DEAL), 30)
        set_setting(INTENT_KEY, "0")
        db.session.commit()
        self.assertEqual(crm_stage_deadline_days(rules.STAGE_INTENT), 180,
                         "非法期限 fail-safe 回基线默认")

    def test_extend_max_is_configurable(self):
        self.assertEqual(crm_recycle_extend_max_days(), 180, "§5.4：延长跟进最长 180 天")
        set_setting("crm_recycle_extend_max_days", "30")
        db.session.commit()
        self.assertEqual(crm_recycle_extend_max_days(), 30)

    def test_deadline_change_moves_overdue_judgement(self):
        """验证项 2：改配置后超期判定随之变化，无需改代码。"""
        customer = self.customer("C001", "期限随配置变化", stage=rules.STAGE_INTENT,
                                 days_ago=100)
        self.assertFalse(recycle.deadline_status(customer)["overdue"],
                         "意向 180 天：100 天未跟进不算超期")
        set_setting(INTENT_KEY, "30")
        db.session.commit()
        status = recycle.deadline_status(self.fresh(customer.id))
        self.assertTrue(status["overdue"], "改成 30 天后同一客户判为超期")
        self.assertEqual(status["remaining_days"], -70)


# ---------------------------------------------------------------- 3/5/7. 生成

class TestGenerateCandidates(RecycleBase):
    """验证项 3/5/7：只超期才进候选、连跑两次幂等、候选不改客户状态。"""

    def _fixture(self):
        u = self.users()
        self.overdue_lead = self.customer("G001", "线索超期", stage=rules.STAGE_DEFAULT,
                                          owner=u["staff_a"], days_ago=100)
        self.overdue_intent = self.customer("G002", "意向超期", stage=rules.STAGE_INTENT,
                                            owner=u["staff_a"], days_ago=200)
        self.fresh_intent = self.customer("G003", "意向正常", stage=rules.STAGE_INTENT,
                                          owner=u["staff_a"], days_ago=10)
        self.overdue_deal = self.customer("G004", "成交超复购", stage=rules.STAGE_DEAL,
                                          owner=u["staff_a"], deal_days_ago=200)
        self.lost = self.customer("G005", "流失客户", stage=rules.STAGE_LOST,
                                  owner=u["staff_a"], days_ago=999)
        self.public = self.customer("G006", "公共池客户", stage=rules.STAGE_INTENT,
                                    owner=None, days_ago=999)

    def test_only_overdue_private_customers_enter_candidates(self):
        self._fixture()
        stats = recycle.generate_candidates()
        overdue_nos = sorted(c.customer_no for c, _ in recycle.deadline_candidates())
        self.assertEqual(stats["created"], 3,
                         f"应只有 3 家超期客户：{stats}；实际超期={overdue_nos}")
        for customer in (self.overdue_lead, self.overdue_intent, self.overdue_deal):
            rows = self.candidates(customer.id)
            self.assertEqual(len(rows), 1, "每家超期客户恰好 1 条候选")
            self.assertEqual(rows[0].review_result, rules.REVIEW_PENDING)
        self.assertEqual(self.candidates(self.fresh_intent.id), [])
        self.assertEqual(self.candidates(self.lost.id), [], "流失不在期限表内")
        self.assertEqual(self.candidates(self.public.id), [], "公共池客户不参与回收")
        self.assertEqual(
            self.candidates(self.overdue_intent.id)[0].trigger_type,
            rules.TRIGGER_INTENT_OVERDUE)
        self.assertEqual(
            self.candidates(self.overdue_deal.id)[0].trigger_type,
            rules.TRIGGER_DEAL_REPURCHASE)
        self.assertEqual(
            self.candidates(self.overdue_lead.id)[0].trigger_type,
            rules.TRIGGER_LEAD_OVERDUE)

    def test_generation_is_idempotent(self):
        self._fixture()
        first = recycle.generate_candidates()
        second = recycle.generate_candidates()
        self.assertEqual(first["created"], 3)
        self.assertEqual(second["created"], 0, "第二次运行不得再造候选")
        self.assertEqual(second["skipped"], 3)
        self.assertEqual(
            CustomerRecycleCandidate.query.filter(
                CustomerRecycleCandidate.customer_id.in_(
                    [self.overdue_lead.id, self.overdue_intent.id,
                     self.overdue_deal.id])).count(),
            3, "候选表总数不变")

    def test_candidate_does_not_change_customer_state(self):
        """验证项 5 + 7：生成候选后客户状态一字未改，更不会进公共池。"""
        self._fixture()
        before = {
            customer.id: (customer.pool_status, customer.owner_id, customer.dept_id)
            for customer in (self.overdue_lead, self.overdue_intent, self.overdue_deal)
        }
        recycle.generate_candidates()
        for cid, expected in before.items():
            fresh = self.fresh(cid)
            self.assertEqual(
                (fresh.pool_status, fresh.owner_id, fresh.dept_id), expected,
                "候选≠释放：生成候选不得改池状态/主负责人/归属部门")
            self.assertEqual(fresh.pool_status, pool_rules.PRIVATE)
            self.assertEqual(
                CustomerTransfer.query.filter_by(customer_id=cid).count(), 0,
                "生成候选不得写归属流水")

    def test_candidate_notifies_dept_manager(self):
        u = self.users()
        self._fixture()
        recycle.generate_candidates()
        rows = NotificationLog.query.filter_by(
            object_id=NO + "G001", event=recycle.EVENT_CANDIDATE_CREATED).all()
        self.assertEqual(len(rows), 1, "表 5-3：进入候选清单时向部门经理生成待办")
        self.assertEqual(rows[0].user_id, u["manager_a"].id)
        self.assertEqual(rows[0].channel, "inapp")
        self.assertEqual(rows[0].status, "pending")

    def test_extension_suppresses_regeneration_until_deadline(self):
        self._fixture()
        recycle.generate_candidates()
        u = self.users()
        row = self.pending(self.overdue_intent.id)
        recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                       reason="客户确认下季度启动", extend_days=30)
        again = recycle.generate_candidates()
        self.assertEqual(again["created"], 0, "延期期内不得重复生成候选")
        # 延期到期后可以再次生成（进入第二次复核）
        row = db.session.get(CustomerRecycleCandidate, row.id)
        row.new_deadline = datetime.now() - timedelta(days=1)
        db.session.commit()
        third = recycle.generate_candidates()
        self.assertEqual(third["created"], 1)
        self.assertEqual(len([r for r in self.candidates(self.overdue_intent.id)
                              if r.review_result == rules.REVIEW_PENDING]), 1)

    def test_reassigned_candidate_can_regenerate_after_episode(self):
        """改派后客户仍超期 → 允许再次生成（新主负责人仍需处置）。"""
        self._fixture()
        recycle.generate_candidates()
        u = self.users()
        row = self.pending(self.overdue_lead.id)
        recycle.review(row.id, rules.REVIEW_REASSIGNED, actor=u["gm"],
                       reason="原负责人离职", target_user=u["staff_b"])
        stats = recycle.generate_candidates()
        self.assertEqual(stats["created"], 1)

    def test_job_module_runs_generation(self):
        """jobs/recycle_job.py：同一入口在应用上下文内可直接调用。"""
        from jobs import recycle_job

        self._fixture()
        stats = recycle_job.run()
        self.assertEqual(stats["created"], 3)


# ---------------------------------------------------------------- 4. 复核三选一

class TestReview(RecycleBase):
    """验证项 4：释放 / 延长 / 改派三条支路与幂等。"""

    def _pending(self, no, name, **kwargs):
        u = self.users()
        customer = self.customer(no, name, owner=u["staff_a"], **kwargs)
        recycle.generate_candidates()
        return customer, self.pending(customer.id)

    def test_release_goes_through_release_service_with_dictionary_code(self):
        u = self.users()
        customer, row = self._pending("R001", "复核释放", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        recycle.review(row.id, rules.REVIEW_RELEASED, actor=u["manager_a"],
                       reason="长期无成交，释放给全公司", release_reason="LONG_NO_DEAL")
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC, "释放后进公共池")
        self.assertIsNone(fresh.owner_id)
        self.assertEqual(fresh.release_reason, "LONG_NO_DEAL",
                         "释放原因必须是表 5-4 字典编码")
        transfer = CustomerTransfer.query.filter_by(
            customer_id=customer.id, action=flow.ACTION_RELEASE).one()
        self.assertEqual(transfer.reason, "LONG_NO_DEAL")
        self.assertEqual(transfer.from_user_id, u["staff_a"].id)
        self.assertEqual(transfer.from_dept_id, self.u_staff_a.dept_id)
        done = db.session.get(CustomerRecycleCandidate, row.id)
        self.assertEqual(done.review_result, rules.REVIEW_RELEASED)
        self.assertEqual(done.reviewer_id, u["manager_a"].id)
        self.assertIsNotNone(done.reviewed_at)

    def test_release_requires_dictionary_reason(self):
        u = self.users()
        customer, row = self._pending("R002", "复核释放缺原因",
                                      stage=rules.STAGE_INTENT, days_ago=200)
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, rules.REVIEW_RELEASED, actor=u["manager_a"],
                           reason="想释放", release_reason="自由文本原因")
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, rules.REVIEW_RELEASED, actor=u["manager_a"],
                           reason="想释放", release_reason="")
        self.assertEqual(self.fresh(customer.id).pool_status, pool_rules.PRIVATE)
        self.assertEqual(
            db.session.get(CustomerRecycleCandidate, row.id).review_result,
            rules.REVIEW_PENDING, "校验失败候选仍是待复核")

    def test_extend_only_touches_the_candidate(self):
        u = self.users()
        customer, row = self._pending("R003", "复核延长", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        before = (customer.pool_status, customer.owner_id, customer.dept_id,
                  customer.stage)
        recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                       reason="客户正在走内部审批", extend_days=60)
        fresh = self.fresh(customer.id)
        self.assertEqual(
            (fresh.pool_status, fresh.owner_id, fresh.dept_id, fresh.stage), before,
            "延长跟进不得改客户阶段/归属/池状态")
        done = db.session.get(CustomerRecycleCandidate, row.id)
        self.assertEqual(done.review_result, rules.REVIEW_EXTENDED)
        self.assertEqual(done.new_deadline.date(),
                         (datetime.now() + timedelta(days=60)).date())
        self.assertEqual(CustomerTransfer.query.filter_by(
            customer_id=customer.id).count(), 0)

    def test_extend_only_once(self):
        u = self.users()
        customer, row = self._pending("R004", "只可续一次", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                       reason="第一次延长", extend_days=30)
        done = db.session.get(CustomerRecycleCandidate, row.id)
        done.new_deadline = datetime.now() - timedelta(days=1)
        db.session.commit()
        recycle.generate_candidates()
        second = self.pending(customer.id)
        with self.assertRaises(recycle.RecycleError) as ctx:
            recycle.review(second.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                           reason="再延一次", extend_days=30)
        self.assertIn("只可续一次", str(ctx.exception))
        self.assertEqual(
            db.session.get(CustomerRecycleCandidate, second.id).review_result,
            rules.REVIEW_PENDING)

    def test_extend_days_bounds(self):
        u = self.users()
        customer, row = self._pending("R005", "延长越界", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                           reason="太长", extend_days=181)
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                           reason="负数", extend_days=-1)
        # 上限可配置
        set_setting("crm_recycle_extend_max_days", "10")
        db.session.commit()
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                           reason="越配置上限", extend_days=11)
        recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                       reason="符合配置", extend_days=10)
        self.assertEqual(
            db.session.get(CustomerRecycleCandidate, row.id).review_result,
            rules.REVIEW_EXTENDED)

    def test_reassign_changes_owner_and_writes_transfer_flow(self):
        u = self.users()
        customer, row = self._pending("R006", "复核改派", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        recycle.review(row.id, rules.REVIEW_REASSIGNED, actor=u["manager_a"],
                       reason="原负责人精力不足", target_user=u["staff_a2"],
                       transfer_reason="WORKLOAD")
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.owner_id, u["staff_a2"].id, "改派后归属变更")
        self.assertEqual(fresh.owner_name, u["staff_a2"].real_name)
        self.assertEqual(fresh.dept_id, self.u_staff_a.dept_id, "本部门内改派，部门不变")
        self.assertEqual(fresh.pool_status, pool_rules.PRIVATE, "改派不是释放")
        transfer = CustomerTransfer.query.filter_by(
            customer_id=customer.id, action=flow.ACTION_TRANSFER).one()
        self.assertEqual(transfer.from_user_id, u["staff_a"].id)
        self.assertEqual(transfer.to_user_id, u["staff_a2"].id)
        self.assertEqual(transfer.reason, "WORKLOAD")
        done = db.session.get(CustomerRecycleCandidate, row.id)
        self.assertEqual(done.review_result, rules.REVIEW_REASSIGNED)

    def test_cross_dept_reassign_is_gm_only(self):
        """跨部门改派＝跨部门移交（表 3-3：仅总经理）——部门经理被拒，总经理放行。"""
        u = self.users()
        customer, row = self._pending("R011", "跨部门改派", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        with self.assertRaises(recycle.RecyclePermissionError):
            recycle.review(row.id, rules.REVIEW_REASSIGNED, actor=u["manager_a"],
                           reason="想跨部门", target_user=u["staff_b"])
        self.assertEqual(self.fresh(customer.id).owner_id, u["staff_a"].id)
        recycle.review(row.id, rules.REVIEW_REASSIGNED, actor=u["gm"],
                       reason="总经理跨部门改派", target_user=u["staff_b"])
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.owner_id, u["staff_b"].id)
        self.assertEqual(fresh.dept_id, self.u_staff_b.dept_id, "跨部门改派同步归属部门")

    def test_reassign_rejects_same_owner_and_stopped_account(self):
        u = self.users()
        customer, row = self._pending("R007", "改派校验", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, rules.REVIEW_REASSIGNED, actor=u["manager_a"],
                           reason="给自己", target_user=u["staff_a"])
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, rules.REVIEW_REASSIGNED, actor=u["manager_a"],
                           reason="没选人", target_user=None)
        self.assertEqual(self.fresh(customer.id).owner_id, u["staff_a"].id)

    def test_review_requires_reason_and_known_decision(self):
        u = self.users()
        customer, row = self._pending("R008", "复核必填", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                           reason="   ", extend_days=10)
        with self.assertRaises(recycle.RecycleError):
            recycle.review(row.id, "maybe", actor=u["manager_a"], reason="乱填")
        self.assertEqual(self.fresh(customer.id).pool_status, pool_rules.PRIVATE)

    def test_review_is_idempotent(self):
        u = self.users()
        customer, row = self._pending("R009", "重复复核", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_a"],
                       reason="第一次", extend_days=10)
        with self.assertRaises(recycle.RecycleError) as ctx:
            recycle.review(row.id, rules.REVIEW_RELEASED, actor=u["manager_a"],
                           reason="再来一次", release_reason="LONG_NO_DEAL")
        self.assertIn("已复核", str(ctx.exception))
        self.assertEqual(self.fresh(customer.id).pool_status, pool_rules.PRIVATE)

    def test_review_writes_log_and_inapp_todo(self):
        u = self.users()
        customer, row = self._pending("R010", "复核留痕", stage=rules.STAGE_INTENT,
                                      days_ago=200)
        recycle.review(row.id, rules.REVIEW_RELEASED, actor=u["manager_a"],
                       reason="确实没有需求了", release_reason="NO_DEMAND")
        logs = OpLog.query.filter_by(
            action="复核回收候选", object_id=NO + "R010").all()
        self.assertEqual(len(logs), 1, "复核结论写操作日志")
        self.assertIn("确实没有需求了", logs[0].detail, "复核理由留痕")
        self.assertIn("NO_DEMAND", logs[0].detail)
        todos = NotificationLog.query.filter_by(
            object_id=NO + "R010", event=recycle.EVENT_REVIEW_DONE).all()
        self.assertTrue(todos, "R2-11：复核结论生成站内待办")
        by_channel = {todo.channel: todo for todo in todos}
        self.assertEqual(set(by_channel), {"inapp"},
                         "一期邮件外发默认关闭，只生成站内待办")
        self.assertEqual(by_channel["inapp"].status, "pending")

    def test_review_missing_candidate(self):
        u = self.users()
        with self.assertRaises(recycle.RecycleError):
            recycle.review(999999, rules.REVIEW_EXTENDED, actor=u["gm"],
                           reason="不存在", extend_days=10)


# ---------------------------------------------------------------- 6. 权限

class TestRecyclePermission(RecycleBase):
    """验证项 6：员工禁止 / 部门经理本部门 / 跨部门经理禁止 / 总经理允许。"""

    def _setup_candidate(self, owner=None, no="P001"):
        u = self.users()
        customer = self.customer(no, "权限矩阵客户", stage=rules.STAGE_INTENT,
                                 owner=owner or u["staff_a"], days_ago=200)
        recycle.generate_candidates()
        return customer, self.pending(customer.id)

    def test_can_review_customer_matrix(self):
        """回收候选复核权限矩阵。

        有意翻转：``u["super"]`` 一行原断言 ``assertFalse``，编码的是 2026-12-08
        之前的旧口径「系统管理员不参与客户业务动作」；按该日客户裁定
        「超管参与业务、拥有最高权限、不受部门限制」改为 ``assertTrue``。
        """
        u = self.users()
        customer, _row = self._setup_candidate()
        self.assertFalse(recycle.can_review_customer(customer, actor=u["staff_a"]),
                         "销售员工禁止")
        self.assertFalse(recycle.can_review_customer(customer, actor=u["staff_b"]))
        self.assertTrue(recycle.can_review_customer(customer, actor=u["manager_a"]),
                        "部门经理本部门允许")
        self.assertFalse(recycle.can_review_customer(customer, actor=u["manager_b"]),
                         "跨部门经理禁止")
        self.assertTrue(recycle.can_review_customer(customer, actor=u["gm"]),
                        "总经理允许")
        self.assertTrue(recycle.can_review_customer(customer, actor=u["super"]),
                        "超管参与业务且不受部门限制（2026-12-08 裁定）")

    def test_can_review_list_matrix(self):
        """有意翻转：``u["super"]`` 原断言 ``assertFalse``（2026-12-08 之前的旧口径）。"""
        u = self.users()
        self.assertFalse(recycle.can_review_list(user=u["staff_a"]))
        self.assertTrue(recycle.can_review_list(user=u["manager_a"]))
        self.assertTrue(recycle.can_review_list(user=u["gm"]))
        self.assertTrue(recycle.can_review_list(user=u["super"]),
                        "超管可进回收候选列表（2026-12-08 裁定）")

    def test_staff_review_is_rejected_server_side(self):
        u = self.users()
        customer, row = self._setup_candidate()
        with self.assertRaises(recycle.RecyclePermissionError):
            recycle.review(row.id, rules.REVIEW_RELEASED, actor=u["staff_a"],
                           reason="员工想释放", release_reason="LONG_NO_DEAL")
        self.assertEqual(self.fresh(customer.id).pool_status, pool_rules.PRIVATE)
        self.assertEqual(
            db.session.get(CustomerRecycleCandidate, row.id).review_result,
            rules.REVIEW_PENDING)

    def test_cross_dept_manager_review_is_rejected(self):
        u = self.users()
        customer, row = self._setup_candidate()
        with self.assertRaises(recycle.RecyclePermissionError):
            recycle.review(row.id, rules.REVIEW_EXTENDED, actor=u["manager_b"],
                           reason="别的部门", extend_days=10)
        self.assertEqual(
            db.session.get(CustomerRecycleCandidate, row.id).review_result,
            rules.REVIEW_PENDING)

    def test_list_scope_by_role(self):
        u = self.users()
        self._setup_candidate(no="P002")
        other = self.customer("P003", "二部客户", stage=rules.STAGE_INTENT,
                              owner=u["staff_b"], days_ago=200)
        recycle.generate_candidates()
        mgr_rows = recycle.list_rows(user=u["manager_a"])
        gm_rows = recycle.list_rows(user=u["gm"])
        staff_rows = recycle.list_rows(user=u["staff_a"])
        self.assertEqual(
            {r["customer"].customer_no for r in mgr_rows}, {NO + "P002"},
            "部门经理只看本部门")
        self.assertEqual(
            {r["customer"].customer_no for r in gm_rows},
            {NO + "P002", NO + "P003"}, "总经理看全部")
        self.assertEqual(staff_rows, [], "员工看不到任何候选")
        self.assertEqual(other.pool_status, pool_rules.PRIVATE)


# ---------------------------------------------------------------- HTTP

class TestRecycleHttp(RecycleBase):
    """表现层：列表门禁、跨部门 403、三选一提交、公共池入口。"""

    def _login(self, attrib):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(getattr(self, attrib).id)
            sess["_fresh"] = True
        return client

    def _setup_candidate(self, no="H001", owner_attr="u_staff_a"):
        user = db.session.get(User, getattr(self, owner_attr).id)
        # 名称按编号区分：std_name 有部分唯一索引，重名会撞唯一约束
        customer = self.customer(no, f"路由复核客户{no}", stage=rules.STAGE_INTENT,
                                 owner=user, days_ago=200)
        recycle.generate_candidates()
        return customer, self.pending(customer.id)

    def test_list_access_matrix(self):
        """有意翻转：``u_super`` 进 ``/crm/recycle`` 原断言 403，编码的是 2026-12-08
        之前的旧口径「系统管理员不参与客户业务动作」；按该日客户裁定改为 200。
        """
        u = self.users()
        self._setup_candidate()
        self.customer("H002", "二部客户", stage=rules.STAGE_INTENT,
                      owner=u["staff_b"], days_ago=200)
        recycle.generate_candidates()
        self.assertEqual(self._login("u_staff_a").get("/crm/recycle").status_code, 403,
                         "员工进复核 → 403")
        self.assertEqual(self._login("u_manager_a").get("/crm/recycle").status_code, 200)
        self.assertEqual(self._login("u_manager_b").get("/crm/recycle").status_code, 200)
        self.assertEqual(self._login("u_gm").get("/crm/recycle").status_code, 200)
        self.assertEqual(self._login("u_super").get("/crm/recycle").status_code, 200,
                         "超管参与业务且不受部门限制（2026-12-08 裁定）")

    def test_dept_manager_sees_only_own_dept_rows(self):
        u = self.users()
        self._setup_candidate()
        self.customer("H003", "二部客户", stage=rules.STAGE_INTENT,
                      owner=u["staff_b"], days_ago=200)
        recycle.generate_candidates()
        body_a = self._login("u_manager_a").get("/crm/recycle").get_data(as_text=True)
        self.assertIn(NO + "H001", body_a)
        self.assertNotIn(NO + "H003", body_a, "本部门列表不得出现别的部门客户")
        body_gm = self._login("u_gm").get("/crm/recycle").get_data(as_text=True)
        self.assertIn(NO + "H001", body_gm)
        self.assertIn(NO + "H003", body_gm)

    def test_staff_review_post_is_403(self):
        u = self.users()
        customer, row = self._setup_candidate()
        resp = self._login("u_staff_a").post(
            f"/crm/recycle/{row.id}/review",
            data={"decision": "released", "release_reason": "LONG_NO_DEAL",
                  "reason": "员工越权"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.fresh(customer.id).pool_status, pool_rules.PRIVATE)

    def test_cross_dept_review_post_is_403(self):
        u = self.users()
        customer, row = self._setup_candidate()
        resp = self._login("u_manager_b").post(
            f"/crm/recycle/{row.id}/review",
            data={"decision": "extended", "extend_days": "10", "reason": "跨部门"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            db.session.get(CustomerRecycleCandidate, row.id).review_result,
            rules.REVIEW_PENDING)

    def test_manager_release_and_gm_reassign_via_http(self):
        u = self.users()
        customer, row = self._setup_candidate()
        resp = self._login("u_manager_a").post(
            f"/crm/recycle/{row.id}/review",
            data={"decision": "released", "release_reason": "LONG_NO_DEAL",
                  "reason": "本部门复核释放"})
        self.assertEqual(resp.status_code, 302)
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.pool_status, pool_rules.PUBLIC)
        self.assertEqual(fresh.release_reason, "LONG_NO_DEAL")

        second, row2 = self._setup_candidate(no="H004")
        resp = self._login("u_gm").post(
            f"/crm/recycle/{row2.id}/review",
            data={"decision": "reassigned", "target_user_id": str(u["staff_b"].id),
                  "transfer_reason": "WORKLOAD", "reason": "总经理改派"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.fresh(second.id).owner_id, u["staff_b"].id)
    def test_public_pool_entry_visibility(self):
        """2026-12-16 导航重组：回收复核入口移到「待办中心」组（按权限显隐），
        公共池页面内的复核入口按钮改为对经理角色保留（导航侧全员可见性由
        role_of 判定）。本用例改验导航与页面两处的可见性分工。"""
        def _nav(resp):
            html = resp.get_data(as_text=True)
            return html.split('<nav>', 1)[1].split('</nav>', 1)[0]
        mgr_body = self._login("u_manager_a").get("/crm/public")
        self.assertIn("/crm/recycle", _nav(mgr_body), "导航待办中心组含回收复核")
        self.assertIn("/crm/recycle", mgr_body.get_data(as_text=True),
                      "经理可从公共池进入复核页")
        staff_body = self._login("u_staff_a").get("/crm/public").get_data(as_text=True)
        self.assertNotIn("/crm/recycle", staff_body, "员工不显示复核入口")

    def test_settings_page_exposes_deadline_controls(self):
        body = self._login("u_super").get("/settings/crm").get_data(as_text=True)
        for name in ("crm_stale_days", "crm_stage_lead_days", "crm_stage_intent_days",
                     "crm_stage_deal_days", "crm_recycle_extend_max_days",
                     "crm_followup_recent_days"):
            self.assertIn(f'name="{name}"', body, f"设置页缺少配置项 {name}")
        self.assertNotIn("crm_stale_days or 180", body, "回退值不得再写 180")


# ---------------------------------------------------------------- 8/9. D68/D69/D71

class TestFormAndDeadCode(RecycleBase):
    """验证项 8/9：建档页成交证据控件、编辑页阶段只读、死代码已收口。"""

    def _login(self, attrib):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(getattr(self, attrib).id)
            sess["_fresh"] = True
        return client

    def test_create_form_has_deal_evidence_controls_hidden_by_default(self):
        body = self._login("u_manager_a").get("/customers/new").get_data(as_text=True)
        self.assertIn('name="stage"', body, "建档页保留阶段下拉")
        self.assertIn('id="stageSelect"', body)
        self.assertIn('name="deal_date"', body, "D69：建档页需要成交日期控件")
        self.assertIn('name="basis"', body, "D69：建档页需要判定依据控件")
        self.assertIn('id="dealDateField" style="display:none"', body,
                      "默认阶段（线索）下成交日期控件不出现")
        self.assertIn('id="dealBasisField" style="display:none"', body)

    def test_create_form_shows_evidence_when_stage_is_deal(self):
        """选成交但缺证据 → 服务端拒绝并回显表单，此时证据控件必须已展开。"""
        client = self._login("u_manager_a")
        resp = client.post("/customers/new", data={
            "name": "W5B建档成交缺证据", "stage": rules.STAGE_DEAL,
        })
        self.assertEqual(resp.status_code, 200, "校验失败回显表单")
        body = resp.get_data(as_text=True)
        self.assertNotIn('id="dealDateField" style="display:none"', body)
        self.assertNotIn('id="dealBasisField" style="display:none"', body)
        self.assertIn('selected', body)
        self.assertEqual(
            Customer.query.filter_by(name="W5B建档成交缺证据").count(), 0,
            "缺证据不得落库")

    def test_create_form_hides_evidence_for_other_stages(self):
        client = self._login("u_manager_a")
        resp = client.post("/customers/new", data={
            "name": "", "stage": rules.STAGE_INTENT,
        })
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('id="dealDateField" style="display:none"', body,
                      "非成交阶段不显示成交日期控件")
        self.assertIn('id="dealBasisField" style="display:none"', body)

    def test_edit_form_stage_is_read_only(self):
        """D68：通用编辑页阶段只读，不再下发可提交的阶段控件。"""
        u = self.users()
        customer = self.customer("F001", "编辑页阶段只读", stage=rules.STAGE_INTENT,
                                 owner=u["staff_a"])
        body = self._login("u_manager_a").get(
            f"/customers/{customer.id}/edit").get_data(as_text=True)
        self.assertNotIn('name="stage"', body, "编辑页不得再有阶段下拉")
        self.assertNotIn('id="stageSelect"', body)
        self.assertIn(rules.STAGE_INTENT, body, "阶段仍要只读展示")
        # 走通用编辑提交空阶段不会改阶段（服务端同样不写）
        self._login("u_manager_a").post(f"/customers/{customer.id}/edit", data={
            "name": customer.name, "stage": "", "address": "只读阶段测试",
        })
        self.assertEqual(self.fresh(customer.id).stage, rules.STAGE_INTENT)

    def test_dead_code_is_delegated_and_single_writer(self):
        """D71：refresh_last_followup 委托唯一入口；last_followup_at 只有一个写入点。"""
        writers = []
        for path in (ROOT / "shenhui_app").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
                for node in ast.walk(fn):
                    if (isinstance(node, ast.Attribute)
                            and node.attr == "last_followup_at"
                            and isinstance(node.ctx, ast.Store)):
                        writers.append((path.name, fn.name))
        self.assertEqual(writers, [("customer_service.py", "refresh_last_followup_times")],
                         "last_followup_at 只允许由 refresh_last_followup_times 维护")

        source = (ROOT / "shenhui_app" / "services"
                  / "customer_health_service.py").read_text(encoding="utf-8")
        self.assertIn("refresh_last_followup_times", source,
                      "死代码 refresh_last_followup 必须委托唯一入口")

    def test_delegated_refresh_keeps_last_followup_at_current(self):
        u = self.users()
        customer = self.customer("F002", "委托刷新", stage=rules.STAGE_INTENT,
                                 owner=u["staff_a"], days_ago=None)
        self.assertIsNone(self.fresh(customer.id).last_followup_at)
        stamp = datetime.now() - timedelta(days=3)
        db.session.add(CustomerFollowup(
            customer_id=customer.id, follow_date=stamp.date(), way="电话",
            content="委托刷新链路验证，内容不少于十个字。",
            owner_id=u["staff_a"].id, owner_name=u["staff_a"].real_name,
            status="active"))
        db.session.commit()
        health.refresh_last_followup(self.fresh(customer.id))
        db.session.commit()
        fresh = self.fresh(customer.id)
        self.assertEqual(fresh.last_followup_at, datetime(stamp.year, stamp.month,
                                                          stamp.day))
        self.assertEqual(fresh.last_followup_date, stamp.date())


if __name__ == "__main__":
    unittest.main(verbosity=2)
