"""金方砖综合业务管理平台 · 应用入口。

启动：python app.py            （waitress，8 线程）
初始化：python app.py init-db
提醒：  python -m jobs.reminder_job
备份：  python -m jobs.backup_job
"""
import os
import socket
import sys
import threading
import time
from datetime import date

import click
from flask import Flask, render_template

from config import Config, ensure_dirs, MODULE_KEYS, MODULE_LABELS, ACTION_KEYS, ACTION_LABELS
from config import DICT_CATEGORIES, CATEGORY_DEFAULT, CONTRACT_TYPES, CUSTOMER_TYPES, SUPER_ADMIN
from extensions import db, login_manager, csrf
from models import (
    User, Role, Dept, Permission, DictItem, Setting, set_setting, LEVEL_LABELS,
)


def create_app(config_class=Config):
    ensure_dirs()
    app = Flask(__name__)
    app.config.from_object(config_class)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    from blueprints.auth import bp as auth_bp
    from blueprints.dashboard import bp as dashboard_bp
    from blueprints.contracts import bp as contracts_bp
    from blueprints.expiry import bp as expiry_bp
    from blueprints.customers import bp as customers_bp
    from blueprints.admin import bp as admin_bp
    from blueprints.settings import bp as settings_bp
    from blueprints.lab import bp as lab_bp

    for bp in (
        auth_bp, dashboard_bp, contracts_bp, expiry_bp,
        customers_bp, admin_bp, settings_bp, lab_bp,
    ):
        app.register_blueprint(bp)

    @app.context_processor
    def inject_common():
        from flask import current_app

        def _lab_features():
            from blueprints.lab import FEATURES
            return FEATURES

        def contract_status_options(current):
            allowed = {
                "pending": ["active", "terminated"],
                "active": ["archived", "terminated"],
            }.get(current, [])
            labels = {
                "active": "履行中", "archived": "已归档", "terminated": "已终止",
            }
            return [(s, labels[s]) for s in allowed]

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
            "demo_mode": bool(current_app.config.get("DEMO_MODE")),
            "contract_status_options": contract_status_options,
            "previewable": previewable,
            "dict_options": dict_options,
            "LAB_FEATURES": _lab_features(),
            "MODULE_KEYS": MODULE_KEYS,
            "MODULE_LABELS": MODULE_LABELS,
            "ACTION_KEYS": ACTION_KEYS,
            "ACTION_LABELS": ACTION_LABELS,
            "DICT_CATEGORIES": DICT_CATEGORIES,
            "CATEGORY_DEFAULT": CATEGORY_DEFAULT,
            "CONTRACT_TYPES": CONTRACT_TYPES,
            "CUSTOMER_TYPES": CUSTOMER_TYPES,
            "LEVEL_LABELS": LEVEL_LABELS,
            "STATUS_LABELS": {
                "pending": "待签署", "active": "履行中",
                "archived": "已归档", "terminated": "已终止",
            },
            "today": date.today(),
        }

    @app.route("/sh/saved")
    def sh_saved():
        """抽屉内表单保存成功后：通知父窗口关闭抽屉并跳转。"""
        from flask import request as _req
        import json as _json

        nxt = _req.args.get("next", "/")
        payload = _json.dumps({"sh": "done", "url": nxt}, ensure_ascii=False)
        return (
            '<!doctype html><html><head><meta charset="utf-8"></head>'
            '<body style="background:#F4F6FA;margin:0;font-family:system-ui,sans-serif">'
            '<script>parent.postMessage(' + payload + ', location.origin);</script>'
            '<p style="color:#4C5A72;text-align:center;padding:44px 16px;font-size:14px">已保存，正在返回…</p>'
            '</body></html>'
        )

    @app.after_request
    def embed_redirect(resp):
        """抽屉内的表单提交成功是 302 跳转，这里改成跳到 /sh/saved 通知父窗口。

        注意：先判断状态码再读取 request.form。413（上传超限）等情况下解析表单
        会再次抛异常，把 413 变成 500。
        """
        from flask import request, url_for

        if resp.status_code not in (301, 302, 303):
            return resp
        try:
            is_embed = bool(request.form.get("embed"))
        except Exception:
            is_embed = False
        if is_embed:
            loc = resp.headers.get("Location", "")
            if loc.startswith("/"):
                resp.headers["Location"] = url_for("sh_saved", next=loc)
        return resp

    @app.before_request
    def auto_login_demo():
        """免登录演示：打开链接直接进工作台，不再停在登录页。

        只在 NO_LOGIN 打开时生效（演示副本由 demo_launcher.py 打开），
        统一以 admin 身份进入，便于展示全部菜单与权限矩阵。
        """
        if not app.config.get("NO_LOGIN"):
            return None
        # 演示副本（DEMO_MODE）支持退出与切换账号，自动登录统一交给 demo_launcher 的拦截层
        if app.config.get("DEMO_MODE"):
            return None
        from flask import session
        from flask_login import current_user, login_user

        if current_user.is_authenticated:
            return None
        user = User.query.filter_by(username="admin").first()
        if user is None or user.status != "启用":
            return None
        login_user(user)
        session.permanent = True
        return None

    @app.before_request
    def force_password_change():
        from flask import current_app, redirect, request, url_for
        from flask_login import current_user

        if not current_user.is_authenticated:
            return None
        if not getattr(current_user, "must_change_password", False):
            return None
        allowed = {
            "auth.change_password",
            "auth.logout",
            "static",
        }
        if request.endpoint in allowed:
            return None
        return redirect(url_for("auth.change_password"))

    @app.errorhandler(401)
    def err_401(_e):
        return render_template("error.html", code=401, message="请先登录"), 401

    @app.errorhandler(403)
    def err_403(_e):
        return render_template("error.html", code=403, message="当前账号无权访问该模块"), 403

    @app.errorhandler(404)
    def err_404(_e):
        return render_template("error.html", code=404, message="页面不存在"), 404

    @app.errorhandler(413)
    def err_413(_e):
        return render_template(
            "error.html", code=413,
            message="上传文件总体积超过上限，请减少文件数量或单个文件大小后重试",
        ), 413

    @app.errorhandler(500)
    def err_500(_e):
        return render_template("error.html", code=500, message="服务异常，请查看操作日志"), 500

    @app.cli.command("init-db")
    def init_db_command():
        init_db()
        click.echo("数据库初始化完成")

    @app.cli.command("remind")
    def remind_command():
        from jobs.reminder_job import run
        result = run()
        click.echo(str(result))

    @app.cli.command("backup")
    def backup_command():
        from jobs.backup_job import run
        result = run()
        click.echo(str(result))

    return app


def migrate_columns():
    """轻量迁移：老库缺列时补列，不重建表、不丢数据。"""
    from sqlalchemy import text

    wanted = {
        "users": {"must_change_password": "BOOLEAN DEFAULT 0"},
        "attachments": {"uploader_name": "VARCHAR(64)"},
        "customers": {"owner_name": "VARCHAR(64)"},
        "customer_followups": {"owner_name": "VARCHAR(64)"},
        "contracts": {"owner_name": "VARCHAR(64)", "extra_info": "TEXT"},
        "contract_status_logs": {"operator_name": "VARCHAR(64)"},
        "expiry_items": {"owner_name": "VARCHAR(64)", "apply_note": "TEXT"},
    }
    changed = False
    for table, cols_wanted in wanted.items():
        existing = {
            r[1] for r in db.session.execute(
                text(f"PRAGMA table_info({table})")
            ).fetchall()
        }
        for col, ddl in cols_wanted.items():
            if col not in existing:
                db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                changed = True
    if changed:
        db.session.commit()

    # 权限表从"角色维度"迁移到"部门维度"：重建表，旧的角色权限语义作废
    cols = {
        r[1] for r in db.session.execute(text("PRAGMA table_info(permissions)")).fetchall()
    }
    if "dept_id" not in cols:
        db.session.execute(text("""
            CREATE TABLE permissions_new (
                id INTEGER PRIMARY KEY,
                dept_id INTEGER,
                role_id INTEGER,
                module VARCHAR(32) NOT NULL,
                action VARCHAR(16) NOT NULL,
                allowed BOOLEAN DEFAULT 0,
                CONSTRAINT uq_dept_module_action UNIQUE (dept_id, module, action)
            )
        """))
        db.session.execute(text("DROP TABLE permissions"))
        db.session.execute(text("ALTER TABLE permissions_new RENAME TO permissions"))
        db.session.commit()

    # 跨部门授权功能已移除：删除历史 grants 表（确认无业务数据）
    tables = {
        r[0] for r in db.session.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        ).fetchall()
    }
    if "grants" in tables:
        db.session.execute(text("DROP TABLE grants"))
        db.session.commit()

    # 回填姓名快照：老记录只有 id 时，按当前用户姓名补齐
    from models import User

    users = {u.id: u.real_name for u in User.query.all()}
    pairs = [
        ("attachments", "uploader_id", "uploader_name"),
        ("customers", "owner_id", "owner_name"),
        ("customer_followups", "owner_id", "owner_name"),
        ("contracts", "owner_id", "owner_name"),
        ("contract_status_logs", "operator_id", "operator_name"),
        ("expiry_items", "owner_id", "owner_name"),
    ]
    filled = False
    for table, id_col, name_col in pairs:
        rows = db.session.execute(
            text(f"SELECT rowid, {id_col} FROM {table} WHERE {name_col} IS NULL AND {id_col} IS NOT NULL")
        ).fetchall()
        for rowid, uid in rows:
            if uid in users:
                db.session.execute(
                    text(f"UPDATE {table} SET {name_col} = :nm WHERE rowid = :rid"),
                    {"nm": users[uid], "rid": rowid},
                )
                filled = True
    if filled:
        db.session.commit()


def seed_department_permissions(dept_id=None, defaults=None):
    """为部门生成权限矩阵行（已存在则不覆盖）。defaults 可指定各模块允许的动作。"""
    from models import Dept

    depts = [db.session.get(Dept, dept_id)] if dept_id else Dept.query.all()
    defaults = defaults or {}
    added = 0
    for dept in depts:
        if dept is None:
            continue
        for module in MODULE_KEYS:
            for action in ACTION_KEYS:
                if Permission.query.filter_by(
                    dept_id=dept.id, module=module, action=action
                ).first() is not None:
                    continue
                allowed = defaults.get(module, {}).get(action, True)
                db.session.add(
                    Permission(
                        dept_id=dept.id, module=module, action=action, allowed=allowed
                    )
                )
                added += 1
    return added


def init_db():
    """建表 + 初始化部门/角色/账号/权限/设置，并生成 schema.sql。"""
    ensure_dirs()
    db.create_all()
    migrate_columns()

    dept_names = ["综合部", "生产部", "技术部", "工程部"]
    for i, name in enumerate(dept_names, 1):
        if not Dept.query.filter_by(name=name).first():
            db.session.add(Dept(name=name, sort=i))

    role_matrix = {
        SUPER_ADMIN: "全部模块全部权限",
        "部门管理员": "本部门合同/时效/客户读写 + 本部门账号管理",
        "合同经办": "合同读写，时效与客户只读",
        "普通成员": "三模块只读",
        "只读访客": "三模块只读",
    }
    for name, remark in role_matrix.items():
        if not Role.query.filter_by(name=name).first():
            db.session.add(Role(name=name, remark=remark))
    db.session.flush()

    # 字典默认项：只补不存在的，不覆盖企业已经改过的显示名/排序/状态
    from config import DICT_DEFAULTS

    for category, values in DICT_DEFAULTS.items():
        for i, value in enumerate(values, 1):
            if not DictItem.query.filter_by(category=category, value=value).first():
                db.session.add(
                    DictItem(category=category, label=value, value=value, sort=i)
                )

    # 合同类型收口为「销售合同 / 采购合同」两项：停用其余历史项（不删除，历史合同仍按文本显示）
    _ct_allowed = set(DICT_DEFAULTS.get("contract_type", []))
    for it in DictItem.query.filter_by(category="contract_type").all():
        if it.value not in _ct_allowed:
            it.status = "停用"
        else:
            it.status = "启用"

    admin = User.query.filter_by(username="admin").first()
    if admin is None:
        admin = User(
            username="admin",
            real_name="系统管理员",
            role_id=Role.query.filter_by(name=SUPER_ADMIN).first().id,
            dept_id=Dept.query.filter_by(name="综合部").first().id,
            email="",
        )
        admin.set_password("123456")
        admin.must_change_password = True
        db.session.add(admin)
    db.session.flush()

    # 清理已下线模块/动作的历史权限记录（旧库从 8 模块 3 动作裁剪而来）
    Permission.query.filter(
        ~Permission.module.in_(MODULE_KEYS) | ~Permission.action.in_(ACTION_KEYS)
    ).delete(synchronize_session=False)

    # 权限按部门授权：每个部门默认四个模块全部 view/edit，超管可逐格调整
    seed_department_permissions()

    defaults = {
        "unit_name": "金方砖",
        "system_name": "综合业务管理平台",
        "remind_w1": "10",
        "remind_w2": "3",
        "remind_at": "09:00",
        "backup_at": "02:00",
        "attachment_max_mb": "20",
        "smtp_host": "",
        "smtp_port": "25",
        "smtp_user": "",
        "smtp_password": "",
        "smtp_use_tls": "0",
        "mail_mode": "owner",
        "remind_enabled": "1",
        "last_backup_at": "",
        "backup_mirror": "",
        # AI 识别：DeepSeek OCR 取文字 → 对话模型归纳字段
        "ai_enabled": "0",
        "ai_base_url": "https://api.deepseek.com/v1",
        "ai_api_key": "",
        "ai_model": "deepseek-chat",
        "ai_timeout": "120",
        "ai_max_pages": "5",
        "ai_ocr_purpose": "text_recognition",
    }
    for key, value in defaults.items():
        if db.session.get(Setting, key) is None:
            set_setting(key, value)

    db.session.commit()

    # 导出建表脚本，作为交付物之一（与 ORM 完全一致）
    from sqlalchemy import text

    sql_path = os.path.join(os.path.dirname(__file__), "sql", "schema.sql")
    os.makedirs(os.path.dirname(sql_path), exist_ok=True)
    lines = [
        "-- 金方砖综合业务管理平台 · SQLite 建表脚本（由 models.py 自动生成）",
        "-- 初始化时执行：python app.py init-db（会自动建表并写入本文件）",
        "",
    ]
    with app_context():
        rows = db.session.execute(
            text("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL "
                 "AND name NOT LIKE 'sqlite_%' ORDER BY type DESC, name")
        ).fetchall()
        for _type, name, sql in rows:
            lines.append(f"-- {_type}: {name}")
            lines.append(sql + ";")
            lines.append("")
    with open(sql_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def app_context():
    return create_app().app_context()


def lan_addresses():
    """获取本机所有非回环 IPv4，用于生成局域网访问地址。"""
    found = set()
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                found.add(ip)
    except OSError:
        pass
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        ip = probe.getsockname()[0]
        if not ip.startswith("127.") and not ip.startswith("169.254."):
            found.add(ip)
    except OSError:
        pass
    finally:
        probe.close()
    return sorted(found)


def print_banner(port, engine):
    line = "=" * 62
    print("\n" + line)
    print("  金方砖综合业务管理平台  已启动")
    print("-" * 62)
    print(f"  本机访问：    http://127.0.0.1:{port}")
    for ip in lan_addresses():
        print(f"  局域网访问：  http://{ip}:{port}")
    if not lan_addresses():
        print("  局域网访问：  未检测到内网 IP，请检查网络连接")
    print("-" * 62)
    print(f"  运行引擎：    {engine}")
    print("  停止服务：    按 Ctrl + C")
    print("  局域网访问需放行防火墙端口，且访问者在同一内网")
    print(line + "\n", flush=True)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(__file__))
    application = create_app()

    if len(sys.argv) > 1 and sys.argv[1] == "init-db":
        with application.app_context():
            init_db()
        print("数据库初始化完成")
    else:
        host = os.environ.get("SHENHUI_HOST", "0.0.0.0")
        port = int(os.environ.get("SHENHUI_PORT", "8000"))
        server = os.environ.get("SHENHUI_SERVER", "auto").lower()

        if server == "flask":
            print_banner(port, "Flask 内置服务器（兼容模式）")
            application.run(host=host, port=port, threaded=True, use_reloader=False)
        else:
            # 默认 auto：后台启动 waitress，确认端口真正监听后才输出访问地址；
            # 若触发器被本机网络策略拦截，自动回退到 Flask 内置服务器。
            from waitress import serve

            state = {}

            def _waitress_worker():
                try:
                    serve(application, host=host, port=port, threads=8)
                except Exception as exc:  # noqa: BLE001
                    state["error"] = exc

            worker = threading.Thread(target=_waitress_worker, daemon=True)
            worker.start()

            ready = False
            deadline = time.time() + 8
            while time.time() < deadline:
                if "error" in state:
                    break
                probe = socket.socket()
                probe.settimeout(0.3)
                try:
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        ready = True
                finally:
                    probe.close()
                if ready:
                    break
                time.sleep(0.2)

            if ready:
                print_banner(port, "waitress · 8 线程")
                worker.join()
            else:
                exc = state.get("error")
                hint = f"{type(exc).__name__}: {exc}" if exc else "启动超时"
                print(f"[提示] waitress 未能监听端口（{hint}），已自动切换兼容模式。")
                print_banner(port, "Flask 内置服务器（兼容模式）")
                application.run(host=host, port=port, threaded=True, use_reloader=False)
