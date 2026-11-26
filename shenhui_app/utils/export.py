"""Excel 导出：openpyxl，表头与页面台账一致。"""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from utils.dateutil_cn import fmt_date
from models import Attachment

HEADERS = [
    "编号", "合同名称", "对方单位", "类型", "金额（元）", "签订日",
    "到期日", "状态", "地区", "责任人", "扫描件", "备注",
]


def export_contracts_xlsx(contracts):
    wb = Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(HEADERS)
    head_fill = PatternFill("solid", fgColor="101B3A")
    for cell in ws[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for c in contracts:
        ws.append([
            c.contract_no,
            c.name,
            c.counterparty or (c.customer.name if c.customer else ""),
            c.type or "",
            c.amount or 0,
            fmt_date(c.sign_date),
            fmt_date(c.end_date),
            c.display_status,
            c.region or "",
            c.owner_name or (c.owner.real_name if c.owner else ""),
            "已上传" if Attachment.query.filter_by(
                biz_type="contract", biz_id=c.id, status="active"
            ).first() else "无附件",
            c.remark or "",
        ])
    for col, width in zip("ABCDEFGHIJKL", [18, 38, 30, 10, 16, 13, 13, 12, 12, 10, 10, 30]):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream
