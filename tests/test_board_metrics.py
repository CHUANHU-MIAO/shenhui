"""维护看板 8 类指标（V1.3 §8.3 表 8-2 / 缺陷 D55）。

覆盖口径与数据范围（每条都造**可判别**的夹具，不只断言「有数字」）：

1. 客户总量与新增：新增以建档日期分桶（C2），按阶段 / 部门聚合；
2. 板块对比：只统计国内 / 国外，未分类单列不进对比（C1）；
3. 阶段分布：六阶段占比；
4. 跟进频次：不计作废、更正按 1 条算、分母不含公共池（C4）；
5. 回收与释放：释放数量按**流水里的原部门**统计，释放后部门被清空、甚至被别的
   部门接手也仍归原部门（C5 / A5）；
6. 认领转化：分母＝审批通过的认领单（C3）；成交判定**默认不限时间窗**，
   只有看板筛选传入 `deal_window_days` 才收窄；
7. 停滞客户：复用 `customer_health_service` 口径；
8. 数据范围：员工 / 经理 / 总经理看到的数字不同且符合范围（R5-6）；
9. 统计窗口配置化：改 `crm_stats_period_days` 后指标数字随之变化（AGENTS §2.7）。

独立 PostgreSQL 库 runtime_board_metrics（D25：setup_env 硬赋值 DATA_DIR 并清污染变量）。
"""
import os
import sys
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_board_metrics")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from domain import customer as rules  # noqa: E402
from extensions import db  # noqa: E402
from models import (SEGMENT_DOMESTIC, SEGMENT_FOREIGN, SEGMENT_UNCLASSIFIED,  # noqa: E402
                    Customer, CustomerClaim, CustomerCoOwner, CustomerFollowup,
                    CustomerRecycleCandidate, CustomerRelation,
                    CustomerStageHistory, CustomerTransfer, Dept, Permission,
                    Role, User, set_setting)
from services import crm_stats_service as stats  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402

NO = "BM-"
TODAY = date.today()
# 固定「今天」＝真实今天：flow.release/claim 用 datetime.now() 写流水，窗口必须对得上。
NOW = datetime.combine(TODAY, time(9, 0))


def _created(days_ago):
    return NOW - timedelta(days=days_ago)


class BoardMetricsBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
            cls._seed_org()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    # ------------------------------------------------------------ 组织夹具
    @classmethod
    def _role(cls, name):
        row = Role.query.filter_by(name=name).first()
        if row is None:
            row = Role(name=name)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _dept(cls, name, segment, sort):
        row = Dept.query.filter_by(name=name).first()
        if row is None:
            row = Dept(name=name, sort=sort, dept_type="sales", segment=segment)
            db.session.add(row)
            db.session.commit()
        row.segment = segment
        row.dept_type = "sales"
        db.session.commit()
        return row

    @classmethod
    def _user(cls, username, name, role, dept, mgr=False):
        row = User.query.filter_by(username=username).first()
        if row is None:
            row = User(username=username, password_hash="x")
            db.session.add(row)
        row.real_name = name
        row.role_id = role.id
        row.dept_id = dept.id if dept else None
        row.is_dept_manager = mgr
        row.status = "启用"
        row.must_change_password = False
        db.session.commit()
        return row

    @classmethod
    def _seed_org(cls):
        # 统计口径相关设置：清空销售部门白名单（只验证范围维度）；停滞阈值 30 天
        set_setting("crm_sales_depts", "")
        set_setting("crm_stale_days", "30")
        db.session.commit()

        cls._clean()

        staff_role = cls._role("员工")
        mgr_role = cls._role("部门经理")
        gm_role = cls._role("总经理")
        super_role = cls._role("超级管理员")

        cls.dept_cn = cls._dept(NO + "国内销售部", SEGMENT_DOMESTIC, 81)
        cls.dept_ov = cls._dept(NO + "国外销售部", SEGMENT_FOREIGN, 82)

        cls.u_staff_cn = cls._user("bm_staff_cn", NO + "员工甲", staff_role, cls.dept_cn)
        cls.u_staff_cn2 = cls._user("bm_staff_cn2", NO + "员工乙", staff_role, cls.dept_cn)
        cls.u_staff_ov = cls._user("bm_staff_ov", NO + "员工丙", staff_role, cls.dept_ov)
        cls.u_manager_cn = cls._user("bm_manager_cn", NO + "经理甲", mgr_role,
                                     cls.dept_cn, mgr=True)
        cls.u_manager_ov = cls._user("bm_manager_ov", NO + "经理乙", mgr_role,
                                     cls.dept_ov, mgr=True)
        cls.u_gm = cls._user("bm_gm", NO + "总经理", gm_role, cls.dept_cn)
        cls.u_super = cls._user("bm_super", NO + "超管", super_role, cls.dept_cn)

        # 页面渲染需要 customer.view 权限（超管直通，但经理/员工要看权限矩阵）
        for dept in (cls.dept_cn, cls.dept_ov):
            for action in ("view", "edit"):
                if not Permission.query.filter_by(
                        dept_id=dept.id, module="customer", action=action).first():
                    db.session.add(Permission(dept_id=dept.id, module="customer",
                                              action=action, allowed=True))
        db.session.commit()

    @classmethod
    def _clean(cls):
        """清空本库所有客户相关行。

        本文件独占 ``runtime_board_metrics`` 库，且精确计数（8 家私有客户）要求
        库里没有别处混入的客户行；因此这里整表清理客户及其从属表，而不是只删
        ``BM-`` 前缀（历史上把多个测试文件塞进同一进程时会串库，只删前缀会留下
        其他文件的夹具，把精确计数撑大）。删除顺序照顾外键：先从属表后主表。
        """
        CustomerStageHistory.query.delete()
        CustomerFollowup.query.delete()
        CustomerCoOwner.query.delete()
        CustomerClaim.query.delete()
        CustomerTransfer.query.delete()
        CustomerRecycleCandidate.query.delete()
        CustomerRelation.query.delete()
        Customer.query.delete()
        db.session.commit()

    def setUp(self):
        db.session.rollback()
        # 「本期」窗口回到基线：本文件有用例会改这个系统设置，
        # 用例之间必须互不串味（改坏了也不影响后面的断言）。
        # 「认领后成交窗口」已是看板筛选参数，不再落库，无需复位。
        set_setting(stats.PERIOD_DAYS_SETTING, str(stats.DEFAULT_PERIOD_DAYS))
        self._clean()
        self._seed_customers()

    # ------------------------------------------------------------ 客户夹具
    def user(self, attr):
        return db.session.get(User, getattr(self, attr).id)

    def customer(self, no, name, *, owner=None, dept=None, segment=None,
                 stage=rules.STAGE_DEFAULT, days_ago=10, pool="private",
                 created_at=None):
        row = Customer.query.filter_by(customer_no=NO + no).first()
        if row is None:
            row = Customer(customer_no=NO + no, name=name)
            db.session.add(row)
            db.session.flush()
        owner = db.session.get(User, owner.id) if owner is not None else None
        row.name = name
        row.std_name = name
        row.stage = stage
        row.region = "邯郸"
        row.pool_status = pool
        row.owner_id = owner.id if owner else None
        row.owner_name = owner.real_name if owner else None
        row.dept_id = (dept.id if dept is not None
                       else (owner.dept_id if owner else None))
        row.segment = segment or SEGMENT_UNCLASSIFIED
        row.created_at = created_at or _created(days_ago)
        row.claim_status = ""
        db.session.commit()
        return db.session.get(Customer, row.id)

    def _seed_customers(self):
        """固定夹具：8 家私有客户 + 1 家公共池客户。"""
        self.c_a1 = self.customer("101", NO + "甲线索", owner=self.u_staff_cn,
                                  dept=self.dept_cn, segment=SEGMENT_DOMESTIC,
                                  stage=rules.STAGE_DEFAULT, days_ago=3)
        self.c_a2 = self.customer("102", NO + "甲老意向", owner=self.u_staff_cn,
                                  dept=self.dept_cn, segment=SEGMENT_DOMESTIC,
                                  stage=rules.STAGE_INTENT, days_ago=200)
        self.c_b1 = self.customer("103", NO + "乙成交", owner=self.u_staff_cn2,
                                  dept=self.dept_cn, segment=SEGMENT_DOMESTIC,
                                  stage=rules.STAGE_DEAL, days_ago=40)
        self.c_o1 = self.customer("104", NO + "丙新线索", owner=self.u_staff_ov,
                                  dept=self.dept_ov, segment=SEGMENT_FOREIGN,
                                  stage=rules.STAGE_DEFAULT, days_ago=0)
        self.c_o2 = self.customer("105", NO + "丙意向", owner=self.u_staff_ov,
                                  dept=self.dept_ov, segment=SEGMENT_FOREIGN,
                                  stage=rules.STAGE_INTENT, days_ago=10)
        self.c_u1 = self.customer("106", NO + "甲未分类", owner=self.u_staff_cn,
                                  dept=self.dept_cn, segment=SEGMENT_UNCLASSIFIED,
                                  stage=rules.STAGE_DEFAULT, days_ago=5)
        self.c_pub = self.customer("107", NO + "公共池客户", owner=None,
                                   dept=None, segment=SEGMENT_DOMESTIC,
                                   stage=rules.STAGE_DEFAULT, days_ago=1,
                                   pool="public")
        self.c_s1 = self.customer("108", NO + "甲停滞", owner=self.u_staff_cn,
                                  dept=self.dept_cn, segment=SEGMENT_DOMESTIC,
                                  stage=rules.STAGE_INTENT, days_ago=300)
        self.c_co = self.customer("109", NO + "乙协办客户", owner=self.u_staff_cn2,
                                  dept=self.dept_cn, segment=SEGMENT_DOMESTIC,
                                  stage=rules.STAGE_DEFAULT, days_ago=20)
        db.session.add(CustomerCoOwner(customer_id=self.c_co.id,
                                       user_id=self.u_staff_cn.id, status="active",
                                       added_by=self.u_staff_cn2.id, added_at=NOW))
        db.session.commit()

    def add_followup(self, customer, days_ago, *, status="active", content="进展内容",
                     corrected_from=None, user=None):
        row = CustomerFollowup(
            customer_id=customer.id,
            follow_date=TODAY - timedelta(days=days_ago),
            way="电话",
            content=content,
            next_at=NOW,
            next_date=TODAY,
            user_id=(user or self.u_staff_cn).id,
            owner_id=(user or self.u_staff_cn).id,
            status=status,
            corrected_from=corrected_from,
        )
        db.session.add(row)
        db.session.commit()
        return row

    def board(self, user, **kwargs):
        return stats.board_stats(user, today=TODAY, **kwargs)

    # ------------------------------------------------------------ 1. 总量与新增
    def test_01_new_buckets_follow_created_at(self):
        """新增以建档日期分桶（C2），不是更新时间。"""
        data = self.board(self.user("u_gm"))
        buckets = {b["label"]: b["count"] for b in data["overview"]["new_buckets"]}

        self.assertEqual(data["overview"]["total"], 8, "公共池客户不计入私有看板")
        self.assertEqual(buckets["今日"], 1, "只有今天建档的丙新线索算今日")
        self.assertEqual(buckets["近 7 天"], 3, "0 / 3 / 5 天前建档的三家")
        self.assertEqual(buckets["近 30 天"], 5, "再加 10 / 20 天前建档的两家")
        self.assertEqual(buckets["近 90 天"], 6, "再加 40 天前建档的成交客户")
        self.assertEqual(data["overview"]["new_in_period"], 5)
        # 200 天 / 300 天前的两家不在任何 90 天窗内
        by_stage = {row["stage"]: row["count"] for row in data["overview"]["by_stage"]}
        self.assertEqual(by_stage["线索"], 4)
        self.assertEqual(by_stage["意向"], 3)
        self.assertEqual(by_stage["成交"], 1)
        self.assertEqual(by_stage["无效"], 0)

    def test_01b_today_bucket_is_calendar_today(self):
        """「今日」必须是当天，不能把昨天也算进来（分桶边界）。"""
        self.customer("110", NO + "昨天建档", owner=self.u_staff_cn,
                      dept=self.dept_cn, segment=SEGMENT_DOMESTIC, days_ago=1)
        data = self.board(self.user("u_gm"))
        buckets = {b["label"]: b["count"] for b in data["overview"]["new_buckets"]}
        self.assertEqual(buckets["今日"], 1, "昨天建档的不算今日")
        self.assertEqual(buckets["近 7 天"], 4, "昨天建档的算近 7 天")

    # ------------------------------------------------------------ 2. 板块对比
    def test_02_segment_comparison_excludes_unclassified(self):
        data = self.board(self.user("u_gm"))["segments"]
        items = {row["segment"]: row for row in data["rows"]}

        self.assertEqual(list(items), [SEGMENT_DOMESTIC, SEGMENT_FOREIGN],
                         "对比只含国内 / 国外两列")
        self.assertEqual(len(data["rows"]), 2, "未分类不得作为第三个板块出现")
        self.assertEqual(items[SEGMENT_DOMESTIC]["total"], 5)
        self.assertEqual(items[SEGMENT_DOMESTIC]["new"], 2)
        self.assertEqual(items[SEGMENT_DOMESTIC]["deal"], 1)
        self.assertEqual(items[SEGMENT_DOMESTIC]["stale"], 3)
        self.assertEqual(items[SEGMENT_FOREIGN]["total"], 2)
        self.assertEqual(items[SEGMENT_FOREIGN]["new"], 2)
        self.assertEqual(items[SEGMENT_FOREIGN]["deal"], 0)
        self.assertEqual(items[SEGMENT_FOREIGN]["stale"], 0)
        # 未分类单列：只报总量，不进 items
        self.assertEqual(data["unclassified"]["segment"], SEGMENT_UNCLASSIFIED)
        self.assertEqual(data["unclassified"]["total"], 1)
        self.assertNotIn(SEGMENT_UNCLASSIFIED, items)

    # ------------------------------------------------------------ 3. 阶段分布
    def test_03_stage_distribution_percentages(self):
        stages = {row["stage"]: row for row in self.board(self.user("u_gm"))["stages"]}
        self.assertEqual(stages["线索"], {"stage": "线索", "count": 4, "pct": 50.0})
        self.assertEqual(stages["意向"], {"stage": "意向", "count": 3, "pct": 37.5})
        self.assertEqual(stages["成交"], {"stage": "成交", "count": 1, "pct": 12.5})
        self.assertEqual(stages["流失"]["pct"], 0.0)
        self.assertEqual(stages["停业"]["count"], 0)
        self.assertEqual(stages["无效"]["count"], 0)

    # ------------------------------------------------------------ 4. 跟进频次
    def test_04_followup_frequency_ignores_voided_and_public(self):
        """C4：不计作废、更正按 1 条算、分母不含公共池。"""
        f_old = self.add_followup(self.c_a1, 5, content="第一次跟进内容")
        self.add_followup(self.c_a1, 5, content="第一次跟进内容(更正)",
                          corrected_from=f_old.id)
        self.add_followup(self.c_a1, 2, content="第二次跟进内容")
        self.add_followup(self.c_a1, 1, content="已作废的跟进", status="deleted")
        # 公共池客户的进展不得进入统计（分母不含公共池）
        self.add_followup(self.c_pub, 1, content="公共池跟进")

        gm = self.board(self.user("u_gm"))["followups"]
        # 有效 = 更正后的 1 条 + 第二次 1 条 = 2；作废与公共池都不算
        self.assertEqual(gm["valid_records"], 2)
        self.assertEqual(gm["records_in_window"], 2, "两条有效进展都在 7 天窗内")
        self.assertEqual(gm["customers"], 8, "分母＝当前有归属客户（不含公共池）")
        self.assertEqual(gm["owners"], 3, "三家主负责人去重")
        self.assertEqual(gm["per_capita_weekly"], 0.7, "2 条 / 3 人，保留一位小数")
        self.assertEqual(gm["avg_interval_days"], 3.0, "同一客户相邻两次间隔 3 天")
        self.assertEqual(gm["interval_customers"], 1)

        staff = self.board(self.user("u_staff_cn"))["followups"]
        self.assertEqual(staff["customers"], 5, "员工甲：4 家主负责 + 1 家协办")
        # 协办客户的主负责人是员工乙，因此本视图的「人均」分母是 2 名主负责人
        self.assertEqual(staff["owners"], 2)
        self.assertEqual(staff["per_capita_weekly"], 1.0, "2 条 / 2 名主负责人")
        self.assertEqual(staff["valid_records"], 2)

    # ------------------------------------------------------------ 5. 回收与释放
    def test_05_release_counted_by_flow_original_dept(self):
        """C5/A5：释放后部门被清空（甚至被别部门接手），仍按流水原部门统计。"""
        c1 = self.customer("201", NO + "待释放甲", owner=self.u_staff_cn,
                           dept=self.dept_cn, segment=SEGMENT_DOMESTIC)
        c2 = self.customer("202", NO + "待释放乙", owner=self.u_staff_cn2,
                           dept=self.dept_cn, segment=SEGMENT_DOMESTIC)
        c3 = self.customer("203", NO + "释放后被接手", owner=self.u_staff_cn,
                           dept=self.dept_cn, segment=SEGMENT_DOMESTIC)

        flow.release(c1, actor=self.u_staff_cn, reason="LONG_NO_DEAL")
        flow.release(c2, actor=self.u_staff_cn2, reason="NO_DEMAND")
        flow.release(c3, actor=self.u_staff_cn, reason="LONG_NO_DEAL")

        # A5：释放清空归属部门，原部门只在流水里
        self.assertIsNone(db.session.get(Customer, c1.id).dept_id)
        self.assertIsNone(db.session.get(Customer, c3.id).dept_id)

        # c3 被国外部员工认领：客户当前部门变成国外部，但释放事件仍属国内部
        claim = flow.claim(db.session.get(Customer, c3.id), self.u_staff_ov,
                           actor=self.u_staff_ov, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(claim, True, actor=self.u_gm)
        fresh3 = db.session.get(Customer, c3.id)
        self.assertEqual(fresh3.dept_id, self.dept_ov.id)
        self.assertEqual(fresh3.segment, SEGMENT_FOREIGN)

        gm = self.board(self.user("u_gm"))["releases"]
        self.assertEqual(gm["count"], 3)
        self.assertEqual({row["label"]: row["count"] for row in gm["by_reason"]},
                         {"长期未成交": 2, "客户无需求": 1})
        self.assertEqual({row["label"]: row["count"] for row in gm["by_dept"]},
                         {NO + "国内销售部": 3},
                         "释放量必须按流水里的原部门归集")

        mgr_cn = self.board(self.user("u_manager_cn"))["releases"]
        self.assertEqual(mgr_cn["count"], 3, "原部门经理看得到本部门释放量")
        mgr_ov = self.board(self.user("u_manager_ov"))["releases"]
        self.assertEqual(mgr_ov["count"], 0,
                         "接手部门不得把别人的释放事件算到自己头上（C5）")

        self.assertEqual(self.board(self.user("u_staff_cn"))["releases"]["count"], 2)
        self.assertEqual(self.board(self.user("u_staff_cn2"))["releases"]["count"], 1)

    # ------------------------------------------------------------ 6. 认领转化
    def test_06_claim_conversion_denominator_is_approved(self):
        """C3：分母＝审批通过的认领单；成交＝认领后阶段变为成交。"""
        p1 = self.customer("301", NO + "认领成一", owner=None, dept=None,
                           segment=SEGMENT_DOMESTIC, pool="public")
        p2 = self.customer("302", NO + "认领成二", owner=None, dept=None,
                           segment=SEGMENT_DOMESTIC, pool="public")
        p3 = self.customer("303", NO + "认领被驳回", owner=None, dept=None,
                           segment=SEGMENT_DOMESTIC, pool="public")

        r1 = flow.claim(p1, self.u_staff_cn, actor=self.u_staff_cn, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(r1, True, actor=self.u_gm)
        r2 = flow.claim(p2, self.u_staff_cn2, actor=self.u_staff_cn2, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(r2, True, actor=self.u_gm)
        r3 = flow.claim(p3, self.u_staff_cn, actor=self.u_staff_cn, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(r3, False, actor=self.u_gm, opinion="条件不符")

        # p1 认领通过后推进到成交（写阶段流水，落在 approved_at 之后）
        fresh1 = db.session.get(Customer, p1.id)
        fresh1.stage = rules.STAGE_DEAL
        db.session.add(CustomerStageHistory(
            customer_id=p1.id, from_stage=rules.STAGE_DEFAULT,
            to_stage=rules.STAGE_DEAL, source="manual",
            operator_id=self.u_staff_cn.id,
            operator_name=self.u_staff_cn.real_name,
            created_at=datetime.now()))
        db.session.commit()

        gm = self.board(self.user("u_gm"))["claims"]
        self.assertEqual(gm["count"], 3)
        self.assertEqual((gm["approved"], gm["rejected"], gm["pending"]), (2, 1, 0))
        self.assertEqual(gm["approval_rate"], 66.7, "2 / (2+1)")
        self.assertEqual(gm["conversion_deals"], 1)
        self.assertEqual(gm["conversion_rate"], 50.0, "分母是审批通过的 2 单，不是 3 单")
        self.assertIsNone(gm["deal_window_days"], "C3 默认不限成交时间窗")

        staff = self.board(self.user("u_staff_cn"))["claims"]
        self.assertEqual(staff["count"], 2, "只算本人提交的认领单")
        self.assertEqual(staff["approved"], 1)
        self.assertEqual(staff["conversion_rate"], 100.0)

        self.assertEqual(self.board(self.user("u_staff_ov"))["claims"]["count"], 0)

    def test_06b_deal_beyond_window_counted_when_unlimited(self):
        """C3：成交判定**默认不限时间窗**——认领后很久才成交也必须计入。

        造一笔「审批通过后第 300 天（即 400 天前通过、100 天前成交）」的成交：
        不传窗口时必须计入；看板筛选传 90 天窗口后才落到窗外。
        """
        p = self.customer("311", NO + "远期成交", owner=None, dept=None,
                          segment=SEGMENT_DOMESTIC, pool="public")
        claim = flow.claim(p, self.u_staff_cn, actor=self.u_staff_cn, reason="测试认领理由", followup_plan="测试跟进计划")
        flow.approve_claim(claim, True, actor=self.u_gm)
        row = db.session.get(CustomerClaim, claim.id)
        self.assertEqual(row.status, "approved")
        # 审批时间前移 400 天，成交流水落在审批后第 300 天（远超任何常见窗口）
        row.approved_at = NOW - timedelta(days=400)
        db.session.add(CustomerStageHistory(
            customer_id=p.id, from_stage=rules.STAGE_DEFAULT,
            to_stage=rules.STAGE_DEAL, source="manual",
            operator_id=self.u_staff_cn.id,
            operator_name=self.u_staff_cn.real_name,
            created_at=NOW - timedelta(days=100)))
        db.session.commit()

        # 1) 不传窗口 = 不限：认领后曾变为成交即计入，哪怕过了 300 天
        gm = self.board(self.user("u_gm"))["claims"]
        self.assertEqual(gm["approved"], 1)
        self.assertIsNone(gm["deal_window_days"], "不传筛选 = 不限时间窗")
        self.assertEqual(gm["conversion_deals"], 1,
                         "不限窗口时，认领后超过窗口才成交的客户必须计入")
        self.assertEqual(gm["conversion_rate"], 100.0)

        # 2) 看板筛选 90 天：同一笔成交（第 300 天）落在窗口外，不再计入
        narrow = self.board(self.user("u_gm"), deal_window_days=90)["claims"]
        self.assertEqual(narrow["deal_window_days"], 90)
        self.assertEqual(narrow["approved"], 1, "分母不受成交窗口影响")
        self.assertEqual(narrow["conversion_deals"], 0, "90 天窗外的成交不计入")
        self.assertEqual(narrow["conversion_rate"], 0.0)

        # 3) 窗口内的成交仍要计入（窗口不是「一律不算」）
        wide = self.board(self.user("u_gm"), deal_window_days=365)["claims"]
        self.assertEqual(wide["conversion_deals"], 1, "365 天窗内（第 300 天）计入")

    # ------------------------------------------------------------ 7. 停滞
    def test_07_stale_reuses_health_threshold(self):
        gm = self.board(self.user("u_gm"))
        stale_ids = {row["id"] for row in gm["stale"]}
        self.assertEqual(stale_ids, {self.c_a2.id, self.c_b1.id, self.c_s1.id})
        self.assertEqual(gm["stale_count"], 3)
        self.assertEqual(gm["healthy_count"], 5)
        self.assertEqual(gm["stale_days"], 30, "阈值读系统设置（B1 默认 30）")

    # ------------------------------------------------------------ 8. 数据范围
    def test_08_scope_staff_manager_gm_differ(self):
        """R5-6：员工看本人、经理看部门、总经理看全局。"""
        staff = self.board(self.user("u_staff_cn"))
        staff2 = self.board(self.user("u_staff_cn2"))
        mgr_cn = self.board(self.user("u_manager_cn"))
        mgr_ov = self.board(self.user("u_manager_ov"))
        gm = self.board(self.user("u_gm"))

        # 总量：员工甲 5（4 主负责 + 1 协办） < 本部门经理 6 < 总经理 8
        self.assertEqual(staff["total"], 5)
        self.assertEqual(staff2["total"], 2)
        self.assertEqual(mgr_cn["total"], 6)
        self.assertEqual(mgr_ov["total"], 2)
        self.assertEqual(gm["total"], 8)
        self.assertLess(staff["total"], mgr_cn["total"])
        self.assertLess(mgr_cn["total"], gm["total"])
        self.assertEqual(mgr_cn["total"] + mgr_ov["total"], gm["total"],
                         "两位部门经理之和 == 总经理全局（不相交不遗漏）")

        # 员工甲只看到自己主负责/协办的客户，按部门聚合只落在国内销售部
        self.assertEqual({row["label"]: row["total"] for row in staff["overview"]["by_dept"]},
                         {NO + "国内销售部": 5})
        self.assertNotIn(NO + "国外销售部",
                         {row["label"] for row in staff["overview"]["by_dept"]})

        # 经理甲只看本部门：阶段分布与员工甲不同（多出员工乙的成交客户）
        staff_stages = {row["stage"]: row["count"] for row in staff["stages"]}
        mgr_stages = {row["stage"]: row["count"] for row in mgr_cn["stages"]}
        self.assertEqual(staff_stages["成交"], 0)
        self.assertEqual(mgr_stages["成交"], 1)
        self.assertEqual(mgr_stages["线索"], 3)
        self.assertEqual(mgr_stages["意向"], 2)
        self.assertEqual({row["label"]: row["total"] for row in mgr_cn["overview"]["by_dept"]},
                         {NO + "国内销售部": 6})

        # 经理乙只看国外部
        self.assertEqual({row["label"]: row["total"] for row in mgr_ov["overview"]["by_dept"]},
                         {NO + "国外销售部": 2})
        self.assertEqual({row["stage"]: row["count"] for row in mgr_ov["stages"]}["线索"], 1)

        # 超管＝全局（与总经理同口径）
        self.assertEqual(self.board(self.user("u_super"))["total"], 8)

    # ------------------------------------------------------------ 9. 页面渲染
    def test_09_board_page_renders_with_all_sections(self):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(self.u_manager_cn.id)
            sess["_fresh"] = True
        resp = client.get("/crm/board")
        self.assertEqual(resp.status_code, 200)
        body = resp.data.decode("utf-8")
        for label in ("客户总量与新增", "板块对比", "阶段分布", "跟进频次",
                      "本期释放", "认领转化", "停滞客户"):
            self.assertIn(label, body, f"看板缺少指标区块：{label}")
        # 分区扩展位：结构稳定，供后续图表/部门视图挂载；本轮不改指标口径。
        for section in ("overview", "trend", "distribution", "conversion", "stale"):
            self.assertIn(f'data-board-section="{section}"', body)
        self.assertIn('data-chart-slot="segment_stage"', body)
        self.assertIn("维护类规则设置仍在客户维护设置中", body)
        sections = self.board(self.user("u_manager_cn"))["board_sections"]
        self.assertEqual(
            [item["id"] for item in sections],
            ["overview", "trend", "distribution", "conversion", "stale"],
        )

    # ------------------------------------------------- 10. 统计窗口配置化
    def test_10_period_days_setting_changes_metrics(self):
        """AGENTS §2.7：改 `crm_stats_period_days` → 看板数字随之变化。

        不只是断言「配置存进去了」：同一批夹具在 30 天窗口与 5 天窗口下，
        本期新增（整体与板块两处）必须给出不同的、可判别的数字。
        """
        # 夹具建档距今天数：0 / 3 / 5 / 10 / 20 / 40 / 200 / 300
        wide = self.board(self.user("u_gm"))
        self.assertEqual(wide["overview"]["period_days"], 30, "未配置时读基线默认 30")
        self.assertEqual(wide["overview"]["new_in_period"], 5)

        set_setting(stats.PERIOD_DAYS_SETTING, "5")
        db.session.commit()
        narrow = self.board(self.user("u_gm"))
        self.assertEqual(narrow["overview"]["period_days"], 5, "配置立刻生效（无需重启）")
        self.assertEqual(narrow["overview"]["new_in_period"], 3,
                         "5 天窗内只有 0 / 3 / 5 天前建档的三家")
        items = {row["segment"]: row for row in narrow["segments"]["rows"]}
        self.assertEqual(items[SEGMENT_DOMESTIC]["new"], 1)
        self.assertEqual(items[SEGMENT_FOREIGN]["new"], 1)
        # 窗口只影响「新增类」，总量与阶段分布不随窗口变
        self.assertEqual(narrow["overview"]["total"], wide["overview"]["total"])

        # 非法值（0 / 负数 / 非数字）一律 fail-safe 回基线默认 30，不留脏口径
        for bad in ("0", "-7", "abc"):
            set_setting(stats.PERIOD_DAYS_SETTING, bad)
            db.session.commit()
            self.assertEqual(self.board(self.user("u_gm"))["overview"]["period_days"], 30,
                             f"非法值 {bad!r} 必须回落到默认 30")

        set_setting(stats.PERIOD_DAYS_SETTING, "")
        db.session.commit()
        self.assertEqual(self.board(self.user("u_gm"))["overview"]["new_in_period"], 5,
                         "留空 = 用默认窗口")

    def test_10b_claim_deal_window_defaults_to_unlimited(self):
        """认领后成交窗口是看板筛选（不是系统设置）：默认不限，只认白名单天数。"""
        self.assertEqual(self.board(self.user("u_gm"))["claims"]["deal_window_days"], None)
        self.assertEqual(stats.parse_claim_window(None), None)
        self.assertEqual(stats.parse_claim_window(""), None, "空值 = 不限")
        for bad in ("0", "-1", "x", "45", "3650"):
            self.assertEqual(stats.parse_claim_window(bad), None,
                             f"{bad!r} 不在白名单，按不限处理")
        for days in stats.CLAIM_WINDOW_OPTIONS:
            self.assertEqual(stats.parse_claim_window(str(days)), days)
        self.assertEqual(stats.crm_stats_period_days(), 30)



if __name__ == "__main__":
    unittest.main(verbosity=2)
