"""自定义字段数据仓：定义与取值的存取集中在此，服务层不直接写 ORM。"""
from extensions import db
from models import CustomField, CustomFieldValue


def list_fields(biz_type, only_enabled=False, for_list=False):
    query = CustomField.query.filter_by(biz_type=biz_type)
    if only_enabled:
        query = query.filter(CustomField.status == "启用")
    if for_list:
        query = query.filter(CustomField.show_in_list.is_(True))
    return query.order_by(CustomField.sort, CustomField.id).all()


def get_field(fid, biz_type=None):
    field = db.session.get(CustomField, fid)
    if field is None:
        return None
    if biz_type and field.biz_type != biz_type:
        return None
    return field


def keys_of(biz_type):
    return [k for (k,) in db.session.query(CustomField.field_key)
            .filter(CustomField.biz_type == biz_type).all()]


def label_taken(biz_type, label, exclude_id=None):
    query = CustomField.query.filter(
        CustomField.biz_type == biz_type, CustomField.label == label)
    if exclude_id is not None:
        query = query.filter(CustomField.id != exclude_id)
    return query.first() is not None


def add(field):
    db.session.add(field)
    return field


def delete(field):
    CustomFieldValue.query.filter_by(field_id=field.id).delete()
    db.session.delete(field)


def count_values(field_id):
    return CustomFieldValue.query.filter_by(field_id=field_id).count()


def values_rows(biz_type, ids):
    """批量取某批业务记录的所有自定义值（列表页一次查询）。"""
    if not ids:
        return []
    return (CustomFieldValue.query
            .filter(CustomFieldValue.biz_type == biz_type,
                    CustomFieldValue.biz_id.in_(list(ids)))
            .all())


def values_of(biz_type, biz_id):
    return CustomFieldValue.query.filter_by(biz_type=biz_type, biz_id=biz_id).all()


def get_value(field_id, biz_type, biz_id):
    return CustomFieldValue.query.filter_by(
        field_id=field_id, biz_type=biz_type, biz_id=biz_id).first()


def add_value(row):
    db.session.add(row)
    return row


def upsert_value(field_id, biz_type, biz_id, value, value_json=None):
    """新增或更新一条自定义字段值（P2-14）。

    旧类型只写 ``value``；结构化类型写 ``value_json``，``value`` 留可读摘要，
    保证只看 value 列的旧读取方不会拿到空值。返回 ``(row, changed)``。
    """
    row = get_value(field_id, biz_type, biz_id)
    if row is None:
        row = CustomFieldValue(
            field_id=field_id, biz_type=biz_type, biz_id=biz_id,
            value=value, value_json=value_json,
        )
        db.session.add(row)
        return row, True
    changed = (row.value != value or row.value_json != value_json)
    row.value = value
    row.value_json = value_json
    return row, changed


def delete_value(row):
    db.session.delete(row)
