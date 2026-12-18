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
from domain.masterdata import name_key, tax_no_key
from extensions import db
from models import Customer, SampleCommunication, SampleMail
from utils.audit import write_log
from utils.customer_duplicate import normalize_region
from utils.customer_scope import can_edit_customer, customer_query

#: 台账默认每页条数
PER_PAGE = 20
#: 人工关联候选客户的扫描上限（先在 SQL 侧限量，再按可编辑范围收窄）
CANDIDATE_SCAN = 80

# 2026-12-16 需求批次 §三-2：手工补录（不审批）与后续跟踪状态
MANUAL_SOURCE = "手工添加"
MANUAL_APPROVAL_STATUS = "手工补录"
FOLLOWUP_TERMINAL = "测试终结"
REMIND_STATUSES = ("已收件", "检测中")   # 需提醒业务人员更新状态的中间状态
MANUAL_PREFIX = "MANUAL-"                # 手工记录实例号前缀（与钉钉实例 ID 区分）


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


# ------------------------------------------------------------------ 客户自动匹配（P2-02）
#
# 规则主体在 domain/sample.py（纯函数）；本段只做「归一 → 查库 → 落库 → 留痕」。
# 匹配优先级：税号精确 > 客户编号精确 > 标准化名称；唯一命中才挂接，
# 多候选 / 空字段 / 未命中一律「未关联」，绝不猜挂（P2-02 验收「不会把客户挂错」）。

#: 未关联原因标注前缀，写进 ``field_missing``，便于审计与去重。
_MATCH_NOTE_PREFIX = "客户匹配："


def _active_customers():
    return Customer.query.filter(Customer.is_deleted.is_(False))


def find_by_tax_no(tax_no):
    """按税号（归一口径）精确查有效客户；空税号返回空。"""
    key = tax_no_key(tax_no)
    if not key:
        return []
    return _active_customers().filter(Customer.tax_no == key).limit(CANDIDATE_SCAN).all()


def find_by_customer_no(customer_no):
    """按客户编号精确查有效客户；空编号返回空。"""
    text = (customer_no or "").strip()
    if not text:
        return []
    return _active_customers().filter(
        Customer.customer_no == text).limit(CANDIDATE_SCAN).all()


def find_by_name_std(name_std):
    """按标准名称精确查有效客户；空名称返回空。"""
    key = (name_std or "").strip()
    if not key:
        return []
    return _active_customers().filter(Customer.std_name == key).limit(CANDIDATE_SCAN).all()


def normalized_identifiers(identifiers):
    """把表单原始客户标识归一成决策函数入参（复用主数据唯一口径）。

    税号走 ``tax_no_key``、名称走 ``name_key``（即 ``customer_stdname_service``
    的重算口径），客户编号只去空白。空值统一成空串，不做任何模糊化。
    """
    ids = identifiers or {}
    raw_name = (ids.get("customer_name") or "").strip()
    return {
        "tax_no": tax_no_key(ids.get("customer_tax_no") or "") or "",
        "customer_no": (ids.get("customer_no") or "").strip(),
        "name_std": name_key(raw_name) if raw_name else "",
    }


def auto_match_customer(identifiers, *, tax_hits=None, customer_no_hits=None, name_hits=None):
    """按 P2-02 规则给一条样品的客户标识做匹配决策（查库在这里，规则在 domain）。

    ``identifiers`` 是 :func:`sample_rules.extract_customer_identifiers` 产出的
    原始标识字典。三组候选可由调用方注入（便于测试与复用），缺省时自行查库。

    返回 :func:`domain.sample.decide_customer_match` 的决策字典。
    """
    norm = normalized_identifiers(identifiers)
    if tax_hits is None:
        tax_hits = find_by_tax_no(norm["tax_no"])
    if customer_no_hits is None:
        customer_no_hits = find_by_customer_no(norm["customer_no"])
    if name_hits is None:
        name_hits = find_by_name_std(norm["name_std"])
    return sample_rules.decide_customer_match(
        norm,
        tax_hits=tax_hits,
        customer_no_hits=customer_no_hits,
        name_hits=name_hits,
    )


def _basis_text(decision):
    """审计用的依据文案：命中时「依据（命中值）」，未命中时原因。"""
    if decision.get("matched"):
        value = decision.get("value") or ""
        return f"{decision['basis']}（{value}）" if value else decision["basis"]
    return decision.get("reason") or "未关联"


def _strip_match_note(text):
    """清掉旧的匹配标注，避免人工关联/重匹配后残留「未关联原因」。"""
    kept = []
    for part in (text or "").split("；"):
        if part and not part.startswith(_MATCH_NOTE_PREFIX):
            kept.append(part)
    return "；".join(kept)


def _merge_match_note(text, note):
    """把未关联原因并入 ``field_missing``（去重，不覆盖其他缺失标注）。"""
    base = _strip_match_note(text)
    full = f"{_MATCH_NOTE_PREFIX}{note}"
    return f"{base}；{full}" if base else full


def apply_match_decision(mail, decision, *, operator=None, log=True):
    """把匹配决策落到样品对象上（不提交事务，由调用方掌握边界）。

    * 唯一命中：回写 ``customer_id`` + 冗余 ``customer_name`` + 「已关联」，
      写 ``op_logs``（动作「自动关联」，含依据/操作人，时间由 op_logs 自动记录）；
    * 未命中：置「未关联」，原因写入 ``field_missing``，可写一条审计。

    调用方负责「不覆盖人工关联结果」：历史重匹配只传未关联记录；同步链路里
    已人工关联（``customer_id`` 非空）的记录不会被本函数回写。
    """
    if decision.get("matched"):
        customer = decision["customer"]
        mail.customer_id = customer.id
        mail.customer_name = customer.name or mail.customer_name or ""
        mail.link_status = sample_rules.LINK_MATCHED
        mail.field_missing = _strip_match_note(mail.field_missing)
        if log:
            write_log(
                "自动关联", "样品快递", mail.process_instance_id,
                f"自动关联客户：{customer.name}(#{customer.id})；"
                f"依据：{_basis_text(decision)}",
                operator=operator or "系统",
            )
        return True

    mail.link_status = sample_rules.LINK_UNMATCHED
    mail.field_missing = _merge_match_note(
        mail.field_missing, decision.get("reason") or "未匹配到客户")
    if log:
        write_log(
            "客户匹配未关联", "样品快递", mail.process_instance_id,
            decision.get("reason") or "未匹配到客户",
            operator=operator or "系统",
        )
    return False


def retry_match_unlinked(limit=None, operator=None):
    """历史补关联：对未关联记录重跑 P2-02 自动匹配（唯一命中才挂接）。

    逐条读 ``raw_form``（历史行可能没有 ``customer_tax_no`` 列，用 getattr 兜底），
    提取客户标识后调用 :func:`auto_match_customer`；命中即回写并留痕，仍匹配不上
    的更新 ``field_missing`` 原因、留在未关联队列。单事务提交，失败整体回滚。

    返回 ``{"scanned", "linked", "still_unmatched"}`` 统计。
    """
    query = SampleMail.query.filter(
        or_(SampleMail.customer_id.is_(None),
            SampleMail.link_status == sample_rules.LINK_UNMATCHED))
    query = query.order_by(SampleMail.id)
    if limit:
        query = query.limit(limit)
    rows = query.all()

    linked = still = 0
    operator = operator or "系统补关联"
    for mail in rows:
        identifiers = sample_rules.extract_customer_identifiers(mail.raw_form or "")
        # 冗余名称兜底：老数据 raw_form 可能被截断，customer_name 列仍可读
        if not identifiers["customer_name"] and (mail.customer_name or "").strip():
            identifiers["customer_name"] = mail.customer_name
        # 税号兜底：底座代理新增的 customer_tax_no 列（字段缺失时用 getattr 兼容）
        if not identifiers["customer_tax_no"]:
            identifiers["customer_tax_no"] = getattr(mail, "customer_tax_no", "") or ""
        decision = auto_match_customer(identifiers)
        if apply_match_decision(mail, decision, operator=operator, log=True):
            linked += 1
        else:
            still += 1
    if rows:
        db.session.commit()
    return {"scanned": len(rows), "linked": linked, "still_unmatched": still}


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


def link_sample(sample, customer, operator=None, basis=None):
    """人工关联 / 纠正：回写客户 ID + 冗余名称 + 「已关联」，并写 ``op_logs``。

    ``operator`` / ``basis`` 由蓝图传入（关联人、依据），连同 ``op_logs`` 自动记录
    的时间构成 P2-02 要求的「关联人、时间、依据」审计三要素；不传时 ``write_log``
    在请求上下文中自动取当前登录人。

    允许重新关联（覆盖旧客户），日志保留前后值与依据以便追溯；清掉旧的未关联
    原因标注。「能否解除关联」属待确认项（审计 §三），本波只做关联 / 改关联。
    """
    before = sample.customer_name or (
        f"#{sample.customer_id}" if sample.customer_id else sample_rules.LINK_UNMATCHED)
    sample.customer_id = customer.id
    sample.customer_name = customer.name or ""
    sample.link_status = sample_rules.LINK_MATCHED
    sample.field_missing = _strip_match_note(sample.field_missing)
    detail = (
        f"关联客户：{before} → {customer.name}(#{customer.id})；"
        f"审批单号 {sample.process_instance_id}"
    )
    if basis:
        detail += f"；依据：{basis}"
    write_log("人工关联", "样品快递", sample.process_instance_id, detail,
              operator=operator)
    db.session.commit()
    return sample


# ------------------------------------------------------------------ 手工补录（2026-12-16）

def manual_instance_id():
    """生成手工补录的实例号（走审批的实例号由钉钉提供，此处加前缀區分）。"""
    import uuid
    from datetime import datetime
    return f"{MANUAL_PREFIX}{datetime.now():%Y%m%d}-{uuid.uuid4().hex[:10].upper()}"


def create_manual(data, actor, ctx=None):
    """不审批的手工补录记录并标注来源「手工添加」。

    客户答复 §三-2：特殊情况不方便走钉钉审批时，可新增一条不审批的简化记录，
    来源标注区分「钉钉同步 / 手工添加」。数据范围按申请人本人落库（可编辑
    sample 模块者），关联客户可选——传了就走与人工关联同口径的范围校验。
    """
    from datetime import datetime
    from models import Dept
    from domain import custom_field as cf_rules
    from services import custom_field_service

    sample_name = (data.get("sample_name") or "").strip()
    if not sample_name:
        raise ValueError("样品名称必填")
    # 样品快递自定义字段（2026-12-18）：随手工补录同一事务写入。
    # 图片/附件需要先有样品记录 ID，保存后到「扩展字段」页上传。
    cf_fields = [
        f for f in custom_field_service.form_fields(custom_field_service.BIZ_SAMPLE)
        if f.field_type not in cf_rules.FILE_TYPES
    ]
    try:
        cf_cleaned = custom_field_service.clean_values(cf_fields, data)
    except custom_field_service.FieldError as exc:
        raise ValueError(exc.message) from None
    customer = None
    customer_id = (data.get("customer_id") or "").strip()
    if customer_id.isdigit():
        customer = db.session.get(Customer, int(customer_id))
        if customer is None or customer.is_deleted:
            raise ValueError("所选客户不存在")
        if ctx is not None and not can_link_customer(customer, ctx):
            raise PermissionError("无权把样品记录关联到该客户")
    actor_id = getattr(actor, "id", None)
    dept_id = getattr(actor, "dept_id", None)
    dept = db.session.get(Dept, dept_id) if dept_id else None
    mail_date = None
    raw_date = (data.get("mail_date") or "").strip()
    if raw_date:
        try:
            mail_date = datetime.strptime(raw_date[:10], "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("寄样日期格式不正确") from None
    row = SampleMail(
        process_instance_id=manual_instance_id(),
        process_code="手工补录",
        employee_id=actor_id,
        dept_id=dept_id,
        customer_id=customer.id if customer else None,
        customer_name=customer.name if customer else (data.get("customer_name") or "").strip() or None,
        customer_tax_no=(data.get("customer_tax_no") or "").strip() or None,
        applicant_name=getattr(actor, "real_name", None) or getattr(actor, "username", None),
        applicant_dept=dept.name if dept is not None else None,
        sample_name=sample_name,
        receiver=(data.get("receiver") or "").strip() or None,
        receiver_phone=(data.get("receiver_phone") or "").strip() or None,
        address=(data.get("address") or "").strip() or None,
        carrier=(data.get("carrier") or "").strip() or None,
        tracking_no=(data.get("tracking_no") or "").strip() or None,
        mail_date=mail_date,
        status="待确认",
        approval_status=MANUAL_APPROVAL_STATUS,
        dingtalk_status=None,
        link_status=sample_rules.LINK_MATCHED if customer else sample_rules.LINK_UNMATCHED,
        source=MANUAL_SOURCE,
        followup_status=(data.get("followup_status") or "未处理").strip(),
        followup_note=(data.get("followup_note") or "").strip() or None,
        started_at=datetime.now(),
        submitted_at=datetime.now(),
        raw_form=None,
    )
    db.session.add(row)
    db.session.flush()
    if cf_fields:
        custom_field_service.save_values(
            custom_field_service.BIZ_SAMPLE, row.id,
            fields=cf_fields, cleaned=cf_cleaned)
    write_log(
        "手工补录样品", "样品快递", row.process_instance_id,
        f"来源：手工添加；样品：{sample_name}；客户：{row.customer_name or '未关联'}",
        operator=getattr(actor, "real_name", None) or getattr(actor, "username", None),
    )
    db.session.commit()
    return row


def add_communication(sample, content, actor):
    """增加沟通记录（2026-12-16 客户答复 §三-2），只增不改、留操作人/时间。"""
    text = (content or "").strip()
    if not text:
        raise ValueError("沟通内容必填")
    row = SampleCommunication(
        sample_id=sample.id, content=text,
        operator_id=getattr(actor, "id", None),
        operator_name=getattr(actor, "real_name", None) or getattr(actor, "username", None),
    )
    db.session.add(row)
    write_log(
        "登记样品沟通", "样品快递", sample.process_instance_id, text[:200],
        operator=row.operator_name,
    )
    db.session.commit()
    return row


def set_followup_terminal(sample, terminal, actor):
    """标记/取消样品测试终结（终结后停止状态提醒），留痕。"""
    sample.followup_terminal = bool(terminal)
    write_log(
        "标记样品测试终结" if terminal else "恢复样品状态提醒",
        "样品快递", sample.process_instance_id,
        f"followup_terminal={sample.followup_terminal}",
        operator=getattr(actor, "real_name", None) or getattr(actor, "username", None),
    )
    db.session.commit()
    return sample


def pending_reminders(actor, ctx=None, limit=200):
    """待提醒清单：处于需更新状态的未终结记录，按申请人/管辖范围收窄。

    业务口径（客户答复 §三-2）：状态更新为「已收件」后按规则提醒业务人员更新
    到「检测中 / 已处理 / 测试终结」等后续状态；样品测试终结后停止提醒。
    """
    query = SampleMail.query.filter(
        SampleMail.followup_status.in_(REMIND_STATUSES),
        SampleMail.followup_terminal.is_(False),
    )
    if ctx is not None:
        query = query.filter(applicant_condition(ctx))
    return query.order_by(SampleMail.updated_at.asc()).limit(limit).all()
