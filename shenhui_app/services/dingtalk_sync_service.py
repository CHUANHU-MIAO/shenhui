"""钉钉数据同步：组织迁移 + 样品邮寄审批历史补数 + 增量。

设计要点（需求方案第十三章）：
- 幂等键：external_id_map(source, external_id, biz_type)，重复同步不产生脏数据；
- 历史补数按 120 天切片、断点存 sync_checkpoint，可续跑；
- 逐条 savepoint：单条失败不影响整批；
- 审批字段按 label 映射（配置化，不写死下标）；异常值进 sync_log，不直接入库；
- 不在 Flask 进程里起定时器：由 systemd timer / cron 调 `python app.py dingtalk-sync`。
"""
import hashlib
from datetime import date, datetime, timedelta

from config import DEPT_MANAGER
from domain import sample as sample_rules
from extensions import db
from models import (Dept, Employee, ExternalIdMap, HandoverBatch, Role,
                    SampleExpressItem, SampleMail, SampleReconcileLog,
                    SyncCheckpoint, SyncLog, User)
from services import dingtalk_client as client

SOURCE = "dingtalk"
WINDOW_DAYS = 120          # 钉钉单次查询窗口上限
HISTORY_DAYS = 365         # 普通版最多回溯 1 年


class SyncError(Exception):
    pass


def _setting(key, default=""):
    try:
        from models import get_setting
        return get_setting(key, default) or default
    except Exception:
        return default


def _log(job, result, summary=""):
    """同步日志：只记摘要，绝不记录密钥/原始报文。"""
    db.session.add(SyncLog(source=SOURCE, job=job, result=result,
                           summary=(summary or "")[:500]))
    db.session.commit()


def _map_id(external_id, biz_type):
    row = ExternalIdMap.query.filter_by(
        source=SOURCE, external_id=str(external_id), biz_type=biz_type).first()
    return row.biz_id if row else None


def _remember(external_id, biz_type, biz_id):
    if _map_id(external_id, biz_type):
        return
    db.session.add(ExternalIdMap(
        source=SOURCE, external_id=str(external_id),
        biz_type=biz_type, biz_id=biz_id))
    db.session.flush()


def _cursor(job):
    row = SyncCheckpoint.query.filter_by(source=SOURCE, job=job).first()
    return row.cursor_value if row else ""


def _save_cursor(job, value, process_code=None, success=True):
    row = SyncCheckpoint.query.filter_by(source=SOURCE, job=job).first()
    if not row:
        row = SyncCheckpoint(source=SOURCE, job=job)
        db.session.add(row)
    row.cursor_value = str(value)
    if process_code:
        row.process_code = process_code
    if success:
        row.last_success_at = datetime.now()
    row.updated_at = datetime.now()
    db.session.commit()
    if success:
        # 成功时间同时落日志：无人值守时看 /settings/logs 与 last_success() 一致
        _log(job, "成功", f"游标推进至 {value}")


# ------------------------------------------------------------------ 组织迁移

def _unique_dept_name(base, parent_name, ext, exclude_id=None):
    """本地 depts.name 唯一；钉钉允许不同分支同名，重名时追加父部门后缀。

    例如 第三事业部 下的 财务部 显示为 ``财务部（第三事业部）``；钉钉侧名称不改。
    """
    def taken(candidate):
        query = Dept.query.filter(Dept.name == candidate)
        if exclude_id is not None:
            query = query.filter(Dept.id != exclude_id)
        return query.first() is not None

    if not taken(base):
        return base
    suffix = (parent_name or "").strip() or str(ext)
    candidate = f"{base}（{suffix}）"
    n = 2
    while taken(candidate):
        candidate = f"{base}（{suffix} {n}）"
        n += 1
    return candidate


def sync_departments():
    """部门同步：按钉钉部门 ID 幂等写入，保留层级关系。

    三条硬规则（组织以钉钉为准，本地只做投影）：
    - 改名：钉钉改名 → 本地跟着改，历史单据挂的是 dept_id，不受影响；
    - 停用不删：钉钉删掉的部门，本地只置「停用」，绝不物理删除——合同/客户/时效
      都挂着 dept_id，删了会丢归属；层级也用 parent_id 保留下来；
    - 复活：钉钉里重新出现的部门，状态恢复「启用」。
    """
    rows = client.fetch_departments()
    created = updated = renamed = 0
    seen = set()
    pending_parents = []
    names_by_ext = {}
    for raw in rows:
        ext = raw.get("deptId") or raw.get("id")
        if ext:
            names_by_ext[str(ext)] = (raw.get("name") or "").strip()
    for raw in rows:
        ext = raw.get("deptId") or raw.get("id")
        name = raw.get("name")
        if not ext or not name:
            continue
        ext = str(ext)
        seen.add(ext)
        parent_ext = raw.get("parentId") or raw.get("parent_id")
        parent_name = names_by_ext.get(str(parent_ext), "") if parent_ext else ""
        dept = Dept.query.filter_by(dingtalk_dept_id=ext).first()
        if dept is None:
            from domain import dept_perms
            from cli.db_init import seed_department_permissions
            dept = Dept(name=_unique_dept_name(name, parent_name, ext),
                        sort=int(raw.get("order") or 99),
                        dingtalk_dept_id=ext,
                        dept_type=dept_perms.infer_type(name))
            db.session.add(dept)
            db.session.flush()
            seed_department_permissions(
                dept.id, defaults=dept_perms.seed_defaults(dept.dept_type))
            created += 1
        else:
            if dept.name != name:
                target = _unique_dept_name(name, parent_name, ext,
                                           exclude_id=dept.id)
                if dept.name != target:
                    dept.name = target
                    renamed += 1
            dept.status = "启用"
            dept.sort = int(raw.get("order") or dept.sort or 99)
            updated += 1
        if parent_ext:
            pending_parents.append((dept, str(parent_ext)))
        _remember(ext, "dept", dept.id)

    # 第二遍补层级：父部门可能比子部门晚出现
    for dept, parent_ext in pending_parents:
        parent_id = _map_id(parent_ext, "dept")
        if parent_id and parent_id != dept.id:
            dept.parent_id = parent_id

    deactivated = _deactivate_missing_departments(seen)
    db.session.commit()
    _log("组织-部门", "成功",
         f"新增 {created}，更新 {updated}（改名 {renamed}），"
         f"钉钉已删除置停用 {deactivated}")
    return created, updated


def _deactivate_missing_departments(seen_ext):
    """钉钉侧已不存在的部门 → 本地置停用（不删）。拉空时不动，避免误停用。"""
    if not seen_ext:
        return 0
    rows = Dept.query.filter(
        Dept.dingtalk_dept_id.isnot(None), Dept.dingtalk_dept_id != ""
    ).all()
    n = 0
    for dept in rows:
        if dept.dingtalk_dept_id in seen_ext:
            continue
        if dept.status == "启用":
            dept.status = "停用"
            n += 1
    return n


def sync_members(dept_id=None):
    """成员同步：按 unionid 幂等建档，只取姓名/工号/部门/手机号（不取身份证）。

    只建档不发账号：发放账号仍走既有 /employees/<id>/issue-account 流程，
    避免钉钉同步绕过「缺部门/离职/重名一律拒绝」的规则。
    全量同步时，钉钉通讯录里已经没有的同步账号会被置「停用」（不删账号、不删数据），
    由人工确认后再走「人员交接」把客户/合同转出去。
    """
    root = str(dept_id or _setting("dingtalk_root_dept", "1") or "1")
    if dept_id is not None:
        dept_exts = [root]
    else:
        # 官方 topapi/v2/user/list 只返回本部门直属成员、不含子部门；
        # 全量同步需遍历根部门与已同步的所有启用部门，再按 unionid 去重。
        dept_exts = [root]
        for row in Dept.query.filter(
                Dept.dingtalk_dept_id.isnot(None),
                Dept.dingtalk_dept_id != "",
                Dept.status == "启用").order_by(Dept.id).all():
            ext = str(row.dingtalk_dept_id)
            if ext not in dept_exts:
                dept_exts.append(ext)
    created = updated = 0
    seen = set()
    for dept_ext in dept_exts:
        cursor = 0
        while True:
            users, next_cursor = client.fetch_dept_members(dept_ext, cursor=cursor)
            for raw in users:
                unionid = raw.get("unionid")
                if not unionid or str(unionid) in seen:
                    continue
                seen.add(str(unionid))
                detail = client.fetch_user_detail(unionid)
                name = detail.get("name") or raw.get("name") or ""
                if not name:
                    continue
                local_dept = None
                ext_dept = (detail.get("deptIdList") or [None])[0]
                if ext_dept:
                    local_dept = _map_id(ext_dept, "dept")
                emp = None
                existing_id = _map_id(unionid, "employee")
                if existing_id:
                    emp = db.session.get(User, existing_id)
                    if emp:
                        emp.real_name = name
                        if local_dept:
                            emp.dept_id = local_dept
                        updated += 1
                else:
                    # username 只作本地登录名：unionid 末 12 位会重复（现场 57 人只有
                    # 31 个不同后缀），改用 unionid 的 SHA-256 前 16 位，撞名再向后加序号
                    digest = hashlib.sha256(str(unionid).encode("utf-8")).hexdigest()
                    username = f"dt_{digest[:16]}"
                    n = 2
                    while User.query.filter_by(username=username).first() is not None:
                        username = f"dt_{digest[:16]}_{n}"
                        n += 1
                    emp = User(username=username, real_name=name,
                               password_hash="!", status="停用", must_change_password=True,
                               dept_id=local_dept, role_id=None)
                    db.session.add(emp)
                    db.session.flush()
                    _remember(unionid, "employee", emp.id)
                    created += 1
                if emp is not None:
                    # 账号 → 员工档案联动：同步账号也要在“员工管理”页可见
                    from services import people_ops_service
                    people_ops_service.ensure_employee_for_user(emp)
                    archive = Employee.query.filter_by(
                        employee_no=emp.employee_no or emp.username).first()
                    if archive is not None:
                        title = (raw.get("title") or detail.get("title") or "").strip()
                        if title:
                            archive.position = title
                        mobile = (raw.get("mobile") or detail.get("mobile") or "").strip()
                        if mobile:
                            archive.phone = mobile
                        archive.status = "在职"
                    # 审批实例详情里的 originatorUserId 是 userId（不是 unionid）；
                    # 额外记一份 userid→本地员工 的别名，供审批同步解析申请人。
                    if raw.get("userid"):
                        _remember(str(raw.get("userid")), "employee_userid", emp.id)
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
    deactivated = 0
    if dept_id is None:
        # 只有全量同步才敢判「离职」；按单个部门拉时看不到其他部门的人
        deactivated = _deactivate_missing_members(seen)
    db.session.commit()
    _log("组织-成员", "成功",
         f"新增 {created}，更新 {updated}，离职/移除置停用 {deactivated}")
    return created, updated


def _deactivate_missing_members(seen_unionids):
    """钉钉通讯录里已不存在的同步账号 → 停用登录，并生成离职交接待办。

    只为名下仍有私有客户且没有 draft/pending 批次的员工创建快照；
    不自动移交、不释放客户、不改客户归属。
    """
    if not seen_unionids:
        return 0
    rows = ExternalIdMap.query.filter_by(source=SOURCE, biz_type="employee").all()
    n = 0
    for link in rows:
        if link.external_id in seen_unionids:
            continue
        user = db.session.get(User, link.biz_id)
        if user and user.status == "启用":
            user.status = "停用"
            n += 1
        if user:
            archive = Employee.query.filter_by(
                employee_no=user.employee_no or user.username).first()
            if archive and archive.status != "离职":
                archive.status = "离职"
            _ensure_leaver_handover(user)
    return n


def _ensure_leaver_handover(user):
    """为缺失的同步员工补建唯一未完成交接批次，并通知部门经理。"""
    from services import handover_service, notification_service

    customer_count = handover_service.pending_customer_count(user)
    if customer_count <= 0:
        return

    batch = HandoverBatch.query.filter(
        HandoverBatch.owner_id == user.id,
        HandoverBatch.status.in_(("draft", "pending")),
    ).first()
    if batch is None:
        handover_service.create_batch(
            user,
            None,
            reason="离职自动进待交接",
            customer_count=customer_count,
        )

    manager = _handover_manager(user)
    if manager is None:
        return
    notification_service.emit(
        "handover.pending",
        "user",
        user.username,
        manager,
        "离职员工有待交接客户",
        "离职员工名下存在私有客户，请进入离职交接处理。",
        f"/admin/offboard?uid={user.id}",
        channels=("inapp",),
    )


def _handover_manager(user):
    """按部门负责人优先、部门经理角色兜底查找离职员工的经理。"""
    if not user.dept_id:
        return None
    dept = db.session.get(Dept, user.dept_id)
    if dept is None:
        return None
    if dept.leader_id and dept.leader_id != user.id:
        leader = db.session.get(User, dept.leader_id)
        if leader is not None:
            return leader
    role = Role.query.filter_by(name=DEPT_MANAGER).first()
    if role is None:
        return None
    return User.query.filter(
        User.dept_id == dept.id,
        User.role_id == role.id,
        User.id != user.id,
    ).order_by(User.id).first()



# ------------------------------------------------------------------ 审批历史补数
#
# W6-B（V1.3 第十一章）要点，逐条对应本段实现：
# * L868-872 字段映射**可配置**：``_field_map`` / ``_item_field_map`` 从系统设置
#   读 JSON，缺省用 domain.sample 的默认映射；「改配置不改代码」。
# * L885-899 表 11-2：客户名称、申请人/部门、样品名称与数量（多行明细）、收件人/
#   电话/地址、快递单号与承运商、审批状态、发起与完成时间。
# * L903 字段缺失留空并标注（``field_missing``），**不阻断落库**。
# * L904-905 客户未匹配按名称与地区做候选匹配，仍无结果标「未关联」，人工在台账关联。
# * L909 重复事件以实例 ID 与更新时间幂等，**只更新不新增**（``_save_sample_mail`` 是 upsert）。
# * L877-882 历史回溯只纳入「已完整走通审批全流程」的实例；未走通/已撤销/已终止不纳入
#   （改由增量按事件落库）。
# * L873-876 每日对比最近 7 天完整性、缺失自动补拉、差异写补数日志并可人工重试
#   （``reconcile_recent`` / ``retry_reconcile``）。
# * 单条失败**不推进游标**（``_sync_batch`` 汇总 failures，调用方据此停在本片）。

#: 历史回溯任务名（sync_checkpoint.job / sync_log.job）
HISTORY_JOB = "approval_history"
INCREMENTAL_JOB = "approval_incremental"
RECONCILE_JOB = "审批-对账"
RECONCILE_DAYS = 7          # L874「每日对比最近 7 天数据完整性」


def _form_field(raw, label):
    """按 label 从 form_component_values 取值，不写死下标。"""
    components = (raw.get("form_component_values")
                  or raw.get("formComponentValues") or [])
    for comp in components:
        if comp.get("name") == label or comp.get("label") == label:
            value = comp.get("value")
            # DDMultiSelectField 的值是 JSON 数组字符串（如 ["A","B"]）：
            # 转成可读文本入库，避免样品名称显示成带引号的 JSON。
            if (isinstance(value, str)
                    and comp.get("componentType") == "DDMultiSelectField"):
                import json
                try:
                    parsed = json.loads(value)
                except (ValueError, TypeError):
                    parsed = None
                if isinstance(parsed, list):
                    return "、".join(str(x) for x in parsed)
            return value
    return ""


def _field_map():
    """字段映射表（钉钉 label → 本系统字段），来自系统设置 JSON，可配置。

    label 以客户提供的审批模板为准（审计 §三把「真实 label 与组件 ID」列为待确认项），
    所以这里给的是**默认映射**：命中哪个算哪个，未命中的键留空并进 ``field_missing``
    标注（L903），不阻断落库。多个 label 指向同一字段时**先取到非空值优先**，
    后面的别名不会把先前的值覆盖成空。
    """
    import json
    raw = _setting("dingtalk_form_field_map", "")
    default = {
        # 表 11-2 客户名称行 + P2-02 客户标识（税号 / 客户编号）
        "客户名称": "customer_name", "客户": "customer_name",
        "统一社会信用代码": "customer_tax_no", "税号": "customer_tax_no",
        "纳税人识别号": "customer_tax_no", "客户税号": "customer_tax_no",
        "客户编号": "customer_no", "客户编码": "customer_no", "客户代码": "customer_no",
        # 申请人 / 部门（与员工表关联，用于按人统计）
        "申请人": "applicant_name", "申请部门": "applicant_dept",
        # 样品名称与数量（多行明细见 _item_field_map）
        "样品名称": "sample_name", "样品数量": "sample_qty",
        "样品单位": "sample_unit", "寄样明细": "items", "明细": "items",
        # 收件人 / 电话 / 地址
        "收件人": "receiver", "收件地址": "address",
        "联系电话": "receiver_phone", "收件人电话": "receiver_phone",
        # 快递单号与承运商（无则留空）
        "快递单号": "tracking_no", "承运商": "carrier", "快递公司": "carrier",
        "邮寄日期": "mail_date",
    }
    if not raw:
        return default
    try:
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else default
    except (ValueError, TypeError):
        return default


def _item_field_map():
    """明细行内层字段映射（设置键 ``dingtalk_sample_item_field_map``）。"""
    import json

    raw = _setting("dingtalk_sample_item_field_map", "")
    default = dict(sample_rules.DEFAULT_ITEM_FIELD_MAP)
    if not raw:
        return default
    try:
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else default
    except (ValueError, TypeError):
        return default


def _status_map():
    """钉钉实例状态 → 中文审批状态（设置键 ``dingtalk_approval_status_map``）。"""
    import json

    raw = _setting("dingtalk_approval_status_map", "")
    if not raw:
        return dict(sample_rules.DEFAULT_SOURCE_STATUS_MAP)
    try:
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else dict(sample_rules.DEFAULT_SOURCE_STATUS_MAP)
    except (ValueError, TypeError):
        return dict(sample_rules.DEFAULT_SOURCE_STATUS_MAP)


def _history_eligible_sources():
    """历史回溯合格的来源状态集合（设置键 ``dingtalk_sample_history_statuses``）。

    默认只有 ``COMPLETED``（L877-882「已完整走通审批全流程」）；改配置即可调整，
    不把口径写死在代码里（审计 §三把状态映射列为客户待确认项）。
    """
    raw = _setting("dingtalk_sample_history_statuses", "")
    items = [token.strip().upper() for token in str(raw).replace(";", ",").split(",")
             if token.strip()]
    return tuple(items) or sample_rules.DEFAULT_HISTORY_ELIGIBLE_SOURCES


def _items_raw(detail, mapping):
    """取明细组件的原始值（映射里指向 ``items`` 的 label）。"""
    for label, field in (mapping or {}).items():
        if field == "items":
            value = _form_field(detail, label)
            if value not in (None, ""):
                return value
    return ""


def _collect_values(detail, mapping):
    """按映射把表单值收集成字典；同字段多 label 时保留第一个非空值。

    多行明细组件（映射到 ``items`` 的「寄样明细」等）的值是 list/dict，不能按
    标量 ``.strip()``：明细由 :func:`_items_raw` 单独解析，这里跳过非字符串值，
    否则一张带明细组件的审批单会在收集阶段整条失败（明细组件本身也会被当成
    标量误判成 ``str(list)``）。
    """
    values = {}
    for label, field in mapping.items():
        if field == "items":
            continue
        value = _form_field(detail, label)
        if isinstance(value, (list, dict)):
            # 明细 / 附件 / 图片等组件回传复合值，标量字段直接跳过
            continue
        if value is None:
            continue
        value = str(value).strip()
        if value and not values.get(field):
            values[field] = value
    return values


def _save_sample_mail(instance_id, detail, process_code=""):
    """把审批详情 **upsert** 进 ``sample_mails``（L909：实例 ID + 更新时间幂等）。

    返回 ``"inserted"`` / ``"updated"`` / ``"skipped"``：

    * 同实例不存在 → 新增（并在 ``external_id_map`` 登记幂等键）；
    * 已存在且来源更新时间**不晚于**已存的 → ``skipped``（真正的重复事件）；
    * 已存在且更新 → 覆盖字段并**重建明细行**（一单多样品，旧明细随之删除）。

    只 flush 不 commit：事务边界由调用方（逐条 savepoint + 批末 commit）掌握，
    这样单条失败回滚到 savepoint 不会带走同批已成功的记录。
    """
    import json

    from services import sample_service

    mapping = _field_map()
    values = _collect_values(detail, mapping)

    items = sample_rules.parse_items(_items_raw(detail, mapping), _item_field_map())
    if not items and (values.get("sample_name") or values.get("sample_qty")):
        # 明细组件未映射/未识别时降级为单行明细（不臆造，只搬运已有值）
        items = [{
            "product_name": values.get("sample_name") or "",
            "qty": sample_rules.parse_qty(values.get("sample_qty")),
            "unit": values.get("sample_unit") or "",
        }]

    source_status = (detail.get("status") or "").strip().upper()
    approval_status = sample_rules.approval_status_of(source_status, _status_map())
    started_at = sample_rules.parse_datetime(detail.get("createTime"))
    finished_at = sample_rules.parse_datetime(detail.get("finishTime"))
    source_updated = (
        sample_rules.parse_datetime(detail.get("updateTime"))
        or finished_at or started_at
    )

    submitter_ext = detail.get("originatorUserId") or detail.get("originator")
    submitter_id = None
    if submitter_ext:
        submitter_id = (_map_id(submitter_ext, "employee_userid")
                        or _map_id(submitter_ext, "employee"))
    submitter = db.session.get(User, submitter_id) if submitter_id else None

    # 客户自动匹配（P2-02）：优先读表单里的客户名称 / 统一社会信用代码（税号）/
    # 客户编号——_field_map 已把它们的 label 收进 values；再从原始 detail 兜底提取
    # （兼容不同模板的 label / key 写法）。规则（税号 > 编号 > 名称，唯一命中）在
    # domain/sample.py，查库与落库在 sample_service；匹配不上标「未关联」并记原因。
    identifiers = sample_rules.extract_customer_identifiers(detail)
    for key in ("customer_name", "customer_tax_no", "customer_no"):
        if values.get(key):
            identifiers[key] = values[key]
    decision = sample_service.auto_match_customer(identifiers)
    raw_tax_no = identifiers.get("customer_tax_no") or ""
    values["applicant"] = values.get("applicant_name") or (submitter.real_name if submitter else "")
    values["items"] = items
    values["approval_status"] = approval_status
    values["source_updated_at"] = source_updated
    field_missing = sample_rules.missing_labels(values)

    existing = SampleMail.query.filter_by(
        process_instance_id=str(instance_id)).first()
    from services import custom_field_service
    if existing is not None:
        if (source_updated is not None and existing.source_updated_at is not None
                and source_updated <= existing.source_updated_at):
            return "skipped"       # 重复事件：实例 ID + 更新时间都没前进
        _apply_sample_mail(
            existing, values, items, decision, raw_tax_no, submitter, process_code,
            source_status, started_at, finished_at, source_updated, field_missing,
            detail, json)
        # 样品快递自定义字段（2026-12-18）：只同步与钉钉组件同名的基础类型字段；
        # 不回写钉钉，也不覆盖没有同名组件的手工维护字段。
        custom_field_service.sync_from_dingtalk(existing.id, detail)
        return "updated"

    mail = SampleMail(process_instance_id=str(instance_id), status="待确认")
    _apply_sample_mail(
        mail, values, items, decision, raw_tax_no, submitter, process_code,
        source_status, started_at, finished_at, source_updated, field_missing,
        detail, json, is_new=True)
    db.session.add(mail)
    db.session.flush()
    custom_field_service.sync_from_dingtalk(mail.id, detail)
    _remember(instance_id, "sample_mail", mail.id)
    return "inserted"


def _apply_sample_mail(mail, values, items, decision, raw_tax_no, submitter, process_code,
                       source_status, started_at, finished_at, source_updated,
                       field_missing, detail, json, is_new=False):
    """把翻译结果写进 ORM 对象（新增与更新共用，避免两套字段漂移）。"""
    from services import sample_service

    mail.process_code = process_code or mail.process_code
    mail.applicant_unionid = (
        detail.get("originatorUserId") or detail.get("originator")
        or mail.applicant_unionid)
    mail.employee_id = submitter.id if submitter else mail.employee_id
    mail.dept_id = (submitter.dept_id if submitter else mail.dept_id)
    mail.applicant_name = values.get("applicant_name") or values.get("applicant") or ""
    mail.applicant_dept = values.get("applicant_dept") or (
        submitter.dept.name if (submitter and submitter.dept) else "")
    mail.sample_name = values.get("sample_name") or ""
    mail.receiver = values.get("receiver") or ""
    mail.receiver_phone = values.get("receiver_phone") or ""
    mail.address = values.get("address") or ""
    mail.carrier = values.get("carrier") or ""
    mail.tracking_no = values.get("tracking_no") or ""
    mail.mail_date = None
    if values.get("mail_date"):
        try:
            mail.mail_date = date.fromisoformat(str(values["mail_date"])[:10])
        except (ValueError, TypeError):
            mail.mail_date = None
    mail.approval_status = values.get("approval_status") or ""
    mail.dingtalk_status = source_status
    mail.started_at = started_at
    mail.finished_at = finished_at
    mail.source_updated_at = source_updated
    mail.submitted_at = started_at
    mail.approved_at = finished_at
    mail.field_missing = field_missing
    mail.raw_form = json.dumps(detail, ensure_ascii=False)[:4000]
    # 客户关联（P2-02）：保留表单原始税号便于追溯（底座代理新增字段，用
    # hasattr/getattr 兼容字段尚未合并的场景）。**已有人为关联（customer_id 非空）
    # 的记录不被自动匹配回退**——人工关联是业务决定，重同步不覆盖（L904-905）。
    if hasattr(mail, "customer_tax_no"):
        mail.customer_tax_no = (raw_tax_no or "")[:64]
    if not mail.customer_id:
        if not decision.get("matched"):
            # 未关联仍保留表单里的客户名，便于台账检索（L911-912）
            mail.customer_name = values.get("customer_name") or mail.customer_name or ""
        sample_service.apply_match_decision(
            mail, decision, operator="系统", log=(is_new or bool(decision.get("matched"))))
    if mail.items:
        mail.items.clear()
    for item in items:
        mail.items.append(SampleExpressItem(
            product_name=item.get("product_name") or "",
            qty=item.get("qty"),
            unit=item.get("unit") or "",
        ))


def _ingest_one(instance_id, process_code, *, history=False):
    """拉取单个实例详情并按规则入库；返回 ``(outcome, source_status)``。"""
    detail = client.fetch_instance_detail(instance_id)
    source_status = (detail.get("status") or "").strip().upper()
    if history and not sample_rules.is_history_eligible(
            source_status, _history_eligible_sources()):
        # L877-882：未走通 / 已撤销 / 已终止不纳入历史回溯（增量通道负责落库）
        return "ineligible", source_status
    return _save_sample_mail(instance_id, detail, process_code), source_status


def _sync_batch(instance_ids, process_code, job, *, history=False):
    """逐条 savepoint 入库；返回计数与被判不合格 / 失败的实例 ID。

    单条失败只回滚到该条的 savepoint 并记 ``sync_log``，**不吞异常也不丢弃**：
    成功的条目照常提交，失败的实例 ID 交给调用方决定是否推进游标。
    """
    outcomes, failures = {}, []
    for instance_id in instance_ids:
        key = str(instance_id)
        try:
            db.session.begin_nested()
            outcome, _source_status = _ingest_one(
                instance_id, process_code, history=history)
            db.session.commit()
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            failures.append(key)
            _log(job, "失败", f"instance={instance_id} {type(exc).__name__}")
            continue
        outcomes[key] = outcome
    counts = {
        "inserted": sum(1 for v in outcomes.values() if v == "inserted"),
        "updated": sum(1 for v in outcomes.values() if v == "updated"),
        "skipped": sum(1 for v in outcomes.values() if v == "skipped"),
        "ineligible": sum(1 for v in outcomes.values() if v == "ineligible"),
    }
    return {"outcomes": outcomes, "failures": failures, **counts}


def _fetch_window_ids(process_code, start, end):
    """取一个时间窗内的全部实例 ID（分页拉完）。"""
    cursor = 0
    ids = []
    while True:
        batch, next_cursor = client.fetch_instance_ids(
            process_code, client.ms(start), client.ms(end), cursor=cursor)
        ids.extend(str(item) for item in batch)
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return ids


def sync_approval_history(process_code=None, days=HISTORY_DAYS):
    """历史分段补数：按 120 天切片，从一年前到现在；断点续跑。

    两处 W6-B 收口：
    * **L877-882**：只落「已完整走通审批全流程」的实例（``_sync_batch(history=True)``），
      未走通 / 已撤销 / 已终止交增量通道；
    * **单条失败不推进游标**：某片有失败就停在该片起点（游标保持上一片成功的
      ``window_end``），下次重跑同一片；失败实例没有映射行，会被重新拉取。
    """
    process_code = process_code or _setting("dingtalk_sample_process_code").strip()
    if not process_code:
        raise SyncError("未配置样品邮寄审批模板 processCode，请在系统设置填写。")
    end = datetime.now()
    start = end - timedelta(days=days)
    cp = _cursor(HISTORY_JOB)
    if cp and cp.isdigit():
        start = max(start, datetime.fromtimestamp(int(cp) / 1000))
    total = 0
    failed_total = 0
    cursor_start = start
    while cursor_start < end:
        window_end = min(cursor_start + timedelta(days=WINDOW_DAYS), end)
        instance_ids = _fetch_window_ids(process_code, cursor_start, window_end)
        result = _sync_batch(instance_ids, process_code, HISTORY_JOB, history=True)
        total += result["inserted"] + result["updated"]
        if result["failures"]:
            failed_total += len(result["failures"])
            _log(HISTORY_JOB, "部分成功",
                 f"窗口 {cursor_start.date()}~{window_end.date()} 失败 "
                 f"{len(result['failures'])} 条，游标不推进（下次重拉本片）")
            break
        _save_cursor(HISTORY_JOB, client.ms(window_end), process_code)
        cursor_start = window_end
    if failed_total:
        _log("审批-历史补数", "部分成功",
             f"回溯 {days} 天，落库 {total} 条，失败 {failed_total} 条，游标停在上一片")
    else:
        _log("审批-历史补数", "成功",
             f"回溯 {days} 天，落库 {total} 条"
             f"（已跑通实例；未走通/撤销/终止不纳入历史回溯）")
    return total


def sync_approval_incremental():
    """增量拉取：上次成功后到现在，兜底 Stream 漏单。

    增量**不做**历史回溯的状态过滤：L880-881 明确「流程未走通、已撤销或已终止的
    实例 … 改由增量通道按事件落库」。同样遵循「单条失败不推进游标」。
    """
    cp = _cursor(INCREMENTAL_JOB)
    end = datetime.now()
    start = datetime.fromtimestamp(int(cp) / 1000) if cp and cp.isdigit() else end - timedelta(days=1)
    process_code = _setting("dingtalk_sample_process_code").strip()
    if not process_code:
        raise SyncError("未配置样品邮寄审批模板 processCode。")
    instance_ids = _fetch_window_ids(process_code, start, end)
    result = _sync_batch(instance_ids, process_code, "审批-增量", history=False)
    synced = result["inserted"] + result["updated"]
    if result["failures"]:
        _log("审批-增量", "部分成功",
             f"落库 {synced} 条，失败 {len(result['failures'])} 条，游标不推进（下次重拉）")
        return synced
    _save_cursor(INCREMENTAL_JOB, client.ms(end), process_code)
    _log("审批-增量", "成功",
         f"新增 {result['inserted']} 条，更新 {result['updated']} 条，"
         f"跳过重复 {result['skipped']} 条")
    return synced


# ------------------------------------------------------------------ 7 天完整性对账

def _local_window_keys(start, end):
    """窗口内本地已有实例 ID 集合（起止时间缺失的退化用 created_at 判窗）。"""
    from sqlalchemy import and_, or_

    rows = SampleMail.query.filter(
        or_(
            SampleMail.started_at.between(start, end),
            and_(SampleMail.started_at.is_(None),
                 SampleMail.created_at.between(start, end)),
        )
    ).with_entities(SampleMail.process_instance_id).all()
    return {row[0] for row in rows}


def _window_stats(start, end):
    """窗口内的未关联数与字段缺失数（对账清单口径，L881-882）。"""
    from sqlalchemy import and_, or_

    window = or_(
        SampleMail.started_at.between(start, end),
        and_(SampleMail.started_at.is_(None),
             SampleMail.created_at.between(start, end)),
    )
    total = SampleMail.query.filter(window).count()
    unmatched = SampleMail.query.filter(
        window, SampleMail.customer_id.is_(None)).count()
    missing_field = SampleMail.query.filter(
        window, SampleMail.field_missing.isnot(None),
        SampleMail.field_missing != "").count()
    return total, unmatched, missing_field


def reconcile_recent(days=RECONCILE_DAYS, *, auto_fill=True, process_code=None):
    """每日对比最近 N 天完整性，缺失自动补拉，差异写补数日志（L873-876）。

    返回新增的 :class:`SampleReconcileLog` 记录；``missing_ids`` 存仍缺失的实例 ID
    （JSON），供 ``retry_reconcile`` 人工重试。定时/CLI 入口见
    ``python -m jobs.sample_reconcile_job``（本波不引入 APScheduler）。
    """
    process_code = process_code or _setting("dingtalk_sample_process_code").strip()
    if not process_code:
        raise SyncError("未配置样品邮寄审批模板 processCode，请在系统设置填写。")
    end = datetime.now()
    start = end - timedelta(days=days)
    remote_ids = _fetch_window_ids(process_code, start, end)
    local_keys = _local_window_keys(start, end)
    missing = [item for item in remote_ids if item not in local_keys]

    filled = 0
    failures = []
    if auto_fill and missing:
        # 实例 ID 保持字符串：钉钉实例 ID 常是长数字串，转 int 会在拼 URL 时出错
        result = _sync_batch(list(missing), process_code, "审批-对账补拉",
                             history=False)
        filled = result["inserted"] + result["updated"]
        # 补拉时被判为重复（skipped）的实例其实本地已有，不算缺失
        failures = result["failures"]
        still_missing = failures
    else:
        # 只看差异、不补拉（auto_fill=False）时，差异本身就是仍缺失集合；
        # 不能记成空，否则「缺失条目可列出」在这条路径上失真。
        still_missing = list(missing)

    total, unmatched, missing_field = _window_stats(start, end)
    status = "成功" if not failures else "部分失败"
    log = SampleReconcileLog(
        window_start=start, window_end=end, days=days,
        remote_count=len(remote_ids), local_count=total,
        filled_count=filled, missing_count=len(still_missing),
        failed_count=len(failures), unmatched_count=unmatched,
        missing_field_count=missing_field,
        missing_ids=_dump_ids(still_missing), status=status,
        detail=(f"远端应拉取 {len(remote_ids)}，本地已有 {len(local_keys)}，"
                f"补拉 {filled}，仍缺 {len(still_missing)}；未关联 {unmatched}，"
                f"字段缺失 {missing_field}"),
    )
    db.session.add(log)
    db.session.commit()
    _log(RECONCILE_JOB, status, log.detail)
    return log


def retry_reconcile(log_id, *, auto_fill=True):
    """人工重试一条对账记录的缺失实例（V1.3 L876「人工可查看与重试」）。"""
    log = db.session.get(SampleReconcileLog, log_id)
    if log is None:
        raise SyncError(f"对账记录不存在：{log_id}")
    ids = _load_ids(log.missing_ids)
    if not auto_fill or not ids:
        return log
    process_code = _setting("dingtalk_sample_process_code").strip()
    if not process_code:
        raise SyncError("未配置样品邮寄审批模板 processCode。")
    result = _sync_batch(list(ids), process_code, "审批-对账重试", history=False)
    log.filled_count = (log.filled_count or 0) + result["inserted"] + result["updated"]
    log.failed_count = len(result["failures"])
    log.missing_count = len(result["failures"])
    log.missing_ids = _dump_ids(result["failures"])
    log.retry_count = (log.retry_count or 0) + 1
    log.retried_at = datetime.now()
    log.status = "成功" if not result["failures"] else "部分失败"
    _total, log.unmatched_count, log.missing_field_count = _window_stats(
        log.window_start, log.window_end)
    db.session.commit()
    _log(RECONCILE_JOB, log.status,
         f"重试第 {log.retry_count} 次：补拉 {result['inserted'] + result['updated']}，"
         f"仍缺 {len(result['failures'])}")
    return log


def _dump_ids(ids):
    import json
    return json.dumps([str(item) for item in ids], ensure_ascii=False) if ids else ""


def _load_ids(raw):
    import json
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [str(item) for item in loaded] if isinstance(loaded, list) else []


def last_success(job=None):
    """最后一次成功时间：运维看板/告警用，无人值守时尤为关键。"""
    q = SyncLog.query.filter_by(source=SOURCE, result="成功")
    if job:
        q = q.filter_by(job=job)
    row = q.order_by(SyncLog.created_at.desc()).first()
    return row.created_at if row else None
