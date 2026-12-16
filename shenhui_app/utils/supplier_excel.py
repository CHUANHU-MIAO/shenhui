"""供应商 Excel 导入 / 导出工具（2026-12-16 供应商向客户维护对齐）。

- ``supplier_template_xlsx``：导入模板（表头 + 示例行 + 填写说明），含
  已启用的供应商自定义字段列；
- ``read_table``：复用客户导入的同款解析（.xlsx/.csv，表头别名容错）；
- ``export_suppliers_xlsx``：按筛选结果导出，含自定义字段列，导出写
  ExportLog（module=supplier）。

供应商导入为**同步小批量**口径（上限 200 行）——供应商是低频主数据，
不引入客户导入的异步任务队列；行级错误逐条报告，不中断整批。
"""
from io import BytesIO

from openpyxl import Workbook

from utils import customer_excel

#: 导入模板列（与 FORM_FIELDS 同源；责任人/部门按姓名/名称文本匹配）
IMPORT_HEADERS = [
    ("supplier_no", "供应商编号", "选填，留空自动生成"),
    ("name", "供应商名称", "必填"),
    ("credit_code", "统一社会信用代码", "选填，18 位；重复将被拒绝"),
    ("contact", "联系人", "选填"),
    ("phone", "联系电话", "选填"),
    ("region", "地区", "选填，如：肥乡"),
    ("address", "地址", "选填"),
    ("category", "分类", "选填，如：材料供应 / 专业分包"),
    ("status", "状态", "合作中 / 潜在供应商 / 已终止，留空默认合作中"),
    ("remark", "备注", "选填"),
]

#: 导出固定列 + 说明（自定义字段列动态追加）
EXPORT_FIELD_LABELS = {
    "supplier_no": "供应商编号",
    "name": "供应商名称",
    "credit_code": "统一社会信用代码",
    "category": "分类",
    "contact": "联系人",
    "phone": "联系电话",
    "region": "地区",
    "address": "地址",
    "status": "状态",
    "owner_name": "责任人",
    "dept": "所属部门",
    "remark": "备注",
    "linked_customer": "关联客户",
    "created_at": "创建时间",
}

DEFAULT_EXPORT_KEYS = (
    "supplier_no", "name", "credit_code", "category", "contact", "phone",
    "region", "address", "status", "owner_name", "dept", "remark",
    "linked_customer", "created_at",
)


def _style_header(ws, headers):
    customer_excel._style_header(ws, headers)


def supplier_template_xlsx(fields=()):
    """导入模板：固定列 + 自定义字段列，附示例行与独立说明行。

    复审 P1-6：``_style_header`` 内部已 ``ws.append(headers)``，调用方不再
    重复 append（否则表头两行，回读会把第二行表头当数据）。说明放在示例行
    之后的独立行（第 4 行起），说明行以「#」开头，导入解析按忽略行处理。
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "供应商导入"
    headers = [h for _, h, _ in IMPORT_HEADERS] + [f.label for f in fields]
    _style_header(ws, headers)
    ws.append([
        "", "示例供应商", "91130100EXAMPLE01", "张工", "13800000000",
        "肥乡", "邯郸市肥乡区XX工业园", "材料供应", "合作中", "示例备注",
    ] + ["" for _ in fields])
    note_row = len(IMPORT_HEADERS) + 4
    ws.cell(row=note_row, column=1).value = (
        "# 说明：编号留空自动生成；名称必填；信用代码重复的行会被拒绝；"
        "状态只接受：合作中 / 潜在供应商 / 已终止；自定义字段直接填文本；"
        "本说明行以 # 开头，导入时自动忽略。")
    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


def _cell_text(value):
    return customer_excel._cell_text(value)


def read_table(raw, filename=""):
    """解析上传文件 → [{表头: 值}]（复用客户导入解析口径）。"""
    return customer_excel.read_table(raw, filename)


def export_suppliers_xlsx(suppliers, fields=(), values_map=None):
    """导出：固定列 + 自定义字段列。values_map = {supplier_id: {key: 文本}}。"""
    values_map = values_map or {}
    headers = [EXPORT_FIELD_LABELS[k] for k in DEFAULT_EXPORT_KEYS] + [
        f.label for f in fields]
    wb = Workbook()
    ws = wb.active
    ws.title = "供应商"
    _style_header(ws, headers)  # 复审 P1-6：_style_header 已 append，不再重复
    for s in suppliers:
        linked = getattr(s, "_linked_customer_name", None)
        row_values = [
            s.supplier_no, s.name, s.credit_code, s.category, s.contact,
            s.phone, s.region, s.address, s.status, s.owner_name,
            s.dept.name if s.dept else "", s.remark,
            linked or "", s.created_at.strftime("%Y-%m-%d %H:%M")
            if s.created_at else "",
        ]
        cf_row = values_map.get(s.id, {})
        row_values += [cf_row.get(f.field_key, "") for f in fields]
        ws.append([_cell_text(v) for v in row_values])
    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream
