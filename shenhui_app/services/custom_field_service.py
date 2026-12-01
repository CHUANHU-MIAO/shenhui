"""自定义字段应用服务：定义管理 + 取值读写 + 批量取值。

值写入不在这里 commit —— 客户/合同保存是一个整体事务，字段值必须与主表一起成功或一起回滚。
字段定义的增删改才自己 commit（管理页是独立动作）。

一套定义表同时服务多个业务对象，用 biz_type 区分：
- customer：客户档案
- contract：合同（合同台账 + 登记表单 + 详情页）
两者的字段键空间、管理页、日志口径都按 biz_type 隔离，互不干扰。
"""
from extensions import db
from domain import custom_field as rules
from models import CustomField, CustomFieldValue
from repositories import custom_field_repo as repo
from utils import customer_excel
from utils.audit import write_log

BIZ_CUSTOMER = "customer"
BIZ_CONTRACT = "contract"
BIZ_TYPES = (BIZ_CUSTOMER, BIZ_CONTRACT)
BIZ_LABELS = {BIZ_CUSTOMER: "客户", BIZ_CONTRACT: "合同"}
# 管理页权限跟着各自主模块的 edit 走：能改档案的人才能决定档案要收哪些信息
BIZ_MODULES = {BIZ_CUSTOMER: "customer", BIZ_CONTRACT: "contract"}
DEFAULT_BIZ = BIZ_CUSTOMER

FieldError = rules.FieldError

_contract_reserved = None


def reserve_labels(biz_type):
    """与导入模板固定列重名的字段会让表头识别二义（固定列优先），定义时就拦住。"""
    global _contract_reserved
    if biz_type == BIZ_CUSTOMER:
        return {header for header, _key, _req, _w in customer_excel.CUSTOMER_COLUMNS}
    if biz_type == BIZ_CONTRACT:
        if _contract_reserved is None:
            # 延迟导入：contract_service 反过来要用本模块写值，模块级导入会成环
            from services import contract_service
            _contract_reserved = set(contract_service.IMPORT_MAP) | {"扫描件"}
        return _contract_reserved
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


def _guard_label(label, biz_type, exclude_id=None):
    if label in reserve_labels(biz_type):
        raise FieldError(
            f"「{label}」是{label_of(biz_type)}的固定列，换个名字（导入时会按固定列识别）")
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
    write_log("新增自定义字段", label_of(biz_type), label,
              f"{rules.TYPE_LABELS.get(ftype, ftype)}"
              + ("，必填" if field.required else "")
              + ("，列表展示" if field.show_in_list else ""))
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

def values_of(biz_type, biz_id):
    """单个业务记录的自定义值：{field_key: value}。"""
    if not biz_id:
        return {}
    rows = repo.values_of(biz_type, biz_id)
    if not rows:
        return {}
    key_by_id = {f.id: f.field_key for f in repo.list_fields(biz_type)}
    return {key_by_id.get(r.field_id): r.value for r in rows if r.field_id in key_by_id}


def values_map(biz_type, ids):
    """批量：{biz_id: {field_key: value}}，列表页一次查完。"""
    rows = repo.values_rows(biz_type, ids)
    if not rows:
        return {}
    key_by_id = {f.id: f.field_key for f in repo.list_fields(biz_type)}
    out = {}
    for r in rows:
        key = key_by_id.get(r.field_id)
        if key:
            out.setdefault(r.biz_id, {})[key] = r.value
    return out


def display_rows(biz_type, biz_id, fields=None):
    """详情页用：把定义和值配成 [(label, 显示值, 类型)]，空值也占位。"""
    fields = fields if fields is not None else repo.list_fields(biz_type)
    values = values_of(biz_type, biz_id)
    return [(f.label, rules.display_value(f, values.get(f.field_key, "")), f.field_type)
            for f in fields]


def clean_values(fields, form):
    """按定义校验一组值，返回 {field_key: 清洗后的值}；不合法抛 FieldError。

    form 里没有的字段不参与（停用字段的值原样保留，不会被表单清掉）。
    """
    cleaned = {}
    for field in fields:
        if field.field_key not in form:
            continue
        cleaned[field.field_key] = rules.validate_value(field, form.get(field.field_key))
    return cleaned


def save_values(biz_type, biz_id, form, fields=None, cleaned=None):
    """把校验过的值写库（空值删行）。不 commit，跟随调用方事务。

    返回实际变化的字段数，供日志用。
    """
    fields = fields if fields is not None else repo.list_fields(biz_type, only_enabled=True)
    cleaned = cleaned if cleaned is not None else clean_values(fields, form)
    changed = 0
    for field in fields:
        if field.field_key not in cleaned:
            continue
        value = cleaned[field.field_key]
        row = repo.get_value(field.id, biz_type, biz_id)
        if not value:
            if row is not None:
                repo.delete_value(row)
                changed += 1
            continue
        if row is None:
            repo.add_value(CustomFieldValue(
                field_id=field.id, biz_type=biz_type, biz_id=biz_id, value=value))
            changed += 1
        elif row.value != value:
            row.value = value
            changed += 1
    return changed
