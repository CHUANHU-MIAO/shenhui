"""自定义字段应用服务：定义管理 + 取值读写 + 批量取值 + 样品快递钉钉同名同步。

值写入不在这里 commit —— 客户保存是一个整体事务，字段值必须与主表一起成功或一起回滚。
字段定义的增删改才自己 commit（管理页是独立动作）。

定义表用 biz_type 区分业务对象：customer 客户档案 / supplier 供应商 /
sample 样品快递（2026-12-18）。样品快递的文本类字段在钉钉审批同步时按
「字段名称 = 钉钉组件名称」单向写入；其余类型只在本系统维护。
"""
import json

from extensions import db
from domain import custom_field as rules
from models import Attachment, CustomField, CustomFieldValue
from repositories import custom_field_repo as repo
from utils import customer_excel
from utils.audit import write_log

BIZ_CUSTOMER = "customer"
# 2026-12-16 对齐：供应商维护也支持自定义字段（定义/值/表单/导入导出同构）。
BIZ_SUPPLIER = "supplier"
# 2026-12-18：样品快递也接入自定义字段（台账列、手工补录、单条扩展字段编辑、
# 钉钉同名基础字段单向同步）。
BIZ_SAMPLE = "sample"
BIZ_TYPES = (BIZ_CUSTOMER, BIZ_SUPPLIER, BIZ_SAMPLE)
BIZ_LABELS = {BIZ_CUSTOMER: "客户", BIZ_SUPPLIER: "供应商", BIZ_SAMPLE: "样品快递"}
# 管理页权限跟着各自主模块的 edit 走：能改档案的人才能决定档案要收哪些信息
BIZ_MODULES = {BIZ_CUSTOMER: "customer", BIZ_SUPPLIER: "supplier", BIZ_SAMPLE: "sample"}
DEFAULT_BIZ = BIZ_CUSTOMER

#: 样品快递内置字段/固定口径列，不允许自定义字段重名（会把展示与钉钉映射搅乱）。
_SAMPLE_FIXED_LABELS = frozenset({
    "客户名称", "客户", "统一社会信用代码", "税号", "纳税人识别号", "客户税号",
    "客户编号", "客户编码", "客户代码", "申请人", "申请部门", "申请人部门",
    "样品名称", "样品数量", "样品单位", "寄样明细", "明细",
    "收件人", "收件地址", "联系电话", "收件人电话", "快递单号", "承运商",
    "快递公司", "邮寄日期", "审批状态", "处理状态", "跟进状态", "后续跟踪",
    "持续标注", "沟通记录", "来源",
})

FieldError = rules.FieldError

def reserve_labels(biz_type):
    """与导入模板固定列重名的字段会让表头识别二义（固定列优先），定义时就拦住。"""
    if biz_type == BIZ_CUSTOMER:
        return {header for header, _key, _req, _w in customer_excel.CUSTOMER_COLUMNS}
    if biz_type == BIZ_SAMPLE:
        return set(_SAMPLE_FIXED_LABELS)
    return set()


def label_of(biz_type):
    return BIZ_LABELS.get(biz_type, biz_type)


# ---------------------------------------------------------------- 定义

def definitions(biz_type=BIZ_CUSTOMER, only_enabled=False):
    return repo.list_fields(biz_type, only_enabled=only_enabled)


def form_fields(biz_type=BIZ_CUSTOMER):
    """表单上要渲染的字段：只取启用的。"""
    return repo.list_fields(biz_type, only_enabled=True)


def list_fields(biz_type=BIZ_CUSTOMER):
    """列表页要追加的列：启用 + 勾了「在列表显示」，最多 3 个。"""
    rows = repo.list_fields(biz_type, only_enabled=True, for_list=True)
    return rows[:rules.MAX_LIST_COLUMNS]


def field_types():
    return rules.FIELD_TYPES, rules.TYPE_LABELS


def type_hints():
    """定义页每类字段的填写说明（P2-14），纯展示文案。"""
    return rules.TYPE_HINTS


def _guard_label(label, biz_type, exclude_id=None):
    if label in reserve_labels(biz_type):
        raise FieldError(
            f"「{label}」是{label_of(biz_type)}的内置字段，换个名字"
            + ("（导入时会按固定列识别）" if biz_type == BIZ_CUSTOMER else ""))
    if repo.label_taken(biz_type, label, exclude_id=exclude_id):
        raise FieldError(f"已经有叫「{label}」的字段了")


def create_field(biz_type, form, actor=None):
    label, ftype, options = rules.validate_definition(
        form.get("label"), form.get("field_type"), form.get("options_text"))
    _guard_label(label, biz_type)
    field = CustomField(
        biz_type=biz_type,
        field_key=rules.next_key(repo.keys_of(biz_type)),
        label=label,
        field_type=ftype,
        options_text="\n".join(options),
        required=form.get("required") == "1",
        show_in_list=form.get("show_in_list") == "1",
        sort=_next_sort(biz_type),
        status="启用",
    )
    repo.add(field)
    db.session.flush()
    backfilled = 0
    if biz_type == BIZ_SAMPLE and rules.normalize_type(field.field_type) in rules.DINGTALK_SYNC_TYPES:
        # 新建样品字段时，尽力从已同步的钉钉原始表单回填历史记录（raw_form 按旧口径
        # 只存前 4000 字，截断无法解析的记录跳过；不新增外部调用）。
        backfilled = _backfill_sample_field(field)
    write_log("新增自定义字段", label_of(biz_type), label,
              f"{rules.TYPE_LABELS.get(ftype, ftype)}"
              + ("，必填" if field.required else "")
              + ("，列表展示" if field.show_in_list else "")
              + (f"，从已同步钉钉原始表单回填 {backfilled} 条" if backfilled else ""))
    db.session.commit()
    return field


def update_field(field, form, actor=None):
    label, ftype, options = rules.validate_definition(
        form.get("label"), form.get("field_type"), form.get("options_text"))
    _guard_label(label, field.biz_type, exclude_id=field.id)
    field.label = label
    field.field_type = ftype
    field.options_text = "\n".join(options)
    field.required = form.get("required") == "1"
    field.show_in_list = form.get("show_in_list") == "1"
    if form.get("sort") not in (None, ""):
        try:
            field.sort = int(form.get("sort"))
        except (TypeError, ValueError):
            pass
    write_log("修改自定义字段", label_of(field.biz_type), label,
              f"{rules.TYPE_LABELS.get(ftype, ftype)}"
              + ("，必填" if field.required else "")
              + ("，列表展示" if field.show_in_list else ""))
    db.session.commit()
    return field


def toggle_field(field):
    """停用 / 启用：停用只是不给新录入，历史值原样保留。"""
    field.status = "停用" if field.status == "启用" else "启用"
    write_log("切换自定义字段状态", label_of(field.biz_type), field.label, field.status)
    db.session.commit()
    return field


def delete_field(field):
    label = field.label
    n = repo.count_values(field.id)
    repo.delete(field)
    write_log("删除自定义字段", label_of(field.biz_type), label,
              f"同时清除 {n} 条已填数据" if n else "无已填数据")
    db.session.commit()
    return n


def value_count(field):
    return repo.count_values(field.id)


def _next_sort(biz_type):
    rows = repo.list_fields(biz_type)
    return (max((r.sort or 0) for r in rows) + 10) if rows else 10


# ---------------------------------------------------------------- 取值

def _type_by_id(biz_type):
    return {f.id: f.field_type for f in repo.list_fields(biz_type)}


def _row_text(row, ftype):
    """旧读取方拿到的始终是普通文本；结构化类型读 value_json 并转纯文本。"""
    if ftype in rules.STRUCTURED_TYPES:
        raw = getattr(row, "value_json", None)
        if raw in (None, ""):
            raw = getattr(row, "value", "")
        data = rules.parse_structured(ftype, raw)
        if ftype in rules.FILE_TYPES:
            # 列表/导出展示附件简称或原名，不暴露裸 ID。
            return "、".join(v["name"] for v in _attachment_views(data))
        return rules.display_structured(ftype, data)
    return getattr(row, "value", "")


def values_of(biz_type, biz_id):
    """单个业务记录的自定义值：{field_key: 可读文本}。

    结构化类型从 value_json 解析后转纯文本，表单/导出/列表等旧调用方无需改动。
    """
    if not biz_id:
        return {}
    rows = repo.values_of(biz_type, biz_id)
    if not rows:
        return {}
    fields = repo.list_fields(biz_type)
    key_by_id = {f.id: f.field_key for f in fields}
    type_by_id = {f.id: f.field_type for f in fields}
    return {
        key_by_id[r.field_id]: _row_text(r, type_by_id.get(r.field_id, "text"))
        for r in rows if r.field_id in key_by_id
    }


def values_map(biz_type, ids):
    """批量：{biz_id: {field_key: 可读文本}}，列表页一次查完。"""
    rows = repo.values_rows(biz_type, ids)
    if not rows:
        return {}
    fields = repo.list_fields(biz_type)
    key_by_id = {f.id: f.field_key for f in fields}
    type_by_id = {f.id: f.field_type for f in fields}
    out = {}
    for r in rows:
        key = key_by_id.get(r.field_id)
        if key:
            out.setdefault(r.biz_id, {})[key] = _row_text(
                r, type_by_id.get(r.field_id, "text"))
    return out


def _attachment_views(ids):
    """把附件 ID 列表解析成可渲染的视图（只取 active，丢掉失效 ID）。"""
    valid = [int(x) for x in (ids or []) if str(x).isdigit()]
    if not valid:
        return []
    rows = Attachment.query.filter(
        Attachment.id.in_(valid), Attachment.status == "active").all()
    by_id = {r.id: r for r in rows}
    views = []
    for aid in valid:
        att = by_id.get(aid)
        if att is None:
            continue
        views.append({
            "id": att.id,
            "name": att.short_label or att.original_name,
            "short_label": att.short_label or "",
            "original_name": att.original_name,
            "size": att.size,
        })
    return views


def display_rows(biz_type, biz_id, fields=None):
    """详情页用：[(label, 显示值, 类型, 结构化数据, field_key)]，空值也占位。

    第 4 项：多选/明细给出解析后的 Python 值；图片/附件给出附件视图字典列表；
    第 5 项给出字段键，供详情页渲染上传入口。旧调用方只取前三项仍可用。
    """
    fields = fields if fields is not None else repo.list_fields(biz_type)
    row_by_field = {r.field_id: r for r in repo.values_of(biz_type, biz_id)} if biz_id else {}
    result = []
    for f in fields:
        row = row_by_field.get(f.id)
        raw = getattr(row, "value", "") or ""
        if f.field_type in rules.STRUCTURED_TYPES:
            stored = getattr(row, "value_json", None)
            data = rules.parse_structured(
                f, stored if stored not in (None, "") else raw)
            if f.field_type in rules.FILE_TYPES:
                views = _attachment_views(data)
                shown = "、".join(v["name"] for v in views)
            else:
                views = data
                shown = rules.display_structured(f, data)
            result.append((f.label, shown, f.field_type, views, f.field_key))
        else:
            result.append((f.label, rules.display_value(f, raw), f.field_type,
                           None, f.field_key))
    return result


def form_values(biz_type, biz_id, fields=None):
    """编辑表单回显用：标量返回原文，多选返回列表，明细返回 JSON 文本。

    与 ``values_of``（展示用纯文本）分开，避免明细的「列:值；行」摘要被再次
    提交时被当成原始 JSON 行数组而校验失败。图片/附件返回附件 ID 列表。
    """
    if not biz_id:
        return {}
    fields = fields if fields is not None else repo.list_fields(biz_type)
    rows = {r.field_id: r for r in repo.values_of(biz_type, biz_id)}
    out = {}
    for f in fields:
        row = rows.get(f.id)
        raw = (getattr(row, "value", None) or "") if row is not None else ""
        if f.field_type in rules.STRUCTURED_TYPES:
            stored = getattr(row, "value_json", None) if row is not None else None
            data = rules.parse_structured(
                f, stored if stored not in (None, "") else raw)
            if f.field_type == "table":
                out[f.field_key] = (json.dumps(data, ensure_ascii=False)
                                    if data else "")
            else:
                out[f.field_key] = data or []
        else:
            out[f.field_key] = raw
    return out


def append_attachment_value(biz_id, field, att_id, actor=None,
                            biz_type=BIZ_CUSTOMER):
    """给图片/附件字段追加一个已上传附件 ID（附件端点调用，不 commit）。

    上传的实体附件由 attachments 蓝图创建；这里只把 ID 追加到字段的结构化值，
    写入与附件同事务，失败一起回滚。
    """
    row = repo.get_value(field.id, biz_type, biz_id)
    raw = (row.value_json if row and row.value_json not in (None, "")
           else (row.value if row else ""))
    data = rules.parse_structured(field, raw) or []
    ids = [int(x) for x in data if str(x).isdigit()]
    if int(att_id) not in ids:
        ids.append(int(att_id))
    packed = rules.validate_value(field, ids)
    summary = rules.display_structured(field, rules.parse_structured(field, packed))
    repo.upsert_value(field.id, biz_type, biz_id, summary, packed)
    if actor is not None:
        write_log("自定义字段附件上传", BIZ_LABELS.get(biz_type, biz_type), biz_id,
                  f"字段「{field.label}」新增附件 #{att_id}")
    return ids


# ---------------------------------------------------------------- 样品钉钉同名同步

def _dingtalk_component(detail, label):
    """按名称从钉钉审批详情取组件；返回 (是否找到, 原始值)。"""
    if not isinstance(detail, dict):
        return False, None
    for comp in (detail.get("form_component_values") or []):
        if not isinstance(comp, dict):
            continue
        if comp.get("name") == label or comp.get("label") == label:
            return True, comp.get("value")
    return False, None


def _dingtalk_raw_for_field(field, raw):
    """把钉钉组件原始值收敛成自定义字段可校验的输入；无法对应返回 None 跳过。"""
    ftype = rules.normalize_type(field.field_type)
    if raw is None:
        return ""
    if isinstance(raw, dict):
        return None
    if ftype == "multi_select":
        if isinstance(raw, (list, tuple)):
            items = []
            for item in raw:
                if isinstance(item, (dict, list, tuple)) or item is None:
                    return None
                text = str(item).strip()
                if text:
                    items.append(text)
            return items
        return raw
    if isinstance(raw, (list, tuple)):
        # 单选组件偶尔回传单元素数组；只接受纯标量，别把附件/明细数组硬塞进来。
        if ftype == "select" and len(raw) == 1 and not isinstance(
                raw[0], (dict, list, tuple)):
            return raw[0]
        return None
    if ftype == "date":
        text = str(raw).strip()
        if not text:
            return ""
        if text.isdigit():
            from domain import sample as sample_rules
            parsed = sample_rules.parse_datetime(text)
            if parsed is not None:
                return parsed.date().isoformat()
        if len(text) >= 10 and text[4:5] == "-" and text[7:8] == "-":
            return text[:10]
        return text
    return raw


def sync_from_dingtalk(biz_id, detail):
    """把钉钉审批中与自定义字段同名的组件值写入 sample 自定义字段（不 commit）。

    只处理启用且类型在 ``DINGTALK_SYNC_TYPES`` 内的字段；同名组件存在但值非法
    时跳过该字段，不让自定义字段校验拖垮整条审批入库。组件不存在时不改动原值
    （保留手工维护内容）；组件存在且为空时清空该值（必填字段校验失败则保留）。
    返回发生变化的字段数。
    """
    if not biz_id or not isinstance(detail, dict):
        return 0
    fields = [
        f for f in repo.list_fields(BIZ_SAMPLE, only_enabled=True)
        if rules.normalize_type(f.field_type) in rules.DINGTALK_SYNC_TYPES
    ]
    if not fields:
        return 0
    changed = 0
    for field in fields:
        found, raw = _dingtalk_component(detail, field.label)
        if not found:
            continue
        if _save_dingtalk_field_value(field, biz_id, raw):
            changed += 1
    return changed


def _save_dingtalk_field_value(field, biz_id, raw):
    """把一个钉钉组件原始值校验并写入 sample 自定义字段；返回是否有变化。"""
    value = _dingtalk_raw_for_field(field, raw)
    if value is None:
        return False
    try:
        packed = rules.validate_value(field, value)
    except FieldError:
        return False
    if field.field_type in rules.STRUCTURED_TYPES:
        data = rules.parse_structured(field, packed)
        summary = rules.display_structured(field, data)
        value_json = packed
    else:
        summary, value_json = packed, None
    if not summary and not value_json:
        row = repo.get_value(field.id, BIZ_SAMPLE, biz_id)
        if row is None:
            return False
        repo.delete_value(row)
        return True
    _row, did_change = repo.upsert_value(
        field.id, BIZ_SAMPLE, biz_id, summary, value_json)
    return did_change


def _backfill_sample_field(field):
    """从已落库的钉钉 raw_form 回填某个新建的样品自定义字段（尽力而为）。"""
    from models import SampleMail

    changed = 0
    rows = (db.session.query(SampleMail.id, SampleMail.raw_form)
            .filter(SampleMail.raw_form.isnot(None),
                    SampleMail.source == "钉钉同步").all())
    for sample_id, raw_form in rows:
        try:
            detail = json.loads(raw_form)
        except (TypeError, ValueError):
            continue
        if not isinstance(detail, dict):
            continue
        found, raw = _dingtalk_component(detail, field.label)
        if not found:
            continue
        if _save_dingtalk_field_value(field, sample_id, raw):
            changed += 1
    return changed


def clean_values(fields, form):
    """按定义校验一组值，返回 {field_key: 清洗后的值}；不合法抛 FieldError。

    form 兼容两种形态：request.form（ImmutableMultiDict，走 ``getlist``）
    与纯 dict（dict-of-lists——蓝图的 form_data 已用 ``getlist`` 收集）。
    多选（multi_select）取全部勾选值；其余类型取首值。

    复审 P1-10：启用字段**缺键视为空值参与必填校验**（此前直接跳过，
    导入/改表单键名可绕过必填）；停用字段不参与（值原样保留）。
    """
    cleaned = {}
    for field in fields:
        is_multi = rules.normalize_type(field.field_type) == "multi_select"
        if hasattr(form, "getlist"):
            raw = (form.getlist(field.field_key) if is_multi
                   else form.get(field.field_key))
            present = field.field_key in form
        else:
            values = form.get(field.field_key) if field.field_key in form else None
            present = field.field_key in form
            if isinstance(values, list):
                raw = values if is_multi else (values[0] if values else "")
            else:
                raw = values
        if not present:
            if field.required:
                # 缺键按空值走必填校验（dict-of-lists 路径显式给空值）
                cleaned[field.field_key] = rules.validate_value(field, "")
            continue
        cleaned[field.field_key] = rules.validate_value(field, raw)
    return cleaned


def save_values(biz_type, biz_id, form=None, fields=None, cleaned=None):
    """把校验过的值写库（空值删行）。不 commit，跟随调用方事务。

    ``form`` 与 ``cleaned`` 二选一：已预清洗的调用方（供应商导入/编辑链路）
    直接传 ``cleaned``；常规表单路径传 ``form``。form 缺省兼容旧调用方。
    返回实际变化的字段数，供日志用。
    """
    fields = fields if fields is not None else repo.list_fields(biz_type, only_enabled=True)
    cleaned = cleaned if cleaned is not None else clean_values(fields, form or {})
    changed = 0
    for field in fields:
        if field.field_key not in cleaned:
            continue
        packed = cleaned[field.field_key]
        if field.field_type in rules.STRUCTURED_TYPES:
            # P2-14：结构化值存 value_json；value 只留可读摘要兼容旧读取方。
            data = rules.parse_structured(field, packed)
            summary = rules.display_structured(field, data)
            value_json = packed
        else:
            summary, value_json = packed, None
        if not summary and not value_json:
            row = repo.get_value(field.id, biz_type, biz_id)
            if row is not None:
                repo.delete_value(row)
                changed += 1
            continue
        _row, did_change = repo.upsert_value(
            field.id, biz_type, biz_id, summary, value_json)
        if did_change:
            changed += 1
    return changed
