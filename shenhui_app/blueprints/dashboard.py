"""工作台表现层：取看板服务结果渲染。聚合逻辑在 services/dashboard_service.py。"""
from flask import Blueprint, render_template
from flask_login import login_required

from services import dashboard_service as svc

bp = Blueprint("dashboard", __name__)


@bp.route("/")
@login_required
def index():
    return render_template("dashboard.html", **svc.build_dashboard())
