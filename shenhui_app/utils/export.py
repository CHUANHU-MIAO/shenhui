"""Excel 导出：openpyxl，表头与页面台账一致。"""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from utils.dateutil_cn import fmt_date
from models import Attachment

FOLLOWUP_HEADERS = [
    "跟进日期", "方式", "跟进内容", "下次跟进日", "记录人", "附件", "录入时间",
]


def export_followups_xlsx(customer, followups):
    """客户跟进记录导出：一客户一文件，列与详情页时间轴一致。"""
    from datetime import datetime as _dt

    wb = Workbook()
    ws = wb.active
    ws.title = "跟进记录"
    ws.append(FOLLOWUP_HEADERS)
    head_fill = PatternFill("solid", fgColor="101B3A")
    for cell in ws[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for f in followups:
        count = Attachment.query.filter_by(
            biz_type="followup", biz_id=f.id, status="active"
        ).count()
        ws.append([
            fmt_date(f.follow_date),
            f.way or "",
            (f.content or "").replace("\r", " "),
            fmt_date(f.next_date),
            f.owner_name or (f.owner.real_name if getattr(f, "owner", None) else ""),
            f"{count} 个" if count else "无附件",
            f.created_at.strftime("%Y-%m-%d %H:%M") if f.created_at else "",
        ])
    for col, width in zip("ABCDEFG", [13, 10, 62, 13, 10, 10, 18]):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream
