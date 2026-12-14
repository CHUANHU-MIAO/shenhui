"""工作台表现层：取看板服务结果渲染。聚合逻辑在 services/dashboard_service.py。"""
from datetime import date

from flask import Blueprint, redirect, render_template, send_file, url_for
from flask_login import current_user, login_required

from config import module_enabled
from decorators import module_permission
from services import dashboard_service as svc
from services import receivable_service as rs
from models import Contract, ExpiryItem
from utils.scope import apply_scope
from utils.export import export_business_report
from utils.audit import write_log
from extensions import db

bp = Blueprint("dashboard", __name__)


@bp.route("/")
@login_required
def index():
    # 交付裁剪：合同与时效同时关闭时，经营概览只剩空卡片（合同数、时效预警恒为 0），
    # 且它把客户待办当通用待办列出，对无客户权限的部门（财务/技术）是空页面。
    # 统一回工作台；加购合同/时效后本页自动恢复，源码与数据不动（AGENTS §3.2）。
    if not (module_enabled("contract") or module_enabled("expiry")):
        return redirect(url_for("workbench.index"))
    return render_template("dashboard.html", **svc.build_dashboard())


@bp.route("/dashboard/export-report")
@login_required
@module_permission("contract", "view")
def export_report():
    """M5 一键导出经营报告（Excel，多 sheet）。"""
    today = date.today()
    data = svc.build_dashboard()
    overview = {
        "合同总数": data["total_contracts"],
        "时效文件数": data["total_expiry"],
        "客户数": data["total_customers"],
        "本月新增合同": data["month_contracts"],
        "本月新增客户": data["month_customers"],
        "待办事项": len(data["todos"]),
        "应收账款汇总": str(rs.aging_summary()),
    }
    contracts = apply_scope(
        Contract.query, Contract
    ).order_by(Contract.end_date.asc()).limit(500).all()
    receivables = rs.list_receivables()
    expiries = apply_scope(
        ExpiryItem.query.filter(ExpiryItem.status != "已作废"), ExpiryItem
    ).order_by(ExpiryItem.expiry_date.asc()).limit(500).all()

    stream = export_business_report(overview, contracts, receivables, expiries, str(today))
    write_log("导出报告", "经营看板", None, "一键导出经营报告 Excel",
              operator=current_user.real_name or current_user.username, ip="本机")
    db.session.commit()
    return send_file(
        stream, as_attachment=True,
        download_name=f"经营报告_{today.strftime('%Y%m%d')}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
