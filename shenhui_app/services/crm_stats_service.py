"""客户看板聚合服务（V1.3 §8.3 表 8-2；缺陷 D55）。

本模块把表 8-2 的**八类指标**做成服务层纯查询聚合，**不新建统计表、不引入
APScheduler**：V1.3 §8.4 的「每日定时任务写统计表」属 P1（看板日聚合表与性能
优化），本波先按「打开即算」实现，先把口径与权限钉死，后续替换成读统计表时
只换取数、不动口径。

八类指标与落点
--------------
| 表 8-2 指标        | 本模块入口                 | 客户已裁定口径            |
|--------------------|----------------------------|---------------------------|
| 客户总量与新增     | :func:`customer_totals`    | C2：新增以**建档日期**为准 |
| 板块对比           | :func:`segment_comparison` | C1：板块来自**部门**（`customers.segment`）；未分类单列不进对比 |
| 客户分布地图       | **未实现**（P1）           | —                         |
| 阶段分布           | :func:`stage_distribution` | 六阶段占比（R1-5）        |
| 停滞客户           | :func:`stale_customers`    | R5-3；复用 `customer_health_service` 的停滞口径 |
| 跟进频次           | :func:`followup_frequency` | C4：只算**有效**记录（不计作废、更正按 1 条）；分母＝当前有归属客户 |
| 回收与释放         | :func:`release_and_recycle`| C5 / A5：释放数量与原因分布**从 `customer_transfers.from_dept_id` 取原部门** |
| 认领转化           | :func:`claim_conversion`   | C3：分母＝**审批通过的认领单**；成交＝认领后阶段变为成交（**默认不限时间窗**，可按看板筛选传 ``deal_window_days``） |

统计窗口（AGENTS §2.7 配置优先 / 2026-12-10 口径调整）
------------------------------------------------------
本模块的窗口**不硬编码**在代码里，但两类窗口的归属不同：

* ``crm_stats_period_days``（「本期」窗口，默认 30 天）是**系统级口径**，
  读系统设置（设置页见 ``blueprints/settings.py`` 的 ``SECTION_KEYS["crm"]``）；
* 「认领后成交窗口」是**看板页筛选**（query 参数 ``claim_window``），
  由路由解析后经 ``deal_window_days`` 显式传给 :func:`claim_conversion`。
  它属于"这次怎么看"，不再读系统设置、也不再由设置页维护。

「本期」窗口的读取发生在**每次调用**（打开看板即算），因此保存设置后无需重启、
下次打开看板就变。

数据范围（AGENTS §2.4 / R5-6）
-------------------------------
R5-6「看板数据按登录人的数据范围聚合，员工看本人、经理看部门、总经理看全局」。
所有**客户维度**的聚合**只允许**经 :func:`_scoped_customers` 取数，它内部调用
统一数据范围函数 ``utils.customer_scope.customer_query``（与列表 / 详情 / 导出 /
AI 工具同一口径），本模块**不再自己拼过滤条件**（不写 ``role == 'manager'`` 之类
的分支）。

例外且必须说明的两处（**不是绕过范围函数，而是范围函数表达不了**）：

* **释放事件（回收与释放）** 按 C5/A5 从 ``customer_transfers`` 统计。释放动作会把
  ``customers.dept_id`` / ``owner_id`` 清空（A5），客户随后可能被别的部门认领、板块
  也随之改变；此时用「客户当前可见集合」回捞流水会**漏掉**这条释放事件（它已不在
  原部门的当前范围里），也会把「后来接手部门」的事件算到原部门头上。因此释放事件
  只能按流水里的 ``from_dept_id`` / ``from_user_id``（释放**那一刻**的原归属）过滤，
  这正是客户裁定的 C5 口径。该过滤集中在 :func:`_release_transfer_query` 一处，
  按 ``PermissionContext`` 的角色维度是 ``customer_query`` 的镜像（经理=本部门、
  员工=本人主负责、总经理/超管=全部）。
* **认领单（认领转化）** 的主体是 ``customer_claims``（认领人 + 审批状态），客户范围
  函数无法表达「谁的认领单」；因此按 ``CustomerClaim.claimant_id``（员工=本人、
  经理=本部门认领人、总经理/超管=全部）过滤，同样集中在 :func:`_claim_query` 一处。

其余所有指标（总量 / 新增 / 板块 / 阶段 / 跟进频次 / 停滞 / 回收候选处置）都先用
``customer_query`` 取可见客户集合，再在该集合上聚合。
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta
from typing import Iterable, Optional

from sqlalchemy import false

from config import crm_stale_days
from domain import customer as customer_rules
from domain import customer_pool as pool_rules
from domain.context import GM, MANAGER, STAFF, SUPER, PermissionContext
from extensions import db
from models import (SEGMENT_DOMESTIC, SEGMENT_FOREIGN, SEGMENT_UNCLASSIFIED,
                    Customer, CustomerClaim, CustomerFollowup,
                    CustomerRecycleCandidate, CustomerStageHistory,
                    CustomerTransfer, Dept, User, normalize_segment)
from services import customer_health_service as health
from utils.context_factory import build_permission_context
from utils.customer_scope import customer_query

# ---------------------------------------------------------------------------
# 口径常量与系统设置（模板不写数字，全部从这里带出去）
# ---------------------------------------------------------------------------

# 「本期」默认窗口（天）：新增、释放、认领三类指标共用。
# 这只是**基线默认值**：实际生效值读系统设置 ``crm_stats_period_days``
# （AGENTS §2.7 配置优先；设置页见 blueprints/settings.py 的 SECTION_KEYS["crm"]）。
DEFAULT_PERIOD_DAYS = 30

# 系统设置键（设置页「客户维护设置」卡片；值均为正整数或留空）。
PERIOD_DAYS_SETTING = "crm_stats_period_days"

# C3「认领后成交窗口」= 看板页筛选（不是系统设置项，2026-12-10 起）。
# ``None`` = 不限时间窗（默认口径）；可选值即看板下拉的候选，页面不复制数字。
CLAIM_WINDOW_OPTIONS = (30, 60, 90, 180)

# 「人均周进展条数」的周窗口（天）。
WEEK_DAYS = 7

# 新增量分桶（V1.3 表 8-2「按时间段统计新增量」）；首个桶 days=0 表示「今天当天」。
NEW_BUCKETS = ((0, "今日"), (7, "近 7 天"), (30, "近 30 天"), (90, "近 90 天"))

# 板块对比的两列（C1：未分类单列，**不进对比**）。
SEGMENT_COMPARISON = (SEGMENT_DOMESTIC, SEGMENT_FOREIGN)
SEGMENT_BOARD_LABELS = {
    SEGMENT_DOMESTIC: "国内贸易",
    SEGMENT_FOREIGN: "国外贸易",
    SEGMENT_UNCLASSIFIED: "未分类",
}

# 释放原因编码 → 中文名（表 5-4），用于把流水 reason 分布翻译成人话。
_REASON_LABEL_TO_CODE = {item[0]: code
                         for code, item in pool_rules.RELEASE_REASONS.items()}

DEPT_FALLBACK_LABEL = "未分配部门"
REASON_FALLBACK_LABEL = "未记录原因"

# 数据范围人话标签（R5-6：员工看本人、经理看部门、总经理看全局；超管同全局）。
SCOPE_LABELS = {
    SUPER: "超管 · 全局",
    GM: "总经理 · 全局",
    MANAGER: "部门经理 · 本部门",
    STAFF: "员工 · 本人主负责/协办",
}

# 看板分区元数据：只描述"页面有哪些区块、后续图表挂哪里"，不承载统计口径。
# 后续接入可视化图表或部门定制视图时，按 ``id`` 找到分区、按 ``chart_slot``
# 插入组件即可；本轮不新增数据源、不改变任何指标。
BOARD_SECTIONS = (
    {"id": "overview", "label": "总览", "chart_slot": "overview_cards"},
    {"id": "trend", "label": "趋势", "chart_slot": "followup_trend"},
    {"id": "distribution", "label": "分布", "chart_slot": "segment_stage"},
    {"id": "conversion", "label": "转化", "chart_slot": "release_claim_funnel"},
    {"id": "stale", "label": "停滞客户", "chart_slot": "stale_table"},
)


# ---------------------------------------------------------------------------
# 配置读取（AGENTS §2.7：窗口不得硬编码；改系统设置后下次打开看板即生效）
# ---------------------------------------------------------------------------

def _positive_int_setting(key: str, default: Optional[int]) -> Optional[int]:
    """读一个正整数系统设置：未配置/非法/非正数一律回 ``default``。

    与 ``config._positive_int_setting`` 同一口径（fail-safe 不抛错），
    但不写进 ``config`` 模块，避免与其它线的配置改动冲突。
    """
    try:
        from models import get_setting

        raw = str(get_setting(key, "") or "").strip()
    except Exception:  # 无库/无上下文：回默认值，别让看板整体报错
        return default
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def crm_stats_period_days() -> int:
    """「本期」窗口天数（新增 / 释放 / 认领共用）。

    默认 30 天；系统设置 ``crm_stats_period_days`` 填正整数即生效（留空/非法回默认）。
    """
    return _positive_int_setting(PERIOD_DAYS_SETTING, DEFAULT_PERIOD_DAYS) \
        or DEFAULT_PERIOD_DAYS


def parse_claim_window(value) -> Optional[int]:
    """解析看板筛选参数 ``claim_window``（C3）。

    只接受 :data:`CLAIM_WINDOW_OPTIONS` 内的天数；空值 / 非法值 / 其它数字一律
    视为「不限」（``None``）。看板筛选是"这次怎么看"，非法输入不报错、
    也不悄悄换成某个窄窗口——否则用户会看到一张口径不明却"没报错"的看板。
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        days = int(text)
    except (TypeError, ValueError):
        return None
    return days if days in CLAIM_WINDOW_OPTIONS else None


# ---------------------------------------------------------------------------
# 上下文与统一数据范围
# ---------------------------------------------------------------------------

def resolve_context(user=None, ctx: PermissionContext | None = None) -> PermissionContext:
    """把 ``user`` / 显式 ``ctx`` 收敛成一个权限上下文（二者给一个即可）。"""
    if ctx is not None:
        return ctx
    if user is None:
        from flask import has_request_context
        from flask_login import current_user
        user = current_user if has_request_context() else None
    return build_permission_context(user)


def _scoped_customers(ctx: PermissionContext, *, include_public: bool = False) -> list:
    """当前用户可见客户集合（**唯一取数入口**，AGENTS §2.4 / R5-6）。

    默认只取私有客户（``customer_query`` 的既有口径：员工=本人主负责∪协办、
    经理=本部门、总经理/超管=全部；始终排除软删）。``include_public=True``
    才并入公共池，且公共池仍受板块闸门约束。
    """
    return customer_query(ctx, include_public=include_public).all()


def _as_date(value) -> Optional[date]:
    """把 ``date`` / ``datetime`` / ``None`` 收敛成 ``date``（新增分桶用）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _since_date(today: date, days: int) -> date:
    """窗口起点（含）：``today`` 往前 ``days`` 天。"""
    return today - timedelta(days=days)


def _since_datetime(today: date, days: int) -> datetime:
    """窗口起点的 ``datetime``（流水表按 ``created_at`` 过滤用）。

    ``created_at`` 是「当天任意时刻」，窗口起点取当天 00:00 才不漏当天记录。
    """
    return datetime.combine(_since_date(today, days), time.min)


def _dept_name_map() -> dict:
    """``dept_id -> 部门名`` 映射（按部门聚合展示用，一次取完不 N+1）。"""
    return {row.id: row.name for row in db.session.query(Dept.id, Dept.name).all()}


def _stage_counter(rows: Iterable[Customer]) -> Counter:
    """六阶段计数（未落在字典里的脏值归到「其他」，不丢量）。"""
    return Counter((getattr(c, "stage", None) or "其他") for c in rows)


# ---------------------------------------------------------------------------
# 1. 客户总量与新增（C2：新增 = 建档日期）
# ---------------------------------------------------------------------------

def customer_totals(rows: list, *, today: date,
                    period_days: Optional[int] = None) -> dict:
    """客户总量与新增（按阶段 / 按部门 / 按时间段）。

    C2：新增一律以 ``customers.created_at``（建档日期）为准，不读更新时间。
    ``period_days=None`` 时读系统设置 ``crm_stats_period_days``（默认 30）。
    """
    period_days = (crm_stats_period_days() if period_days is None
                   else period_days)
    since = _since_date(today, period_days)
    stages = _stage_counter(rows)

    new_buckets = []
    for days, label in NEW_BUCKETS:
        cutoff = _since_date(today, days)
        new_buckets.append({
            "days": days,
            "label": label,
            "count": sum(1 for c in rows
                         if (_as_date(c.created_at) or date.min) >= cutoff),
        })

    dept_map = _dept_name_map()
    by_dept = {}
    for c in rows:
        key = getattr(c, "dept_id", None)
        label = dept_map.get(key) or DEPT_FALLBACK_LABEL
        bucket = by_dept.setdefault(label, {"dept_id": key, "label": label,
                                            "total": 0, "new": 0})
        bucket["total"] += 1
        if (_as_date(c.created_at) or date.min) >= since:
            bucket["new"] += 1

    return {
        "total": len(rows),
        "period_days": period_days,
        "new_in_period": sum(1 for c in rows
                             if (_as_date(c.created_at) or date.min) >= since),
        "new_buckets": new_buckets,
        "by_stage": [
            {"stage": stage, "count": stages.get(stage, 0)}
            for stage in customer_rules.CUSTOMER_STAGES
        ],
        "by_dept": sorted(by_dept.values(),
                          key=lambda item: (-item["total"], item["dept_id"] or 0)),
    }


# ---------------------------------------------------------------------------
# 2. 板块对比（C1：按 customers.segment；未分类单列不进对比）
# ---------------------------------------------------------------------------

def segment_comparison(rows: list, *, today: date,
                       stale_ids: set | None = None,
                       period_days: Optional[int] = None) -> dict:
    """国内 / 国外板块的客户量、新增、成交、停滞并列呈现（表 8-2）。

    C1：板块取值来自 ``customers.segment``（与部门同源，迁移 0010）；**未分类
    单列**，只报总量、不参与国内/国外对比（否则「未分类」会被当成第三个板块，
    对比失真）。
    """
    period_days = (crm_stats_period_days() if period_days is None
                   else period_days)
    since = _since_date(today, period_days)
    stale_ids = stale_ids or set()

    def _item(segment: str) -> dict:
        group = [c for c in rows if normalize_segment(c.segment) == segment]
        return {
            "segment": segment,
            "label": SEGMENT_BOARD_LABELS[segment],
            "total": len(group),
            "new": sum(1 for c in group
                       if (_as_date(c.created_at) or date.min) >= since),
            "deal": sum(1 for c in group
                        if (getattr(c, "stage", None) or "") == customer_rules.STAGE_DEAL),
            "stale": sum(1 for c in group if c.id in stale_ids),
        }

    return {
        # 只含国内/国外 —— 未分类不进对比
        # 键名用 ``rows`` 而非 ``items``：Jinja 里 ``dict.items`` 会解析成方法，
        # 轮询 ``segments.items`` 会直接 TypeError。
        "rows": [_item(seg) for seg in SEGMENT_COMPARISON],
        # 未分类单列（C1）
        "unclassified": _item(SEGMENT_UNCLASSIFIED),
        "period_days": period_days,
    }


# ---------------------------------------------------------------------------
# 3. 阶段分布
# ---------------------------------------------------------------------------

def stage_distribution(rows: list) -> list:
    """六阶段占比（线索/意向/成交/流失/停业/无效），空集合占比为 0。"""
    total = len(rows)
    stages = _stage_counter(rows)
    out = []
    for stage in customer_rules.CUSTOMER_STAGES:
        count = stages.get(stage, 0)
        pct = round(count * 100.0 / total, 1) if total else 0.0
        out.append({"stage": stage, "count": count, "pct": pct})
    return out


# ---------------------------------------------------------------------------
# 4. 跟进频次（C4）
# ---------------------------------------------------------------------------

def _valid_followup_query(customer_ids: list):
    """有效进展记录的查询对象（C4：不计作废、更正按 1 条算）。

    ``status='active'`` 排除作废；一条被更正过的原记录（存在**仍然有效**的
    ``corrected_from`` 指向它的更正行）要被排除，只留最新版本算 1 条。
    更正行本身若被作废，则原记录重新成为有效版本（因此 superseded 子查询
    只认 ``status='active'`` 的更正行）。
    """
    superseded = db.session.query(CustomerFollowup.corrected_from).filter(
        CustomerFollowup.corrected_from.isnot(None),
        CustomerFollowup.status == customer_rules.FOLLOWUP_ACTIVE,
    )
    return CustomerFollowup.query.filter(
        CustomerFollowup.customer_id.in_(customer_ids),
        CustomerFollowup.status == customer_rules.FOLLOWUP_ACTIVE,
        ~CustomerFollowup.id.in_(superseded),
    )


def followup_frequency(rows: list, *, today: date, week_days: int = WEEK_DAYS) -> dict:
    """跟进频次：人均周进展条数 + 单客户平均跟进间隔。

    C4 口径：分子只算**有效**记录（不计作废、更正按最新版本算 1 条）；
    分母＝**当前有归属的客户**（``_scoped_customers`` 默认只返回私有客户，
    公共池不计入）。「有归属」同时用于人数分母：按客户的主负责人去重计数。
    """
    ids = [c.id for c in rows]
    # 分母：当前有归属的客户（不含公共池）
    owners = {getattr(c, "owner_id", None) for c in rows
              if getattr(c, "owner_id", None)}

    if not ids:
        return {
            "week_days": week_days,
            "customers": 0,
            "owners": 0,
            "valid_records": 0,
            "records_in_window": 0,
            "per_capita_weekly": 0.0,
            "avg_interval_days": None,
            "interval_customers": 0,
        }

    all_valid = _valid_followup_query(ids).all()
    window_start = _since_date(today, week_days)
    records_in_window = sum(
        1 for f in all_valid if (_as_date(f.follow_date) or date.min) >= window_start)

    # 单客户平均跟进间隔：把每个客户相邻两次有效进展的间隔（天）汇总求平均。
    gaps = []
    by_customer: dict = {}
    for f in all_valid:
        day = _as_date(f.follow_date)
        if day is None:
            continue
        by_customer.setdefault(f.customer_id, []).append(day)
    interval_customers = 0
    for days in by_customer.values():
        if len(days) < 2:
            continue
        days.sort()
        interval_customers += 1
        gaps.extend((b - a).days for a, b in zip(days, days[1:]))

    return {
        "week_days": week_days,
        "customers": len(rows),
        "owners": len(owners),
        "valid_records": len(all_valid),
        "records_in_window": records_in_window,
        # 人均周进展条数 = 近一周有效进展 / 有归属客户的主负责人数
        "per_capita_weekly": (round(records_in_window / len(owners), 1)
                              if owners else 0.0),
        "avg_interval_days": round(sum(gaps) / len(gaps), 1) if gaps else None,
        "interval_customers": interval_customers,
    }


# ---------------------------------------------------------------------------
# 5. 回收与释放（C5 / A5：从流水取原部门）
# ---------------------------------------------------------------------------

def _release_transfer_query(ctx: PermissionContext):
    """释放流水查询（**C5/A5 的唯一落点**）。

    释放会清空客户 ``dept_id``（A5），且客户可能已被别的部门接手，所以不能用
    「客户当前可见集合」回捞。这里按流水里的**释放时点原归属**过滤，是
    ``customer_query`` 归属维度的镜像：

    * 总经理 / 超管：全部释放流水；
    * 部门经理：``from_dept_id == 本部门``（释放那一刻原部门）；
    * 销售员工：``from_user_id == 本人``（释放那一刻原主负责人）；
    * 其他（anon / 未匹配）：fail-closed，返回空集。
    """
    query = CustomerTransfer.query.filter(CustomerTransfer.action == "release")
    if ctx.role in (SUPER, GM):
        return query
    if ctx.role == MANAGER:
        if ctx.dept_id is None:
            return query.filter(false())
        return query.filter(CustomerTransfer.from_dept_id == ctx.dept_id)
    if ctx.role == STAFF:
        return query.filter(CustomerTransfer.from_user_id == ctx.user_id)
    return query.filter(false())


def release_and_recycle(ctx: PermissionContext, rows: list, *, today: date,
                        period_days: Optional[int] = None) -> dict:
    """本期释放数量、原因分布、回收候选处置结果（表 8-2）。

    释放数量与原因分布一律来自流水（C5）：``action='release'``、``reason``
    分布按流水 ``reason`` 编码；``from_dept_id`` 用于按**原部门**聚合。

    回收候选处置结果按可见客户集合过滤：``review_result`` 四值分布。
    """
    period_days = (crm_stats_period_days() if period_days is None
                   else period_days)
    since_dt = _since_datetime(today, period_days)
    transfers = list(_release_transfer_query(ctx)
                     .filter(CustomerTransfer.created_at >= since_dt).all())

    dept_map = _dept_name_map()
    reason_counter: Counter = Counter()
    dept_counter: Counter = Counter()
    for row in transfers:
        code = pool_rules.normalize_release_reason_code(row.reason)
        label = pool_rules.release_reason_label(code) if code else ""
        reason_counter[label or REASON_FALLBACK_LABEL] += 1
        dept_counter[dept_map.get(row.from_dept_id) or DEPT_FALLBACK_LABEL] += 1

    # 回收候选处置（全部候选，不按时间窗；处置结果本身是历史累计）
    candidate_ids = [c.id for c in rows]
    candidates = (CustomerRecycleCandidate.query
                  .filter(CustomerRecycleCandidate.customer_id.in_(candidate_ids))
                  .all()) if candidate_ids else []
    recycle_counter = Counter(row.review_result for row in candidates)

    return {
        "period_days": period_days,
        "count": len(transfers),
        "by_reason": [
            {"code": _REASON_LABEL_TO_CODE.get(label, ""), "label": label,
             "count": count}
            for label, count in sorted(reason_counter.items(),
                                       key=lambda item: (-item[1], item[0]))
        ],
        "by_dept": [
            {"label": label, "count": count}
            for label, count in sorted(dept_counter.items(),
                                       key=lambda item: (-item[1], item[0]))
        ],
        "recycle": [
            {"result": result, "label": customer_rules.REVIEW_RESULT_LABELS[result],
             "count": recycle_counter.get(result, 0)}
            for result in customer_rules.REVIEW_RESULT_LABELS
        ],
        "recycle_total": len(candidates),
    }


# ---------------------------------------------------------------------------
# 6. 认领转化（C3）
# ---------------------------------------------------------------------------

def _claim_query(ctx: PermissionContext):
    """认领单查询（**认领转化的唯一落点**）。

    认领单的主体是认领人（``claimant_id``），客户范围函数表达不了「谁的认领单」，
    因此按角色维度过滤，与 ``customer_query`` 同构：

    * 总经理 / 超管：全部；
    * 部门经理：**本部门认领人**提交的认领单；
    * 员工：本人提交的认领单；
    * 其他：fail-closed，空集。
    """
    query = CustomerClaim.query
    if ctx.role in (SUPER, GM):
        return query
    if ctx.role == MANAGER:
        if ctx.dept_id is None:
            return query.filter(false())
        dept_users = db.session.query(User.id).filter(User.dept_id == ctx.dept_id)
        return query.filter(CustomerClaim.claimant_id.in_(dept_users))
    if ctx.role == STAFF:
        return query.filter(CustomerClaim.claimant_id == ctx.user_id)
    return query.filter(false())


def _claim_deal_after(customer, approved_at: Optional[datetime],
                      window_days: Optional[int] = None) -> bool:
    """认领后该客户阶段是否变为「成交」（C3）。

    以阶段流水为准：认领审批通过之后存在一条 ``to_stage='成交'`` 的流水。

    **时间窗（C3）**：默认「成交」不限时间窗 —— ``window_days=None``
    时认领后曾变为成交即计入（哪怕过了很久）；看板页选了「认领后 30/60/90/180 天」
    筛选时才收窄为「通过后 N 天内」。
    历史数据可能没有阶段流水（迁移前的存量行），此时退化为「当前阶段 == 成交」，
    避免把已成为成交的老客户一律算作未转化。

    ``approved_at`` 为空（老库认领行没记审批时间）时无法计算窗口上界，
    按 fail-open 处理：不施加时间窗，只看是否存在成交流水。
    """
    window_end = (approved_at + timedelta(days=window_days)
                  if (window_days and approved_at is not None) else None)
    history = CustomerStageHistory.query.filter(
        CustomerStageHistory.customer_id == customer.id,
        CustomerStageHistory.to_stage == customer_rules.STAGE_DEAL,
    )
    if approved_at is not None:
        history = history.filter(CustomerStageHistory.created_at >= approved_at)
    if window_end is not None:
        # 边界取「含第 N 天」：认领后第 N 天当天成交仍算窗口内。
        history = history.filter(CustomerStageHistory.created_at <= window_end)
    if history.first() is not None:
        return True
    # 无任何阶段流水的存量行：没有时间信息可判窗口，退化为「当前阶段 == 成交」
    # （即使配置了窗口也按 fail-open 计入，避免把老成交客户一律算作未转化）。
    has_any_history = CustomerStageHistory.query.filter(
        CustomerStageHistory.customer_id == customer.id).first() is not None
    return (not has_any_history
            and (getattr(customer, "stage", None) or "") == customer_rules.STAGE_DEAL)


def claim_conversion(ctx: PermissionContext, *, today: date,
                     period_days: Optional[int] = None,
                     deal_window_days: Optional[int] = None) -> dict:
    """公共池认领数、审批通过率、认领后成交率（C3）。

    * 认领数 / 通过率：本期（``submitted_at`` 落在窗口内）的认领单；
    * 审批通过率分母＝**已出结论的认领单**（approved + rejected，pending 不计入），
      分子＝approved；同时单列 pending，避免把「还没批」当成「没通过」；
    * 认领后成交率分母＝**审批通过的认领单数**（C3），分子＝其中认领后阶段变为
      成交的客户数；成交判定**默认不限时间窗**，``deal_window_days``
      由看板筛选显式传入（``None`` = 不限），本函数不再读系统设置。
    """
    period_days = (crm_stats_period_days() if period_days is None
                   else period_days)
    since_dt = _since_datetime(today, period_days)
    claims = list(_claim_query(ctx).all())
    # 兼容 submitted_at 为空的历史行：算入本期，不被窗口吞掉
    in_period = [row for row in claims
                 if row.submitted_at is None or row.submitted_at >= since_dt]
    approved = [row for row in in_period if row.status == "approved"]
    rejected = [row for row in in_period if row.status == "rejected"]
    pending = [row for row in in_period if row.status == "pending"]

    deals = 0
    for row in approved:
        customer = db.session.get(Customer, row.customer_id)
        if customer is not None and _claim_deal_after(
                customer, row.approved_at, deal_window_days):
            deals += 1

    decided = len(approved) + len(rejected)
    return {
        "period_days": period_days,
        "deal_window_days": deal_window_days,
        "count": len(in_period),
        "approved": len(approved),
        "rejected": len(rejected),
        "pending": len(pending),
        "approval_rate": round(len(approved) * 100.0 / decided, 1) if decided else None,
        "conversion_deals": deals,
        "conversion_rate": (round(deals * 100.0 / len(approved), 1)
                            if approved else None),
    }


# ---------------------------------------------------------------------------
# 7. 停滞客户（复用 customer_health_service 的停滞口径）
# ---------------------------------------------------------------------------

def stale_customers(rows: list, *, today: date) -> list:
    """超过停滞阈值的客户清单（R5-3）。

    与 ``customer_health_service.stale_board`` **同一口径**：阈值读
    ``config.crm_stale_days()``，天数用 ``health.days_since_followup``（无进展
    时回退建档日），只是把取数集合换成调用方已按统一范围取好的 ``rows``，
    避免同一份数据被两个入口各取一遍。
    """
    threshold = crm_stale_days()
    out = []
    for customer in rows:
        days = health.days_since_followup(customer, today)
        if days is None:
            base = _as_date(customer.created_at) or today
            days = (today - base).days
        if days <= threshold:
            continue
        last = health.last_followup_date(customer)
        latest = (CustomerFollowup.query
                  .filter_by(customer_id=customer.id,
                             status=customer_rules.FOLLOWUP_ACTIVE)
                  .order_by(CustomerFollowup.follow_date.desc()).first())
        out.append({
            "id": customer.id,
            "customer": customer,
            "name": customer.name,
            "days": days,
            "last_date": last,
            "note": latest.content if latest else "",
        })
    out.sort(key=lambda item: item["days"], reverse=True)
    return out


# ---------------------------------------------------------------------------
# 看板总入口
# ---------------------------------------------------------------------------

def board_stats(user=None, *, ctx: PermissionContext | None = None,
                today: Optional[date] = None,
                period_days: Optional[int] = None,
                deal_window_days: Optional[int] = None,
                week_days: int = WEEK_DAYS) -> dict:
    """客户看板全部指标（V1.3 表 8-2；D55）。

    一次取数（``_scoped_customers``）后在本集合上聚合；停滞集合算一次后同时供
    停滞清单与板块对比的「停滞」列复用。``today`` 可注入以便测试固定日期。

    「本期」窗口 ``period_days`` **默认读系统设置**（AGENTS §2.7）：
    ``crm_stats_period_days``（默认 30）；显式传参可覆盖（测试用）。
    「认领后成交窗口」``deal_window_days`` 由看板筛选显式传入，
    ``None`` = 不限（默认口径），本函数不再读系统设置。
    """
    context = resolve_context(user, ctx)
    today = today or date.today()
    period_days = (crm_stats_period_days() if period_days is None
                   else period_days)
    rows = _scoped_customers(context)

    stale = stale_customers(rows, today=today)
    stale_ids = {item["id"] for item in stale}
    totals = customer_totals(rows, today=today, period_days=period_days)

    return {
        # 既有看板卡片（向后兼容 blueprint/template 的旧键名）
        "role": context.role,
        "scope_label": SCOPE_LABELS.get(context.role, "无可见范围"),
        "total": totals["total"],
        "stale_count": len(stale),
        "healthy_count": totals["total"] - len(stale),
        "stale_days": crm_stale_days(),
        "stale": stale,
        # 7 类指标
        "overview": totals,
        "segments": segment_comparison(rows, today=today, stale_ids=stale_ids,
                                       period_days=period_days),
        "stages": stage_distribution(rows),
        "followups": followup_frequency(rows, today=today, week_days=week_days),
        "releases": release_and_recycle(context, rows, today=today,
                                        period_days=period_days),
        "claims": claim_conversion(context, today=today, period_days=period_days,
                                   deal_window_days=deal_window_days),
        # 看板筛选（C3）：当前窗口 + 可选值，页面不硬编码数字（AGENTS §2.7）
        "claim_window": deal_window_days,
        "claim_window_options": CLAIM_WINDOW_OPTIONS,
        # 分区扩展位：页面结构稳定，后续图表/部门视图按 id 挂载，不改统计口径。
        "board_sections": [dict(section) for section in BOARD_SECTIONS],
    }
