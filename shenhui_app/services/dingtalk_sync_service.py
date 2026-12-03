"""钉钉数据同步：组织迁移 + 样品邮寄审批历史补数 + 增量。

设计要点（需求方案第十三章）：
- 幂等键：external_id_map(source, external_id, biz_type)，重复同步不产生脏数据；
- 历史补数按 120 天切片、断点存 sync_checkpoint，可续跑；
- 逐条 savepoint：单条失败不影响整批；
- 审批字段按 label 映射（配置化，不写死下标）；异常值进 sync_log，不直接入库；
- 不在 Flask 进程里起定时器：由 systemd timer / cron 调 `python app.py dingtalk-sync`。
"""
from datetime import date, datetime, timedelta

from extensions import db
from models import (Dept, ExternalIdMap, SampleMail, SyncCheckpoint,
                    SyncLog, User)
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
    for raw in rows:
        ext = raw.get("deptId") or raw.get("id")
        name = raw.get("name")
        if not ext or not name:
            continue
        ext = str(ext)
        seen.add(ext)
        dept = Dept.query.filter_by(dingtalk_dept_id=ext).first()
        if dept is None:
            from domain import dept_perms
            dept = Dept(name=name, sort=int(raw.get("order") or 99),
                        dingtalk_dept_id=ext,
                        dept_type=dept_perms.infer_type(name))
            db.session.add(dept)
            db.session.flush()
            created += 1
        else:
            if dept.name != name and not Dept.query.filter(
                Dept.name == name, Dept.id != dept.id
            ).first():
                dept.name = name
                renamed += 1
            dept.status = "启用"
            dept.sort = int(raw.get("order") or dept.sort or 99)
            updated += 1
        parent_ext = raw.get("parentId") or raw.get("parent_id")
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
    dept_ext = dept_id or _setting("dingtalk_root_dept", "1")
    created = updated = 0
    seen = set()
    cursor = 0
    while True:
        users, next_cursor = client.fetch_dept_members(dept_ext, cursor=cursor)
        for raw in users:
            unionid = raw.get("unionid")
            if not unionid:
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
            existing_id = _map_id(unionid, "employee")
            if existing_id:
                emp = db.session.get(User, existing_id)
                if emp:
                    emp.real_name = name
                    if local_dept:
                        emp.dept_id = local_dept
                    updated += 1
            else:
                emp = User(username=f"dt_{unionid[-12:]}", real_name=name,
                           password_hash="!", status="停用", must_change_password=True,
                           dept_id=local_dept, role_id=None)
                db.session.add(emp)
                db.session.flush()
                _remember(unionid, "employee", emp.id)
                created += 1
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
    """钉钉通讯录里已不存在的同步账号 → 停用登录，不动业务数据。"""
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
    return n



# ------------------------------------------------------------------ 审批历史补数

def _form_field(raw, label):
    """按 label 从 form_component_values 取值，不写死下标。"""
    for comp in (raw.get("form_component_values") or []):
        if comp.get("name") == label or comp.get("label") == label:
            return comp.get("value")
    return ""


def _field_map():
    """字段映射表（钉钉 label → 本系统字段），来自系统设置 JSON，可配置。"""
    import json
    raw = _setting("dingtalk_form_field_map", "")
    default = {
        "样品名称": "sample_name", "快递单号": "tracking_no",
        "收件人": "receiver", "收件地址": "address",
        "邮寄日期": "mail_date",
    }
    if not raw:
        return default
    try:
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else default
    except (ValueError, TypeError):
        return default


def sync_approval_history(process_code=None, days=HISTORY_DAYS):
    """历史分段补数：按 120 天切片，从一年前到现在；断点续跑。"""
    process_code = process_code or _setting("dingtalk_sample_process_code").strip()
    if not process_code:
        raise SyncError("未配置样品邮寄审批模板 processCode，请在系统设置填写。")
    end = datetime.now()
    start = end - timedelta(days=days)
    cp = _cursor("approval_history")
    if cp and cp.isdigit():
        start = max(start, datetime.fromtimestamp(int(cp) / 1000))
    total = 0
    cursor_start = start
    while cursor_start < end:
        window_end = min(cursor_start + timedelta(days=WINDOW_DAYS), end)
        s_ms = client.ms(cursor_start)
        e_ms = client.ms(window_end)
        cursor = 0
        while True:
            ids, next_cursor = client.fetch_instance_ids(
                process_code, s_ms, e_ms, cursor=cursor)
            for instance_id in ids:
                if _map_id(instance_id, "sample_mail"):
                    continue  # 幂等：已同步过
                try:
                    db.session.begin_nested()
                    detail = client.fetch_instance_detail(instance_id)
                    _save_sample_mail(instance_id, detail, process_code)
                    total += 1
                except Exception as exc:  # noqa: BLE001
                    db.session.rollback()
                    _log("审批-详情", "失败", f"instance={instance_id} {type(exc).__name__}")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        _save_cursor("approval_history", client.ms(window_end), process_code)
        cursor_start = window_end
    _log("审批-历史补数", "成功", f"回溯 {days} 天，新增 {total} 条")
    return total


def _save_sample_mail(instance_id, detail, process_code=""):
    """翻译审批表单并入库：按 label 映射，异常日期留空进待确认，不猜。"""
    # 防御性幂等：即使外层漏判，同一实例也只入库一次
    if SampleMail.query.filter_by(process_instance_id=str(instance_id)).first():
        return None
    mapping = _field_map()
    values = {}
    for label, field in mapping.items():
        values[field] = (_form_field(detail, label) or "").strip()
    mail_date = None
    if values.get("mail_date"):
        try:
            mail_date = date.fromisoformat(values["mail_date"][:10])
        except (ValueError, TypeError):
            mail_date = None
    submitter_ext = detail.get("originatorUserId") or detail.get("originator")
    submitter_id = _map_id(submitter_ext, "employee") if submitter_ext else None
    import json
    mail = SampleMail(
        process_instance_id=str(instance_id),
        process_code=process_code,
        sample_name=values.get("sample_name") or "",
        tracking_no=values.get("tracking_no") or "",
        receiver=values.get("receiver") or "",
        address=values.get("address") or "",
        mail_date=mail_date,
        employee_id=submitter_id,
        dept_id=db.session.get(User, submitter_id).dept_id if submitter_id else None,
        raw_form=json.dumps(detail, ensure_ascii=False)[:4000],
        status="待确认",
        dingtalk_status=detail.get("status") or "",
    )
    db.session.add(mail)
    db.session.flush()
    _remember(instance_id, "sample_mail", mail.id)
    db.session.commit()


def sync_approval_incremental():
    """增量拉取：上次成功后到现在，兜底 Stream 漏单。"""
    cp = _cursor("approval_incremental")
    end = datetime.now()
    start = datetime.fromtimestamp(int(cp) / 1000) if cp and cp.isdigit() else end - timedelta(days=1)
    process_code = _setting("dingtalk_sample_process_code").strip()
    if not process_code:
        raise SyncError("未配置样品邮寄审批模板 processCode。")
    ids, _ = client.fetch_instance_ids(process_code, client.ms(start), client.ms(end))
    added = 0
    for instance_id in ids:
        if _map_id(instance_id, "sample_mail"):
            continue
        try:
            db.session.begin_nested()
            detail = client.fetch_instance_detail(instance_id)
            _save_sample_mail(instance_id, detail, process_code)
            added += 1
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            _log("审批-增量", "失败", f"instance={instance_id} {type(exc).__name__}")
    _save_cursor("approval_incremental", client.ms(end), process_code)
    _log("审批-增量", "成功", f"新增 {added} 条")
    return added


def last_success(job=None):
    """最后一次成功时间：运维看板/告警用，无人值守时尤为关键。"""
    q = SyncLog.query.filter_by(source=SOURCE, result="成功")
    if job:
        q = q.filter_by(job=job)
    row = q.order_by(SyncLog.created_at.desc()).first()
    return row.created_at if row else None
