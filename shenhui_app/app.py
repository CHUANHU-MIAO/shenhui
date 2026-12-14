"""申辉精化综合业务管理平台 · 应用入口（组装层）。

六层架构（阶段 1 起）：
    blueprints   表现层：路由只接参数、调服务、返响应
    services     应用服务层：编排完整用例
    domain       领域层：纯业务规则，不碰数据库/HTTP
    repositories 数据仓库层：封装数据存取
    models       数据层：ORM + 视图
横切：decorators/scope/audit/config/ai_ocr；web/context/errors 表现层公共件。

启动：python app.py            （waitress，8 线程）
初始化：python app.py init-db
备份：  python -m jobs.backup_job
"""
import os
import sys

import click
from flask import Flask, render_template

from config import Config, ensure_dirs, is_postgres, database_uri
from extensions import db, login_manager, csrf
from models import User


def create_app(config_class=Config):
    ensure_dirs()
    # 未显式配置 SHENHUI_DATABASE_URL 时，按当前 SHENHUI_DATA_DIR 动态解析库名：
    # 测试文件各自设了不同 DATA_DIR（runtime_*），需连各自独立的 PG 库才能互不污染；
    # Config 类属性在 import 时就固化了，必须在 create_app 时重算。
    # 显式配置了连接串（含生产）时，以配置为准，不受 DATA_DIR 影响。
    import os
    raw = os.environ.get("SHENHUI_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not raw.strip() and config_class is Config:
        Config.SQLALCHEMY_DATABASE_URI = database_uri()
    # 所有环境只允许 PostgreSQL，避免非目标方言悄悄进入运行路径。
    if not is_postgres(config_class.SQLALCHEMY_DATABASE_URI):
        raise RuntimeError(
            "本系统仅支持 PostgreSQL，请配置 PostgreSQL 连接串：\n"
            "  SHENHUI_DATABASE_URL=postgresql://用户:密码@127.0.0.1:5432/shenhui"
        )
    app = Flask(__name__)
    app.config.from_object(config_class)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        """回查账号状态与会话纪元：冻结/停用或纪元不符 → 会话立即失效（R6-1/D72）。

        仅靠登录时的状态判断不够——账号在**已登录期间**被停用/冻结后，旧 cookie
        仍会带着 ``_user_id`` 回来。这里每次请求都：
        1. 回查 ``status``：非「启用」（在职）一律拒绝加载 → 已登录会话立刻失效；
        2. 比对 ``session_epoch``：停用→恢复（或角色/授权复原）会自增纪元，旧会话
           的纪元落后即失效，避免"改回启用后旧 cookie 复活"。
        ``load_user`` 返回 None 时 Flask-Login 视为匿名，受保护路由被重定向到登录页。
        """
        from flask import has_request_context, session

        user = db.session.get(User, int(user_id))
        if user is None:
            return None
        if not user.can_login:
            return None
        if has_request_context():
            stored = session.get("_session_epoch")
            # 旧会话（本特性上线前签发、或测试直接注入的 _user_id）没有纪元标记：
            # 不做纪元比对，但仍受上面的 status 校验保护。
            if stored is not None and int(stored) != int(user.session_epoch or 0):
                return None
        return user

    # ---- 表现层：注册蓝图 ----
    from blueprints.auth import bp as auth_bp
    from blueprints.dashboard import bp as dashboard_bp
    from blueprints.contracts import bp as contracts_bp
    from blueprints.expiry import bp as expiry_bp
    from blueprints.customers import bp as customers_bp
    from blueprints.suppliers import bp as suppliers_bp
    from blueprints.admin import bp as admin_bp
    from blueprints.handover import bp as handover_bp
    from blueprints.settings import bp as settings_bp
    from blueprints.receivables import bp as receivables_bp
    from blueprints.assistant import bp as assistant_bp
    from blueprints.employees import bp as employees_bp
    from blueprints.file_library import bp as file_library_bp
    from blueprints.api import bp as api_bp
    from blueprints.regions import bp as regions_bp
    from blueprints.search import bp as search_bp
    from blueprints.custom_fields import bp as custom_fields_bp
    from blueprints.crm import bp as crm_bp
    # 公共客户池导出（D98）：仅 GM/SUPER，独立于私有客户导出
    from blueprints.crm_export import bp as crm_export_bp
    # 样品快递台账（V1.3 §11 / P0-8）：独立蓝图，权限挂在 customer 模块上，
    # 交付裁剪开关走 module_enabled('sample')（见 web/hooks.py::BLUEPRINT_MODULE）。
    from blueprints.samples import bp as samples_bp
    # 授权点下发（客户 2026-12-08 裁定 A1：由超管给其他参与人员授权）
    from blueprints.grants import bp as grants_bp
    # 客户表单即时查重（POST /api/customers/dup-check）：复用 utils.customer_duplicate，
    # 权限挂 customer.view，见 blueprints/dupcheck.py
    from blueprints.dupcheck import bp as dupcheck_bp
    # 通用附件端点（下载/预览/作废）：不随任何业务模块的交付开关关闭，见 D90
    from blueprints.attachments import bp as attachments_bp
    # 站内待办：只读当前登录人的 notification_logs，不挂模块权限/交付开关
    from blueprints.notifications import bp as notifications_bp
    # 今日工作台 / 审批中心：聚合待跟进、待审批、待处理、提醒，行内动作复用现有服务
    from blueprints.workbench import bp as workbench_bp
    from blueprints.archives import bp as archives_bp

    for bp in (
        auth_bp, dashboard_bp, contracts_bp, expiry_bp,
        customers_bp, suppliers_bp, admin_bp, settings_bp, receivables_bp, assistant_bp,
        employees_bp, file_library_bp, handover_bp, api_bp, regions_bp, search_bp,
        custom_fields_bp, crm_bp, crm_export_bp, samples_bp, grants_bp,
        attachments_bp, notifications_bp, workbench_bp, archives_bp, dupcheck_bp,
    ):
        app.register_blueprint(bp)

    # ---- 表现层公共件：上下文、错误页 ----
    from web.context import inject_common
    from web.errors import register_errors

    app.context_processor(inject_common)
    register_errors(app)

    # ---- 请求钩子：首登强制改密、抽屉跳转 ----
    from web.hooks import register_hooks
    register_hooks(app)

    # ---- 传输层优化：gzip + 静态资源强缓存 ----
    from web.perf import register_perf
    register_perf(app)

    # ---- CLI 命令 ----
    from cli.commands import register_commands
    register_commands(app)

    return app


# ---------------------------------------------------------------- 兼容导出
# 历史调用点：tests / blueprints/admin.py 从 app 导入这些名字。
from cli.db_init import (  # noqa: E402,F401
    app_context, init_db, migrate_columns, normalize_roles, seed_department_permissions,
)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(__file__))
    from server import main
    main()
