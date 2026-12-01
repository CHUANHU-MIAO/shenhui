"""客户 Excel 导入导出的收发层：列定义、读表、生成工作簿。

只做"字节 ↔ 二维表"的搬运与格式，业务校验在 services/customer_import_service。
列定义放这里，是为了让导出、模板下载、导入解析共用同一份表头，不会各写一套。
"""
import csv
import io
from datetime import date, datetime

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

# (表头, 字段名, 是否必填, 列宽)
CUSTOMER_COLUMNS = [
    ("客户名称", "name", True, 34),
    ("客户编号", "customer_no", False, 16),
    ("统一社会信用代码", "credit_code", False, 22),
    ("客户类型", "type", False, 12),
    ("所属行业", "industry", False, 16),
    ("地区", "region", False, 18),
    ("客户等级", "level", False, 10),
    ("状态", "status", False, 12),
    ("负责人", "owner_name", False, 12),
    ("地址", "address", False, 30),
    ("备注", "remark", False, 30),
]

HEAD_FILL = PatternFill("solid", fgColor="101B3A")
HEAD_FONT = Font(color="FFFFFF", bold=True)

FIELD_KEYS = [key for _h, key, _r, _w in CUSTOMER_COLUMNS]
HEADER_BY_KEY = {key: header for header, key, _r, _w in CUSTOMER_COLUMNS}


def _cell_text(value):
    """单元格转文本：日期按 2026-03-01 输出，数字去掉多余的 .0。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _style_header(ws, headers):
    ws.append(headers)
    for cell in ws[1]:
        cell.font = HEAD_FONT
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"


def build_xlsx(sheet_title, headers, rows, widths=None, notes=None):
    """通用工作簿：一张数据表 + 可选的「填写说明」表。返回 BytesIO。"""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31]
    _style_header(ws, headers)
    for row in rows:
        ws.append(row)
    if widths:
        for idx, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = width
    else:
        for idx in range(1, len(headers) + 1):
            ws.column_dimensions[get_column_letter(idx)].width = 18

    if notes:
        guide = wb.create_sheet("填写说明")
        _style_header(guide, ["列名", "是否必填", "填写要求"])
        for item in notes:
            guide.append(list(item))
        for col, width in zip("ABC", [22, 12, 74]):
            guide.column_dimensions[col].width = width
        for row in guide.iter_rows(min_row=2):
            row[2].alignment = Alignment(wrap_text=True, vertical="top")

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


def export_customers_xlsx(customers, fields=(), values_map=None):
    """导出客户档案：固定列 + 当前启用的自定义字段列。"""
    values_map = values_map or {}
    headers = [h for h, _k, _r, _w in CUSTOMER_COLUMNS] + [f.label for f in fields]
    widths = [w for _h, _k, _r, w in CUSTOMER_COLUMNS] + [20 for _ in fields]
    rows = []
    for c in customers:
        custom = values_map.get(c.id, {})
        row = [
            c.name,
            c.customer_no,
            c.credit_code or "",
            c.type or "",
            c.industry or "",
            c.region or "",
            c.level or "",
            c.status or "",
            c.owner_name or (c.owner.real_name if c.owner else ""),
            c.address or "",
            c.remark or "",
        ]
        row += [custom.get(f.field_key, "") for f in fields]
        rows.append(row)
    return build_xlsx("客户档案", headers, rows, widths=widths)


def customer_template_xlsx(fields=()):
    """导入模板：表头与导入页一致，附一行示例与填写说明。"""
    headers = [h for h, _k, _r, _w in CUSTOMER_COLUMNS] + [f.label for f in fields]
    widths = [w for _h, _k, _r, w in CUSTOMER_COLUMNS] + [20 for _ in fields]
    sample = [
        "河北示例机械制造有限公司",
        "",  # 编号留空自动生成
        "91130400MA0XXXXXXX",
        "企业",
        "机械制造",
        "河北省 邯郸市 肥乡区",
        "B",
        "合作中",
        "张三",
        "河北省邯郸市肥乡区示例路 1 号",
        "示例行，导入前请删除",
    ] + ["示例值" for _ in fields]

    notes = [
        ("客户名称", "必填", "重复名称不阻止导入，但同一信用代码只能有一条档案。"),
        ("客户编号", "选填", "留空自动生成 KH-年份-序号；填了则必须全库唯一。"),
        ("统一社会信用代码", "选填", "18 位；已存在会拒绝该行，避免重复建档。"),
        ("客户类型", "选填", "企业 / 政府/事业单位 / 个人 / 其他；不在字典内会清空并在预览里提示。"),
        ("客户等级", "选填", "A / B / C；无法识别时按 B 处理。"),
        ("状态", "选填", "合作中 / 潜在客户 / 已终止；留空按「合作中」。"),
        ("负责人", "选填", "填系统里的姓名或登录账号；找不到会落到导入人身上并在预览里提示。"),
        ("地区", "选填", "可写「河北省 邯郸市 肥乡区」，也可以只写市或区县。"),
    ]
    if fields:
        notes.append(("（自定义列）", "按字段设置",
                      "自定义字段按各自定义校验：必填为空、日期格式错误、下拉值不在选项内都会拒绝该行。"))
    return build_xlsx("客户档案", headers, [sample], widths=widths, notes=notes)


def read_table(raw, filename=""):
    """把上传的 xlsx / csv 读成 (headers, rows)，rows 为「表头 → 文本」。

    空行跳过；表头里的空格与 BOM 先清掉，否则中文表头永远匹配不上。
    """
    name = (filename or "").lower()
    if name.endswith(".csv"):
        text = None
        for enc in ("utf-8-sig", "gbk", "utf-8"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValueError("文件编码无法识别，请另存为 UTF-8 或 GBK 的 CSV")
        reader = csv.reader(io.StringIO(text))
        table = [[_cell_text(v) for v in row] for row in reader]
    else:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        ws = wb.active
        table = [[_cell_text(v) for v in row] for row in ws.iter_rows(values_only=True)]
        wb.close()

    table = [row for row in table if any(cell for cell in row)]
    if not table:
        return [], []
    headers = [str(h or "").replace("\ufeff", "").strip() for h in table[0]]
    rows = []
    for raw_row in table[1:]:
        item = {}
        for idx, header in enumerate(headers):
            if not header:
                continue
            item[header] = raw_row[idx] if idx < len(raw_row) else ""
        if any(v for v in item.values()):
            rows.append(item)
    return headers, rows
