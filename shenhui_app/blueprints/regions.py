"""地区检索接口：给表单的地区输入框做候选提示。

不属于对外的 /api/v1（那是给客户做数据对接的只读接口），
这里只服务本系统页面，走登录态，不单独计权限——地区字段被合同、客户、供应商共用，
绑到任何一个模块的权限上都会让另外两个模块的页面失去提示。
"""
from flask import Blueprint, jsonify, request
from flask_login import login_required

from services import country_service, region_service

bp = Blueprint("regions", __name__)


@bp.route("/regions/search")
@login_required
def search_region():
    keyword = (request.args.get("q") or "").strip()
    country = (request.args.get("country") or "").strip()
    try:
        limit = int(request.args.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 50))
    if country and not country_service.is_china(country):
        return jsonify({"data": country_service.search_regions(
            country, keyword, limit)})
    return jsonify({"data": region_service.search(keyword, limit)})


@bp.route("/regions/countries/search")
@login_required
def search_countries():
    """国别搜索：支持中文短名、英文名、中文别名与 ISO2 代码。"""
    keyword = (request.args.get("q") or "").strip()
    try:
        limit = int(request.args.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 50))
    return jsonify({"data": country_service.search_countries(keyword, limit)})
