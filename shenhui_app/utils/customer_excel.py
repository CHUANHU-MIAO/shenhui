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


# ---------------------------------------------------------------------------
# 客户档案「导出字段白名单」（V1.3 表 2-2 / F1-6 / Q-export）
#
# 与导入模板（`CUSTOMER_COLUMNS`）**刻意分开**：导入列集合由查重的字段口径决定，
# 导出列集合由「最小披露」决定，两者的变更原因不同，共用一个列表会让改一边就动
# 另一边。白名单是**配置项**（设置 → 客户维护设置 → 导出字段白名单），
# 页面里不写死任何字段名（AGENTS §2.7）。
#
# Q-export 建议默认 12 列，且**默认排除联系人手机与税号**：
#   * 默认 12 列见 `DEFAULT_EXPORT_FIELD_KEYS`；
#   * `EXPORT_SENSITIVE_FIELDS` 为表 2-2 点名的敏感字段，默认关闭、设置页有警示。
# ---------------------------------------------------------------------------

# 导出字段目录：(表头, 字段键, 列宽)。顺序即导出列顺序。
EXPORT_COLUMNS = [
    ("客户名称", "name", 34),
    ("客户编号", "customer_no", 16),
    ("客户类型", "type", 12),
    ("所属行业", "industry", 16),
    ("地区", "region", 18),
    ("客户阶段", "stage", 10),
    ("客户等级", "level", 10),
    ("状态", "status", 12),
    ("负责人", "owner_name", 12),
    ("主联系人", "contact_name", 14),
    ("地址", "address", 30),
    ("备注", "remark", 30),
    # ---- 以下三项默认关闭（Q-export：默认排除联系人手机与税号）----
    ("地区编码", "region_code", 14),
    ("统一社会信用代码", "tax_no", 22),
    ("联系人手机", "contact_phone", 16),
]

EXPORT_FIELD_KEYS = tuple(key for _h, key, _w in EXPORT_COLUMNS)
EXPORT_HEADER_BY_KEY = {key: header for header, key, _w in EXPORT_COLUMNS}

# 表 2-2「手机号等敏感字段按角色脱敏」：默认不进导出，勾选需管理员显式确认
EXPORT_SENSITIVE_FIELDS = ("tax_no", "contact_phone")

# 默认 12 列：Q-export 建议值；不含税号、联系人手机，也不含默认关闭的地区编码
DEFAULT_EXPORT_FIELD_KEYS = (
    "name", "customer_no", "type", "industry", "region", "stage",
    "level", "status", "owner_name", "contact_name", "address", "remark",
)

# 设置项键名（settings 表；空值 = 回落默认白名单）
EXPORT_FIELDS_SETTING = "crm_export_fields"


def export_field_keys() -> tuple:
    """当前生效的导出字段白名单（设置页可配）。

    规则：按目录顺序过滤非法/未知键；空值或全部非法 → 回落默认 12 列
    （不允许「一列都不导」这种无意义配置，也不允许未知键写进日志口径）。
    """
    from models import get_setting

    raw = str(get_setting(EXPORT_FIELDS_SETTING, "") or "")
    picked = {item.strip() for item in raw.split(",") if item.strip()}
    valid = tuple(key for key in EXPORT_FIELD_KEYS if key in picked)
    return valid or DEFAULT_EXPORT_FIELD_KEYS


def export_field_catalog() -> list:
    """设置页渲染用的字段目录（标签 / 是否敏感 / 是否默认勾选都来自同一份定义）。"""
    return [
        {
            "key": key,
            "header": header,
            "sensitive": key in EXPORT_SENSITIVE_FIELDS,
            "default_on": key in DEFAULT_EXPORT_FIELD_KEYS,
        }
        for header, key, _width in EXPORT_COLUMNS
    ]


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
    text = str(value).strip()
    # 复审"其他"项：Excel 公式注入防护——以 =/+/-/@ 开头的单元格文本
    # 前置单引号，Excel 按 CSV/复制打开时不执行公式
    if text[:1] in ("=", "+", "-", "@"):
        return "'" + text
    return text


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


def export_customers_xlsx(customers, fields=(), values_map=None, keys=None, contact_map=None):
    """导出客户档案：**字段白名单**内的固定列 + 当前启用的自定义字段列。

    ``keys`` 为当前生效的导出字段白名单（`export_field_keys()` 的返回值）；
    为 None 时用默认白名单。列顺序恒与 `EXPORT_COLUMNS` 的目录顺序一致，
    与管理员在设置页勾选的顺序无关（避免「改一次顺序变一次表头」）。
    自定义字段列不在白名单内：它们由「字段设置」单独启用，属显式配置。
    """
    values_map = values_map or {}
    contact_map = contact_map or {}
    keys = tuple(keys) if keys is not None else export_field_keys()
    columns = [item for item in EXPORT_COLUMNS if item[1] in keys]
    headers = [header for header, _key, _w in columns] + [f.label for f in fields]
    widths = [width for _header, _key, width in columns] + [20 for _ in fields]
    rows = []
    for c in customers:
        custom = values_map.get(c.id, {})
        contact = contact_map.get(c.id)
        row = [_export_cell(c, key, contact) for _header, key, _w in columns]
        row += [custom.get(f.field_key, "") for f in fields]
        rows.append(row)
    return build_xlsx("客户档案", headers, rows, widths=widths)


def _export_cell(customer, key, contact=None):
    """按字段键取值：导出与模板共用一份「字段 → 值」口径。"""
    if key == "tax_no":
        # 税号一律取新字段，旧库兼容回落到 credit_code（AGENTS §5.2）
        return customer.tax_no or customer.credit_code or ""
    if key == "owner_name":
        return customer.owner_name or (customer.owner.real_name if customer.owner else "")
    if key == "contact_name":
        return (contact.name if contact else "") or ""
    if key == "contact_phone":
        return (contact.phone if contact else "") or ""
    return getattr(customer, key, None) or ""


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
