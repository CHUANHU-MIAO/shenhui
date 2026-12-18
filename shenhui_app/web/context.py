"""模板上下文：全局注入的字典、配置、状态标签等。

从 app.py 的 context_processor 拆出（阶段 1）。规则类判断（如状态流转选项）
后续在阶段 3 集中到 domain 层，这里只做表现层映射。
"""
from datetime import date

from config import (
    MODULE_KEYS, MODULE_LABELS, ACTION_KEYS, ACTION_LABELS,
    DICT_CATEGORIES, CATEGORY_DEFAULT, CUSTOMER_TYPES,
    module_enabled,
)
from models import DictItem


def crm_role_of():
    """CRM 业务身份，供导航按角色显隐（不用于授权判定）。"""
    from utils.customer_scope import role_of
    from flask_login import current_user
    return role_of(current_user)


def nav_group_for_request(path, tab=""):
    """当前请求归属的唯一左侧一级导航组（手风琴只展开它）。

    以前在模板里用多个互相重叠的 startswith 条件拼状态：/crm/recycle 同时命中
    业务管理 /crm/* 和待办中心，/workbench?tab=todo 又漏在待办之外，于是同一
    套手风琴在不同入口表现不同。这里用显式有序规则作为唯一归属来源：
    返回 home / biz / todo / data / settings 或空字符串（独立顶级入口不展开分组）。
    """
    path = path or ""
    tab = (tab or "").strip()
    if path == "/workbench":
        if tab in ("approvals", "todo"):
            return "todo"
        return "home"
    if path.startswith("/workbench"):
        return "home"
    if path.startswith("/crm/assistant"):
        return ""  # 智能助手是独立顶级入口，不属于业务管理折叠组
    if path.startswith("/crm/"):
        # 待办中心下的审批/回收/释放/移交页面也在 /crm/ 命名空间，先于 biz 判定
        if (path.startswith("/crm/recycle")
                or path.startswith("/crm/claims")
                or path.startswith("/crm/release-requests")
                or path.startswith("/crm/transfer-requests")):
            return "todo"
        return "biz"
    if (path.startswith("/customers/fields")
            or path.startswith("/suppliers/fields")
            or path.startswith("/samples/fields")):
        return "settings"
    if (path.startswith("/samples")
            or path.startswith("/archives/library")
            or path.startswith("/customers/maintenance")):
        return "biz"
    if (path.startswith("/admin/departments")
            or path.startswith("/admin/handover")
            or path.startswith("/admin/dept-leaders")):
        return "data"
    if path.startswith("/admin") or path.startswith("/settings") \
            or path.startswith("/change-password"):
        return "settings"
    if (path.startswith("/customers")
            or path.startswith("/suppliers")
            or path.startswith("/employees")
            or path.startswith("/archives")):
        return "data"
    return ""


STATUS_LABELS = {
    "pending": "待签署", "active": "履行中",
    "archived": "已归档", "terminated": "已终止",
}

# 静态资源版本清单：改完某个文件后 bump 对应条目，模板引用自动带上 ?v=。
# 静态资源走 7 天强缓存（见 web/perf.py 与 SEND_FILE_MAX_AGE_DEFAULT），
# 没有版本号的引用在浏览器里会一直用旧文件，样式改了也不生效。
STATIC_VERSIONS = {
    "css/theme.css": "20261217d",
    "css/responsive.css": "20261214a",
    "js/searchable-select.js": "20261201e",
    "js/region-picker.js": "20261218a",
    "js/product-category-picker.js": "20261218a",
    "js/async-ui.js": "20261217b",
    "js/admin-cards.js": "20261210a",
    "js/command-palette.js": "20261201b",
    "js/echarts.min.js": "5.6.0",
    "js/china.json": "20261208a",
    "js/world.json": "20261217a",
    "js/crm-map.js": "20261218a",
    "js/archive-permissions.js": "20261217a",
}


def asset_url(filename):
    """静态资源 URL：统一带上 ?v= 版本号，供强缓存下手动失效。"""
    from flask import url_for

    version = STATIC_VERSIONS.get(filename)
    if version:
        return url_for("static", filename=filename, v=version)
    return url_for("static", filename=filename)


def _brand_names():
    """单位/系统名称：每个请求只查一次；读不到时回落默认文案。"""
    from flask import g

    if not hasattr(g, "_brand_names"):
        try:
            from models import get_setting
            g._brand_names = (
                (get_setting("unit_name", "") or "").strip() or "申辉精化",
                (get_setting("system_name", "") or "").strip() or "综合业务管理平台",
            )
        except Exception:
            g._brand_names = ("申辉精化", "综合业务管理平台")
    return g._brand_names


def inject_common():
    from flask import current_app

    unit_name, system_name = _brand_names()

    def previewable(filename):
        ext = (filename or "").rsplit(".", 1)[-1].lower()
        return ext in {"pdf", "jpg", "jpeg", "png", "gif", "bmp", "txt"}

    def dict_options(category):
        """从数据库实时读取启用的字典项，返回 [(value, label), ...]。"""
        try:
            rows = DictItem.query.filter_by(category=category, status="启用").order_by(
                DictItem.sort, DictItem.id
            ).all()
        except Exception:
            return []
        return [(r.value, r.label) for r in rows]

    return {
        "previewable": previewable,
        "dict_options": dict_options,
        "asset_url": asset_url,
        "unit_name": unit_name,
        "system_name": system_name,
        # 模板里用它隐藏交付时关掉的入口（含不在权限矩阵里的 file_library / assistant）
        "module_enabled": module_enabled,
        "crm_role_of": crm_role_of,
        "MODULE_KEYS": MODULE_KEYS,
        "MODULE_LABELS": MODULE_LABELS,
        "ACTION_KEYS": ACTION_KEYS,
        "ACTION_LABELS": ACTION_LABELS,
        "DICT_CATEGORIES": DICT_CATEGORIES,
        "CATEGORY_DEFAULT": CATEGORY_DEFAULT,
        "CUSTOMER_TYPES": CUSTOMER_TYPES,
        "STATUS_LABELS": STATUS_LABELS,
        "today": date.today(),
        "nav_group_for_request": nav_group_for_request,
    }
