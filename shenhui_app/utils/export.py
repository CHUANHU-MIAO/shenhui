"""Excel 导出：openpyxl，表头与页面台账一致。"""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from utils.dateutil_cn import fmt_date
from models import Attachment

HEADERS = [
    "编号", "合同名称", "对方单位", "类型", "金额（元）", "签订日",
    "到期日", "状态", "地区", "责任人", "扫描件", "备注",
]
WIDTHS = [18, 38, 30, 10, 16, 13, 13, 12, 12, 10, 10, 30]


def export_contracts_xlsx(contracts, fields=None, values_map=None):
    """导出台账。fields/values_map 是启用的自定义字段及其取值，追加在备注之后。"""
    fields = list(fields or [])
    values_map = values_map or {}
    wb = Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(HEADERS + [f.label for f in fields])
    head_fill = PatternFill("solid", fgColor="101B3A")
    for cell in ws[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for c in contracts:
        row = [
            c.contract_no,
            c.name,
            c.party_name,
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
        ]
        if fields:
            values = values_map.get(c.id, {})
            row += [values.get(f.field_key, "") for f in fields]
        ws.append(row)

    for idx, width in enumerate(WIDTHS + [16] * len(fields), start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


def export_business_report(overview, contracts, receivables, expiries, today_str):
    """M5 经营报告：一个 Excel 多 sheet（概览/合同/应收账款/时效），一键导出给领导看。"""
    from openpyxl.styles import Font as _Font

    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="101B3A")

    def style_head(ws):
        for cell in ws[1]:
            cell.font = _Font(color="FFFFFF", bold=True)
            cell.fill = head_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.freeze_panes = "A2"

    # 概览
    ws = wb.active
    ws.title = "经营概览"
    ws.append(["指标", "数值", "统计日期"])
    for key, value in overview.items():
        ws.append([key, value, today_str])
    style_head(ws)
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 20
    ws.column_dimensions["C"].width = 16

    # 合同
    ws = wb.create_sheet("合同台账")
    ws.append(HEADERS)
    for c in contracts:
        ws.append([
            c.contract_no, c.name, c.party_name, c.type or "", c.amount or 0,
            fmt_date(c.sign_date), fmt_date(c.end_date), c.display_status,
            c.region or "", c.owner_name or "", "", c.remark or "",
        ])
    style_head(ws)
    for col, width in zip("ABCDEFGHIJKL", [18, 38, 30, 10, 16, 13, 13, 12, 12, 10, 10, 30]):
        ws.column_dimensions[col].width = width

    # 应收账款
    ws = wb.create_sheet("应收账款")
    ws.append(["合同编号", "合同名称", "合同额", "已收款", "应收余额", "账龄天数", "账龄分桶"])
    for r in receivables:
        ws.append([
            r["contract"].contract_no, r["contract"].name, r["contract"].amount or 0,
            r["received"], r["balance"],
            r["aging_days"] if r["aging_days"] is not None else "",
            r["bucket"],
        ])
    style_head(ws)
    for col, width in zip("ABCDEFG", [18, 38, 16, 16, 16, 12, 14]):
        ws.column_dimensions[col].width = width

    # 时效文件
    ws = wb.create_sheet("时效文件")
    ws.append(["编号", "名称", "类别", "发证机构", "有效期至", "状态", "责任人"])
    for e in expiries:
        ws.append([
            e.item_no, e.name, e.category, e.issuer or "", fmt_date(e.expiry_date),
            e.status, e.owner_name or (e.owner.real_name if e.owner else ""),
        ])
    style_head(ws)
    for col, width in zip("ABCDEFG", [14, 34, 16, 28, 14, 12, 12]):
        ws.column_dimensions[col].width = width

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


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
