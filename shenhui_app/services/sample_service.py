"""样品快递台账服务（V1.3 第十一章）：客户自动匹配、数据范围、人工关联。

分层（AGENTS §2）：
* 本模块是**应用服务层**，编排「匹配客户 → 写关联 → 留痕」用例；
* 数据范围**不自己写过滤**，一律复用 ``utils.customer_scope.customer_query``
  （AGENTS §2.4 / 任务书「不要自己写过滤」）；
* 纯解析规则（审批状态映射、明细/时间/数量解析）在 ``domain/sample.py``；
* 表现层（``blueprints/samples.py``）只接参数、调本模块、渲染。

两个入口的范围口径（V1.3 L911-913：台账页 + 客户详情页）：

1. **已关联记录**：按 ``customer_query`` 的客户数据范围过滤（员工本人主负责/协办、
   部门经理本部门、总经理全部）。
2. **未关联记录**（``customer_id IS NULL``）：没有客户可依，按**申请人归属**收窄
   （员工本人发起、部门经理本部门发起、总经理全部）——否则「未关联队列」会对所有
   登录人可见，等于绕过客户数据范围。此口径是台账的落地补充，已登记为待确认项。
"""
from __future__ import annotations

import re

from sqlalchemy import and_, false, func, or_, true

from domain import sample as sample_rules
from domain.context import GM, MANAGER, PermissionCode, STAFF, SUPER
from domain.masterdata import name_key
from extensions import db
from models import Customer, SampleMail
from utils.audit import write_log
from utils.customer_duplicate import normalize_region
from utils.customer_scope import can_edit_customer, customer_query

#: 台账默认每页条数
PER_PAGE = 20
#: 人工关联候选客户的扫描上限（先在 SQL 侧限量，再按可编辑范围收窄）
CANDIDATE_SCAN = 80


# ------------------------------------------------------------------ 客户自动匹配

def _compact_region(value):
    """地区串压缩：NFKC + 去掉所有空白，便于和收件地址做包含判断。

    ``normalize_region`` 只处理尾部一个行政后缀，客户档案里的地区常写成
    「河北省 邯郸市」（带空格），而收件地址是「河北省邯郸市丛台区…」（无空格）；
    直接 ``in`` 会因空格全部失配。地区只用于多候选收窄，这里只做确定性命中，
    不做模糊打分。
    """
    return re.sub(r"[\s\u3000]+", "", normalize_region(value or ""))


def _region_hits(customer, hint):
    """客户地区与线索是否吻合（用于多候选收窄，不做模糊打分）。"""
    if not hint:
        return False
    hint_key = _compact_region(hint)
    region_key = _compact_region(customer.region or "")
    if region_key and (region_key in hint_key or hint_key in region_key):
        return True
    # 地址可能只写到城市/区县（如「邯郸市丛台区…」），退一步用省级前缀之后
    # 的地名再比对；只取最后一个省级后缀之后的部分，避免「河北」这种省名
    # 把同省不同城市误判为命中。
    for marker in ("特别行政区", "自治区", "省"):
        if marker in region_key:
            tail = region_key.rsplit(marker, 1)[-1]
            if len(tail) >= 2 and tail in hint_key:
                return True
            break
    code = (customer.region_code or "").strip()
    return bool(code) and code in hint_key


def _narrow(candidates, region_hint):
    """多候选时按地区收窄；仍无法唯一确定返回 None（→ 标「未关联」）。

    V1.3 L904-905：「按名称与地区做候选匹配，仍无结果时标记『未关联』，由业务在
    台账中手工关联」——多候选时的人工选择规则属客户待确认项（审计 §三），
    因此这里**不猜**，一律留给人工关联入口。
    """
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    hint = normalize_region(region_hint or "")
    if hint:
        matched = [c for c in candidates if _region_hits(c, hint)]
        if len(matched) == 1:
            return matched[0]
    return None


def match_customer(name, region_hint=""):
    """按客户名称（归一口径）与地区线索匹配客户档案；匹配不上返回 None。

    名称归一复用 ``domain.masterdata.name_key``（std_name 的唯一口径，AGENTS §5.1），
    先取 ``std_name`` 精确相等，再退化为名称模糊；地区线索取收件地址原文。
    """
    text = (name or "").strip()
    if not text:
        return None
    key = name_key(text)
    base = Customer.query.filter(Customer.is_deleted.is_(False))
    if key:
        picked = _narrow(
            base.filter(Customer.std_name == key).limit(CANDIDATE_SCAN).all(),
            region_hint)
        if picked is not None:
            return picked
    conditions = [Customer.name.ilike(f"%{text}%")]
    if key:
        conditions.append(Customer.std_name.ilike(f"%{key}%"))
    return _narrow(base.filter(or_(*conditions)).limit(CANDIDATE_SCAN).all(),
                   region_hint)


# ------------------------------------------------------------------ 数据范围

def applicant_condition(ctx):
    """未关联记录的归属条件（按申请人本人/本部门收窄）。"""
    if ctx.role in (SUPER, GM) or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_ALL):
        return true()
    if ctx.role == MANAGER or ctx.has_grant(PermissionCode.CUSTOMER_VIEW_DEPT):
        if ctx.dept_id is None:
            return false()
        return SampleMail.dept_id == ctx.dept_id
    if ctx.role == STAFF:
        return SampleMail.employee_id == ctx.user_id
    return false()


def scope_condition(ctx):
    """台账可见范围：已关联按客户数据范围 ∪ 未关联按申请人归属。"""
    linked = SampleMail.customer_id.in_(
        customer_query(ctx).with_entities(Customer.id))
    return or_(
        linked,
        and_(SampleMail.customer_id.is_(None), applicant_condition(ctx)),
    )


def _coalesced_time():
    """窗口/排序用的时间：起止时间缺失的历史行退化为写入时间。"""
    return func.coalesce(SampleMail.started_at, SampleMail.created_at)


def _window_condition(date_from=None, date_to=None):
    if date_from is not None and date_to is not None:
        return _coalesced_time().between(date_from, date_to)
    if date_from is not None:
        return _coalesced_time() >= date_from
    if date_to is not None:
        return _coalesced_time() <= date_to
    return None


def ledger_query(ctx, filters=None):
    """台账查询：数据范围 + 按客户/申请人/时间/状态/关联状态筛选。"""
    f = dict(filters or {})
    query = SampleMail.query.filter(scope_condition(ctx))
    text = (f.get("q") or "").strip()
    if text:
        like = f"%{text}%"
        query = query.filter(or_(
            SampleMail.customer_name.ilike(like),
            SampleMail.applicant_name.ilike(like),
            SampleMail.sample_name.ilike(like),
            SampleMail.tracking_no.ilike(like),
            SampleMail.receiver.ilike(like),
        ))
    customer_id = str(f.get("customer_id") or "").strip()
    if customer_id.isdigit():
        query = query.filter(SampleMail.customer_id == int(customer_id))
    applicant = (f.get("applicant") or "").strip()
    if applicant:
        query = query.filter(SampleMail.applicant_name.ilike(f"%{applicant}%"))
    status = (f.get("status") or "").strip()
    if status:
        query = query.filter(SampleMail.approval_status == status)
    link_status = (f.get("link_status") or "").strip()
    if link_status:
        query = query.filter(SampleMail.link_status == link_status)
    window = _window_condition(f.get("date_from"), f.get("date_to"))
    if window is not None:
        query = query.filter(window)
    return query.order_by(_coalesced_time().desc(), SampleMail.id.desc())


def ledger_counts(ctx):
    """台账页签计数（全部 / 未关联），与列表同口径。"""
    base = SampleMail.query.filter(scope_condition(ctx))
    return {
        "total": base.count(),
        "unmatched": base.filter(SampleMail.customer_id.is_(None)).count(),
    }


# ------------------------------------------------------------------ 人工关联

def can_link_customer(customer, ctx):
    """能否把样品记录关联到该客户：可编辑该客户才可关联。

    关联会让这条寄样记录出现在**对方客户详情页**（L911-913），因此按「编辑该客户」
    的口径收口（主负责 / 本部门经理 / 总经理 / 超管）；协办人不可（表 3-3 编辑仅本人主负责）。
    超管直通不再是「过渡直通语义(D42)」：2026-12-08 客户裁定「超管参与业务、拥有最高
    权限、不受部门限制」已正式收口，与 ``blueprints/customers.py::_scope_allowed`` 和
    ``utils.customer_scope.can_edit_customer`` 三处同口径。
    """
    if customer is None:
        return False
    if ctx.role == SUPER:
        return True
    return bool(can_edit_customer(customer, ctx))


def candidate_customers(ctx, q="", limit=PER_PAGE):
    """人工关联的可选客户：数据范围内 + 当前用户可编辑。"""
    query = customer_query(ctx)
    text = (q or "").strip()
    if text:
        like = f"%{text}%"
        query = query.filter(or_(
            Customer.name.ilike(like),
            Customer.std_name.ilike(like),
            Customer.tax_no.ilike(like),
        ))
    rows = query.order_by(Customer.name).limit(CANDIDATE_SCAN).all()
    return [row for row in rows if can_link_customer(row, ctx)][:limit]


def link_sample(sample, customer):
    """人工关联：回写 ``customer_id`` 与冗余名称、置「已关联」，并写 ``op_logs``。

    允许重新关联（覆盖旧客户），日志保留前后值以便追溯；「能否解除关联」属待确认项
    （审计 §三），本波只做关联/改关联，不做解除。
    """
    before = sample.customer_name or (
        f"#{sample.customer_id}" if sample.customer_id else sample_rules.LINK_UNMATCHED)
    sample.customer_id = customer.id
    sample.customer_name = customer.name or ""
    sample.link_status = sample_rules.LINK_MATCHED
    write_log(
        "人工关联", "样品快递", sample.process_instance_id,
        f"关联客户：{before} → {customer.name}(#{customer.id})；"
        f"审批单号 {sample.process_instance_id}",
    )
    db.session.commit()
    return sample
