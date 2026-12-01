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

from config import CUSTOMER_TYPES, DATA_DIR
from domain import customer as customer_rules
from domain.custom_field import FieldError, validate_value
from extensions import db
from models import Customer, User
from repositories import customer_repo as repo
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


def build_preview(raw, filename):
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
    seen_no, seen_code = set(), set()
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

        no = (data.get("customer_no") or "").strip()
        if no:
            if no in seen_no:
                errors.append(f"文件内客户编号 {no} 重复")
            elif repo.exists_by_no(no):
                errors.append(f"客户编号 {no} 已存在")
            seen_no.add(no)

        code = (data.get("credit_code") or "").strip()
        if code:
            if code in seen_code:
                errors.append(f"文件内信用代码 {code} 重复")
            elif repo.exists_by_credit_code(code):
                errors.append(f"信用代码 {code} 已有档案，疑似重复建档")
            seen_code.add(code)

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


def commit_preview(preview, actor):
    """把预览里没有错误的行写库。返回 (成功数, 跳过数, 错误清单)。

    每行一个 savepoint：某行撞唯一约束只回滚这一行，不影响本批其他行。
    """
    prefix = f"KH-{date.today().year}-"
    existing = set(repo.numbers_with_prefix(prefix))
    fields = custom_fields.form_fields()
    ok, skipped, errors = 0, 0, []

    for item in preview.get("items", []):
        if item["errors"]:
            skipped += 1
            continue
        data = item["data"]
        no = (data.get("customer_no") or "").strip()
        if not no:
            no = customer_rules.next_customer_no(existing)
        if repo.exists_by_no(no):
            skipped += 1
            errors.append(f"第 {item['line']} 行：编号 {no} 已被占用，已跳过")
            continue
        existing.add(no)

        customer = Customer(
            customer_no=no,
            name=data.get("name"),
            credit_code=(data.get("credit_code") or "").strip() or None,
            type=(data.get("type") or "").strip() or None,
            industry=(data.get("industry") or "").strip() or None,
            region=(data.get("region") or "").strip() or None,
            level=data.get("level") or "B",
            status=data.get("status") or customer_rules.CUSTOMER_STATUS_DEFAULT,
            owner_id=data.get("owner_id") or actor.id,
            owner_name=data.get("owner_name") or getattr(actor, "real_name", ""),
            dept_id=getattr(actor, "dept_id", None),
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
                        fields=fields, cleaned=item["custom"])
        except Exception as exc:  # noqa: BLE001 —— 单行冲突不影响本批其他行
            skipped += 1
            errors.append(f"第 {item['line']} 行：写入失败（{exc.__class__.__name__}）")
            continue
        ok += 1

    write_log("导入", "客户", "Excel",
              f"{preview.get('filename', '')}：成功 {ok} 条 / 跳过 {skipped} 条")
    db.session.commit()
    return ok, skipped, errors[:50]
