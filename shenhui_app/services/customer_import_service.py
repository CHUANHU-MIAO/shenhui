"""客户批量导入：上传 → 校验预览 → 确认写入。

两段式的原因：客户档案是主数据，一旦写错会牵连合同外键与签约快照，
所以上传后先只做校验，把「可导入 / 有问题 / 为什么」摆清楚，用户确认后才落库。
中间结果落盘在 <数据目录>/imports/<token>.json，session 只放 token，
避免把上千行数据塞进 Cookie。
"""
import json
import secrets
import time
from datetime import date
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from config import CUSTOMER_TYPES, DATA_DIR
from domain import customer as customer_rules
from domain.custom_field import FieldError, validate_value
from domain.masterdata import name_key, tax_no_key
from extensions import db
from models import Customer, User, segment_of_dept_id
from repositories import customer_repo as repo
from services import customer_service as customer_svc
from services import custom_field_service as custom_fields
from utils import customer_excel
from utils.audit import write_log

IMPORT_DIR = Path(DATA_DIR) / "imports"
MAX_ROWS = 3000
PREVIEW_TTL_SECONDS = 2 * 60 * 60
STATUS_OPTIONS = ("合作中", "潜在客户", "已终止")


# ---------------------------------------------------------------- 解析与校验

def _user_map():
    users = User.query.all()
    mapping = {}
    for u in users:
        if u.real_name:
            mapping[u.real_name] = u
        if u.username:
            mapping[u.username] = u
    return mapping


def _row_keys(data):
    """一行的 V1.3 归一键：(std_name, tax_no)。

    导入模板没有独立税号列，税号与信用代码同源（模型钩子也是
    ``tax_no_key(tax_no or credit_code)``），所以这里用同一口径取键。
    """
    std = name_key(data.get("name"))
    tax = tax_no_key(data.get("tax_no") or data.get("credit_code"))
    return std, tax


def _existing_key_maps():
    """库内有效档案的归一键 → (customer_no, name, is_deleted)；一次查询，逐行比对。

    R4-1「所有查重入口共用同一校验服务」：这里不自己拼键，直接复用
    ``utils.customer_duplicate.existing_key_maps``（同一 ``name_key`` /
    ``tax_no_key``，且默认包含已删除档案——表7-1 第五行要求已删除也参与阻断，D33）。
    """
    from utils import customer_duplicate as duplicate

    return duplicate.existing_key_maps()


def _hit_text(hit):
    """命中对象文案；已删除档案要给「可申请恢复」的指引（表7-1 第五行）。"""
    no, name = hit[0], hit[1]
    deleted = bool(hit[2]) if len(hit) > 2 else False
    if deleted:
        return f"{name}（{no}，已删除，可申请恢复）"
    return f"{name}（{no}）"


def _header_map(headers, fields):
    """表头 → 固定字段名 或 自定义字段键；返回 (mapped, unknown_headers)。"""
    fixed = {header: key for header, key, _r, _w in customer_excel.CUSTOMER_COLUMNS}
    by_label = {f.label: f.field_key for f in fields}
    mapped, unknown = {}, []
    for header in headers:
        if not header:
            continue
        if header in fixed:
            mapped[header] = ("field", fixed[header])
        elif header in by_label:
            mapped[header] = ("custom", by_label[header])
        else:
            unknown.append(header)
    return mapped, unknown


def build_preview(raw, filename, actor=None):
    """解析并校验，返回预览结构（不写库）。校验失败抛 ValueError。"""
    headers, rows = customer_excel.read_table(raw, filename)
    if not headers:
        raise ValueError("文件是空的，或第一行没有表头")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"单次最多导入 {MAX_ROWS} 行，当前 {len(rows)} 行，请拆成多个文件")

    fields = custom_fields.form_fields()
    mapped, unknown = _header_map(headers, fields)
    if not any(target == ("field", "name") for target in mapped.values()):
        raise ValueError("表头里找不到「客户名称」列，请先下载模板对照")

    users = _user_map()
    seen_no, seen_code, seen_name = set(), {}, {}
    items = []
    for idx, row in enumerate(rows, start=2):
        data, custom_raw = {}, {}
        for header, value in row.items():
            target = mapped.get(header)
            if not target:
                continue
            kind, key = target
            if kind == "field":
                data[key] = value
            else:
                custom_raw[key] = value

        errors, warnings = [], []
        name = (data.get("name") or "").strip()
        if not name:
            errors.append("客户名称为空")
        else:
            # 文件内名称归一后重复（A5）：先在本文件里拦一道
            std_key = name_key(name)
            if std_key and std_key in seen_name:
                errors.append(f"文件内客户名称与第 {seen_name[std_key]} 行归一后重复")
            else:
                seen_name[std_key] = idx

        no = (data.get("customer_no") or "").strip()
        if no:
            if no in seen_no:
                errors.append(f"文件内客户编号 {no} 重复")
            elif repo.exists_by_no(no):
                errors.append(f"客户编号 {no} 已存在")
            seen_no.add(no)

        code = (data.get("credit_code") or "").strip()
        if code:
            # D35：文件内查重必须与「对库比对」同口径（tax_no_key 去空白转大写），
            # 否则同一文件里仅大小写/全半角不同的两行会在预览双双显示"可导入"。
            code_key = tax_no_key(code)
            if code_key in seen_code:
                errors.append(f"文件内信用代码 {code} 与第 {seen_code[code_key]} 行重复")
            elif repo.exists_by_credit_code(code):
                errors.append(f"信用代码 {code} 已有档案，疑似重复建档")
            seen_code[code_key] = idx

        ctype = (data.get("type") or "").strip()
        if ctype and ctype not in CUSTOMER_TYPES:
            warnings.append(f"客户类型「{ctype}」不在字典内，已留空")
            data["type"] = ""

        level = (data.get("level") or "").strip().upper()
        if level and level not in customer_rules.CUSTOMER_LEVELS:
            warnings.append(f"客户等级「{level}」无法识别，按 B 处理")
            level = "B"
        data["level"] = level

        status = (data.get("status") or "").strip()
        if status and status not in STATUS_OPTIONS:
            warnings.append(f"状态「{status}」无法识别，按「合作中」处理")
            status = ""
        data["status"] = status

        owner = None
        owner_raw = (data.get("owner_name") or "").strip()
        if owner_raw:
            owner = users.get(owner_raw)
            if owner is None:
                warnings.append(f"负责人「{owner_raw}」不在系统里，落到导入人身上")
        data["owner_id"] = owner.id if owner else None
        data["owner_name"] = owner.real_name if owner else ""
        if owner is not None and actor is not None:
            try:
                customer_svc.resolve_customer_owner(data, actor)
            except customer_svc.ValidationError as exc:
                errors.append(exc.message)

        custom_clean = {}
        for field in fields:
            if field.field_key not in custom_raw:
                continue
            try:
                custom_clean[field.field_key] = validate_value(
                    field, custom_raw[field.field_key])
            except FieldError as exc:
                errors.append(exc.message)

        items.append({
            "line": idx,
            "name": name or "（无名称）",
            "data": data,
            "custom": custom_clean,
            "errors": errors,
            "warnings": warnings,
        })

    # 第二遍：统一口径（std_name / tax_no）比对库内已有档案（A3/A5）。
    # 一次查询取回全库归一键，避免逐行打库；命中行把"与 KH-xx 重复"写进
    # errors，预览页按红行展示行号与命中原因。
    db_names, db_taxes = _existing_key_maps()
    for it in items:
        data = it["data"]
        std_key, tax = _row_keys(data)
        hit = db_names.get(std_key) if std_key else None
        if hit is not None:
            it["errors"].append(f"名称归一后与已有客户 {_hit_text(hit)} 重复")
        if tax:
            tax_hit = db_taxes.get(tax)
            if tax_hit is not None:
                it["errors"].append(f"税号归一后与已有客户 {_hit_text(tax_hit)} 重复")

    ok = sum(1 for it in items if not it["errors"])
    return {
        "filename": filename,
        "created_at": date.today().isoformat(),
        "total": len(items),
        "ok": ok,
        "bad": len(items) - ok,
        "warn": sum(1 for it in items if it["warnings"] and not it["errors"]),
        "unknown_headers": unknown,
        "items": items,
    }


# ---------------------------------------------------------------- 暂存与写入

def save_preview(preview):
    """预览落盘，返回 token；顺手清掉过期的旧文件。"""
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in IMPORT_DIR.glob("*.json"):
        try:
            if now - old.stat().st_mtime > PREVIEW_TTL_SECONDS:
                old.unlink()
        except OSError:
            pass
    token = secrets.token_urlsafe(16)
    (IMPORT_DIR / f"{token}.json").write_text(
        json.dumps(preview, ensure_ascii=False), encoding="utf-8")
    return token


def load_preview(token):
    if not token or not token.replace("-", "").replace("_", "").isalnum():
        return None
    path = IMPORT_DIR / f"{token}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def drop_preview(token):
    path = IMPORT_DIR / f"{token}.json"
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _reload_conflict(std_key, tax):
    """IntegrityError 后回读冲突对象（A5）：给「与 KH-xx 重复」而不是笼统报错。

    不过滤 ``is_deleted``：已删除档案虽不占部分唯一索引，但可能正是这次冲突的
    来源（同一事务内改名/并发写入），回读要能找到它。
    """
    from sqlalchemy import or_

    conditions = []
    if std_key:
        conditions.append(Customer.std_name == std_key)
    if tax:
        conditions.append(Customer.tax_no == tax)
    if not conditions:
        return None
    return Customer.query.filter(or_(*conditions)).first()


def new_commit_state(actor):
    """建立一批导入共用的查重/编号/自定义字段快照。

    同步与异步导入都通过本函数准备状态，再逐行调用 :func:`commit_row`，避免
    两套入口对查重、编号和自定义字段使用不同口径。
    """
    prefix = f"KH-{date.today().year}-"
    db_names, db_taxes = _existing_key_maps()
    return {
        "existing_numbers": set(repo.numbers_with_prefix(prefix)),
        "db_names": db_names,
        "db_taxes": db_taxes,
        "fields": custom_fields.form_fields(),
    }


def commit_row(item, actor, state=None):
    """提交预览中的一行，返回 ``(是否成功, 失败文案)``。

    本函数不提交外层事务，调用方决定是整批提交（同步路径）还是逐行提交
    （异步任务）。每行仍使用 savepoint：唯一约束只回滚当前行，不影响同批其他
    行。A5 的冲突回读与「KH-xx（名称）」明细也在这里统一维护。
    """
    if state is None:
        state = new_commit_state(actor)

    line = item["line"]
    if item["errors"]:
        return False, f"第 {line} 行：{'；'.join(item['errors'])}"

    data = item["data"]
    no = (data.get("customer_no") or "").strip()
    if not no:
        no = customer_rules.next_customer_no(state["existing_numbers"])
    if repo.exists_by_no(no):
        return False, f"第 {line} 行：编号 {no} 已被占用，已跳过"

    # 预览到确认之间可能有新档案写入，写库前再按统一口径查一次。
    std_key, tax = _row_keys(data)
    hit = state["db_names"].get(std_key) if std_key else None
    if hit is None and tax:
        hit = state["db_taxes"].get(tax)
    if hit is not None:
        return False, f"第 {line} 行：与 {_hit_text(hit)} 重复，已跳过"
    state["existing_numbers"].add(no)

    try:
        owner = customer_svc.resolve_customer_owner(data, actor)
    except customer_svc.ValidationError as exc:
        return False, f"第 {line} 行：{exc.message}"
    owner_dept_id = owner.dept_id or getattr(actor, "dept_id", None)

    customer = Customer(
        customer_no=no,
        name=data.get("name"),
        credit_code=(data.get("credit_code") or "").strip() or None,
        type=(data.get("type") or "").strip() or None,
        industry=(data.get("industry") or "").strip() or None,
        region=(data.get("region") or "").strip() or None,
        level=data.get("level") or "B",
        status=data.get("status") or customer_rules.CUSTOMER_STATUS_DEFAULT,
        created_by_id=getattr(actor, "id", None),
        owner_id=owner.id,
        owner_name=owner.real_name or owner.username,
        dept_id=owner_dept_id,
        # C1 / 施工单 0010：导入与手工建档同口径——板块随最终负责人的归属部门
        # 在同一 insert 里落库，Excel 里就算有「板块」列也不采信（部门是唯一来源）。
        segment=segment_of_dept_id(owner_dept_id),
        address=(data.get("address") or "").strip() or None,
        remark=(data.get("remark") or "").strip() or None,
    )
    try:
        with db.session.begin_nested():
            db.session.add(customer)
            db.session.flush()
            if item["custom"]:
                custom_fields.save_values(
                    custom_fields.BIZ_CUSTOMER, customer.id, {},
                    fields=state["fields"], cleaned=item["custom"])
    except IntegrityError:
        # savepoint 已回滚到冲突之前；回读冲突对象给出具体重复对象。
        try:
            db.session.expunge(customer)
        except Exception:  # noqa: BLE001 —— 已被 savepoint 回滚逐出则忽略
            pass
        conflict = _reload_conflict(std_key, tax)
        if conflict is not None:
            suffix = "（已删除，可申请恢复）" if conflict.is_deleted else ""
            return (
                False,
                f"第 {line} 行：与 {conflict.customer_no}"
                f"（{conflict.name}{suffix}）重复，已跳过",
            )
        return False, f"第 {line} 行：写入失败（唯一约束冲突），已跳过"
    except Exception as exc:  # noqa: BLE001 —— 单行冲突不影响本批其他行
        return False, f"第 {line} 行：写入失败（{exc.__class__.__name__}）"

    # 本批内后续行也要能命中刚写入的键。
    if std_key:
        state["db_names"].setdefault(std_key, (no, data.get("name")))
    if tax:
        state["db_taxes"].setdefault(tax, (no, data.get("name")))
    return True, None


def commit_preview(preview, actor):
    """把预览里没有错误的行写库。返回 (成功数, 跳过数, 错误清单)。

    同步兼容入口：仍保持原有整批事务与逐行 savepoint 语义。异步任务逐行复用
    :func:`commit_row`，不复制查重、建档和冲突明细规则。
    """
    state = new_commit_state(actor)
    ok, skipped, errors = 0, 0, []

    for item in preview.get("items", []):
        success, error = commit_row(item, actor, state)
        if success:
            ok += 1
        else:
            skipped += 1
            errors.append(error)

    write_log("导入", "客户", "Excel",
              f"{preview.get('filename', '')}：成功 {ok} 条 / 跳过 {skipped} 条")
    db.session.commit()
    return ok, skipped, errors[:50]
