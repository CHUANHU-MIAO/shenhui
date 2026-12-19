"""数据库初始化与权限播种。

从 app.py 拆出（阶段 1）：这些是启动/维护期的一次性任务，与请求处理无关。
对外保留 app.py 的兼容导出：init_db / migrate_columns / seed_department_permissions / app_context。

V1.3 起职责收口（D2/D12/D14）：
- 表结构只由 Alembic 负责；本模块不再调用 ``db.create_all()``。
- ``init_db()`` 先调用共享的 ``migrations.versioning.prepare_database()``
  完成版本探测/迁移，然后只做幂等播种。
- ``init_db()`` 不再把建表脚本写回仓库（旧 D14）。
"""
import os

from config import (
    Config, ensure_dirs, MODULE_KEYS, ACTION_KEYS, DICT_DEFAULTS,
    SUPER_ADMIN, GENERAL_MANAGER, DEPT_MANAGER, STAFF, ROLE_SPECS, LEGACY_ROLES,
    DICT_CATEGORIES, LEGACY_REGION_DEFAULTS,
)
from extensions import db
from models import Dept, Role, Permission, DictItem, Setting, User, set_setting


def _columns(table):
    """取表的现有列名（SQLAlchemy Inspector）。"""
    from sqlalchemy import inspect

    inspector = inspect(db.engine)
    if not inspector.has_table(table):
        return set()
    return {col["name"] for col in inspector.get_columns(table)}


def _table_names():
    from sqlalchemy import inspect

    return set(inspect(db.engine).get_table_names())


def ensure_schema():
    """启动自检：把数据库迁移到 head，不做 ``create_all``。

    有 ``alembic_version`` 就校验并 ``upgrade head``；没有则按
    ``migrations.versioning`` 的 D12 二分支探测。结构无法判定时抛
    ``SchemaStateError``，由调用方拒绝启动（server.py）。
    """
    from migrations.versioning import prepare_database

    return prepare_database()


#: 历史数据搬运的操作日志动作名（割接前人工执行，一次 apply 留一条汇总）。
LEGACY_MIGRATE_ACTION = "历史数据搬运"

#: 姓名快照回填口径：表 / 外键列 / 冗余姓名列。
_NAME_SNAPSHOT_PAIRS = (
    ("attachments", "uploader_id", "uploader_name"),
    ("customers", "owner_id", "owner_name"),
    ("customer_followups", "owner_id", "owner_name"),
)


def migrate_columns(dry_run=True, drop_legacy_grants=False):
    """历史数据回填（兼容旧调用点，不再承担建表/补列）。

    DDL 已全部交给 Alembic；这里只做旧字段的数据搬运与权限口径清洗，
    仅用于人工维护旧库，``init-db`` 不再调用，割接前通过
    ``flask migrate-legacy-data`` 人工执行。

    ``dry_run=True``（默认）
        只做 SELECT 计数并返回报告：不 UPDATE、不 DROP、不 commit、不写
        ``op_logs``。这是面向割接的安全默认值，旧调用点若要真正落库必须
        显式传 ``dry_run=False``。
    ``drop_legacy_grants=False``（默认）
        历史 ``grants`` 表只报告是否存在，不删除；确认无业务数据后显式传
        ``True`` 才 ``DROP TABLE``。

    返回统计字典（dry-run 与 apply 同结构），供 CLI 打印与测试断言。
    """
    from sqlalchemy import text

    # 跨部门授权功能已移除：历史 grants 表默认只报告，显式允许才删除
    legacy_grants_present = "grants" in _table_names()
    legacy_grants_dropped = False
    if not dry_run and drop_legacy_grants and legacy_grants_present:
        db.session.execute(text("DROP TABLE grants"))
        db.session.commit()
        legacy_grants_dropped = True

    names_filled = _backfill_name_snapshots(dry_run=dry_run)
    permissions_fixed = _enforce_edit_requires_view(dry_run=dry_run)

    report = {
        "dry_run": dry_run,
        "names_filled": names_filled,
        "permissions_fixed": permissions_fixed,
        "legacy_grants_present": legacy_grants_present,
        "legacy_grants_dropped": legacy_grants_dropped,
    }
    if not dry_run:
        # apply 留一条汇总日志：谁在何时搬了什么、各项计数多少（AGENTS §2.6）。
        from utils.audit import write_log

        write_log(LEGACY_MIGRATE_ACTION, detail=_legacy_migrate_detail(report))
        db.session.commit()
    return report


def _legacy_migrate_detail(report):
    """op_logs.detail：一次 apply 的计数汇总（与 CLI 输出同口径）。"""
    if report["legacy_grants_dropped"]:
        grants = "已删除"
    elif report["legacy_grants_present"]:
        grants = "存在（未删除）"
    else:
        grants = "不存在"
    return (
        f"姓名快照回填 {report['names_filled']} 行；"
        f"edit⊆view 修正 {report['permissions_fixed']} 行；"
        f"legacy grants 表：{grants}"
    )


def _backfill_name_snapshots(dry_run=False):
    """姓名快照回填：老记录只有 id 时，按当前用户姓名补齐。

    dry-run 只 SELECT 计数；apply 沿用原逻辑逐行 UPDATE 后一次性提交。
    返回「将回填 / 已回填」的行数。
    """
    from sqlalchemy import text

    users = {u.id: u.real_name for u in User.query.all()}
    count = 0
    for table, id_col, name_col in _NAME_SNAPSHOT_PAIRS:
        if not _columns(table):
            continue
        rows = db.session.execute(
            text(f"SELECT id, {id_col} FROM {table} WHERE {name_col} IS NULL AND {id_col} IS NOT NULL")
        ).fetchall()
        for row_id, uid in rows:
            if uid not in users:
                continue
            count += 1
            if dry_run:
                continue
            db.session.execute(
                text(f"UPDATE {table} SET {name_col} = :nm WHERE id = :rid"),
                {"nm": users[uid], "rid": row_id},
            )
    if count and not dry_run:
        db.session.commit()
    return count


def _enforce_edit_requires_view(dry_run=False):
    """编辑必须建立在可查看之上：老库里 view 关闭却有 edit 的行，一律置为 False。

    矩阵界面已做联动、保存时也强制，这里负责把历史数据拉回一致口径。
    返回「将修正 / 已修正」的行数；dry-run 只读不写。
    """
    if not _columns("permissions"):
        return 0
    view_ok = {
        (p.dept_id, p.module)
        for p in Permission.query.filter_by(action="view", allowed=True).all()
    }
    fixed = 0
    for p in Permission.query.filter(
        Permission.action != "view", Permission.allowed.is_(True)
    ).all():
        if (p.dept_id, p.module) not in view_ok:
            fixed += 1
            if not dry_run:
                p.allowed = False
    if fixed and not dry_run:
        db.session.commit()
    return fixed


def _drop_duplicate_region_dicts():
    """清掉早期写进字典、且内置全国区划里已经有的地区项。

    早期版本没有区划数据，把 26 个常用城市塞进字典当候选；现在候选由
    data/regions.json 提供，留着会出现"邯郸"和"邯郸市"两条并列。
    只处理这几条旧默认值，且只在内置数据里能找到对应条目时才删：
    "雄安新区"这类内置没有的保留，企业自己加的地区一律不动。
    """
    from services import region_service

    builtin_names = {row[0] for row in region_service._builtin()}
    if not builtin_names:
        return 0
    legacy = set(LEGACY_REGION_DEFAULTS)
    stale = []
    for item in DictItem.query.filter_by(category="region").all():
        value = (item.value or "").strip()
        if value not in legacy:
            continue
        # "邯郸" 对应内置的 "邯郸市"、"北京" 对应 "北京市"：前缀命中即视为重复
        if value in builtin_names or any(n.startswith(value) for n in builtin_names):
            stale.append(item)
    for item in stale:
        db.session.delete(item)
    return len(stale)


def normalize_roles():
    """把旧库的角色收敛成四个：超管 / 总经理 / 部门经理 / 员工。

    - 目标角色不存在时直接把旧角色改名（保留 id，用户外键不用动）
    - 目标角色已存在时，把旧角色的账号迁过去，再删旧角色
    - 旧账号原本靠布尔列标记的总经理/部门经理身份，归并前先升到对应角色，
      否则并成「员工」会把身份弄丢
    - 最后按角色回写 is_dept_manager / is_general_manager，
      让「找本部门经理」这类按布尔列查询的地方与角色保持一致
    """
    for name, remark in ROLE_SPECS:
        if not Role.query.filter_by(name=name).first():
            db.session.add(Role(name=name, remark=remark))
    db.session.flush()

    remarks = dict(ROLE_SPECS)
    gm_role = Role.query.filter_by(name=GENERAL_MANAGER).first()
    dm_role = Role.query.filter_by(name=DEPT_MANAGER).first()
    merged = 0
    for old, new in LEGACY_ROLES.items():
        legacy = Role.query.filter_by(name=old).first()
        if legacy is None:
            continue
        target = Role.query.filter_by(name=new).first()
        if target is None:
            legacy.name = new
            legacy.remark = remarks.get(new, legacy.remark)
            db.session.flush()
            continue
        if new == STAFF:
            for user in User.query.filter_by(role_id=legacy.id).all():
                if user.is_general_manager and gm_role is not None:
                    user.role_id = gm_role.id
                elif user.is_dept_manager and dm_role is not None:
                    user.role_id = dm_role.id
            db.session.flush()
        moved = User.query.filter_by(role_id=legacy.id).update(
            {"role_id": target.id}, synchronize_session=False
        )
        merged += moved
        db.session.delete(legacy)
        db.session.flush()

    for user in User.query.all():
        role_name = user.role.name if user.role else ""
        user.is_general_manager = role_name == GENERAL_MANAGER
        user.is_dept_manager = role_name == DEPT_MANAGER
    return merged


def backfill_dept_types():
    """老库补部门类型：只补空值，按部门名猜一次；用户设过的值不覆盖。"""
    from domain import dept_perms

    filled = 0
    for dept in Dept.query.filter(
        (Dept.dept_type.is_(None)) | (Dept.dept_type == "")
    ).all():
        dept.dept_type = dept_perms.infer_type(dept.name)
        filled += 1
    return filled


def seed_department_permissions(dept_id=None, defaults=None):
    """为部门生成权限矩阵行（已存在则不覆盖）。defaults 可指定各模块允许的动作。"""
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


def _dialect_for(name="postgresql"):
    """取 PostgreSQL 方言对象；不依赖已有数据库连接。"""
    if name not in (None, "postgresql"):
        raise ValueError("仅支持导出 PostgreSQL 建表脚本")
    from sqlalchemy.dialects import postgresql

    return postgresql.dialect()


def render_schema_sql(dialect_name="postgresql"):
    """渲染 PostgreSQL 建表脚本（与 ORM 一致，含视图），只返回文本不落盘。"""
    from sqlalchemy.schema import CreateIndex, CreateTable

    dialect = _dialect_for(dialect_name)

    lines = [
        f"-- 申辉精化综合业务管理平台 · {dialect.name} 建表脚本（由 models.py 渲染）",
        "-- 生成命令：flask --app shenhui_app/app.py dump-schema [--output 路径]",
        "-- 表结构以 Alembic 迁移为准；本文件仅用于人工比对。",
        "",
    ]
    for table in db.metadata.sorted_tables:
        lines.append(f"-- table: {table.name}")
        ddl = str(CreateTable(table).compile(dialect=dialect)).strip().rstrip(";")
        lines.append(ddl + ";")
        lines.append("")
        for index in sorted(table.indexes, key=lambda i: i.name or ""):
            lines.append(f"-- index: {index.name}")
            lines.append(str(CreateIndex(index).compile(dialect=dialect)).strip() + ";")
        if table.indexes:
            lines.append("")

    return "\n".join(lines)


def export_schema_sql(path, dialect_name="postgresql"):
    """把建表脚本显式写到指定路径（只由 ``flask dump-schema --output`` 调用）。

    刻意不提供默认路径：旧实现默认写回被 git 跟踪的
    ``shenhui_app/sql/schema.postgresql.sql``，每跑一次测试就弄脏工作区（D14）。
    """
    sql_path = os.fspath(path)
    parent = os.path.dirname(os.path.abspath(sql_path))
    os.makedirs(parent, exist_ok=True)
    with open(sql_path, "w", encoding="utf-8") as handle:
        handle.write(render_schema_sql(dialect_name))
    return sql_path


def init_db():
    """迁移到 head + 幂等播种（部门/角色/账号/权限/字典/设置）。

    不再建表、不再写仓库文件；结构变更全部由 Alembic 负责。
    首次在新机器上运行时，目标库可能还不存在（D93）：先做一次建库自举。
    """
    from db_bootstrap import ensure_database_exists

    ensure_database_exists()
    ensure_dirs()
    report = ensure_schema()

    from domain import dept_perms

    dept_names = ["综合部", "生产部", "技术部", "工程部"]
    # 只在全新库（还没有任何部门）时播种示例部门。组织已接钉钉后，不能每次
    # 重跑 init-db 都把示例部门又补回来（现场已按客户要求删除这些占位部门）。
    if not Dept.query.first():
        for i, name in enumerate(dept_names, 1):
            db.session.add(Dept(name=name, sort=i,
                                dept_type=dept_perms.infer_type(name)))

    # 角色只有四个：超管 / 总经理 / 部门经理 / 员工（见 config.ROLE_SPECS）
    for name, remark in ROLE_SPECS:
        if not Role.query.filter_by(name=name).first():
            db.session.add(Role(name=name, remark=remark))
    db.session.flush()
    normalize_roles()
    from services import dept_leader_service as leader_svc
    leader_svc.sync_all_existing()
    db.session.flush()

    # 字典默认项：只补不存在的，不覆盖企业已经改过的显示名/排序/状态
    for category, values in DICT_DEFAULTS.items():
        for i, value in enumerate(values, 1):
            if not DictItem.query.filter_by(category=category, value=value).first():
                db.session.add(
                    DictItem(category=category, label=value, value=value, sort=i)
                )

    _drop_duplicate_region_dicts()

    admin = User.query.filter_by(username="admin").first()
    if admin is None:
        admin_dept = (Dept.query.filter_by(name="综合部").first()
                      or Dept.query.order_by(Dept.id).first())
        admin = User(
            username="admin",
            real_name="系统管理员",
            role_id=Role.query.filter_by(name=SUPER_ADMIN).first().id,
            dept_id=admin_dept.id if admin_dept else None,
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

    # 权限按部门授权：每个部门默认四个模块全部 view/edit，超管可逐格调整。
    # 部门类型只用于「新建部门套模板」与权限页的一键套用，这里不按类型收窄，
    # 避免老库升级后有人突然失去原本有的权限。
    backfill_dept_types()
    db.session.flush()
    seed_department_permissions()

    # 2026-12-16 评审修复：全新库的预设角色必须播种角色权限基线（迁移回填
    # 在新库无从投影——建角色发生在迁移之后），否则页面显示 0 项权限。
    from services import role_permission_service as rp_svc
    rp_svc.seed_preset_role_permissions()
    db.session.flush()

    defaults = {
        "unit_name": "申辉精化",
        "system_name": "综合业务管理平台",
        "backup_at": "02:00",
        "attachment_max_mb": "20",
        "smtp_host": "",
        "smtp_port": "25",
        "smtp_user": "",
        "smtp_password": "",
        "smtp_use_tls": "0",
        # 加密方式：starttls（587）/ ssl（465）/ none（25，多数邮箱已禁用）
        # 留空时按端口推断，兼容老库；QQ / 163 选 ssl + 465
        "smtp_security": "",
        "mail_mode": "owner",
        "last_backup_at": "",
        "backup_mirror": "",
        "ai_base_url": "https://api.deepseek.com",  # 官方 OpenAI 格式 Base URL
        "ai_api_key": "",              # 对话 API Key
        "ai_model": "deepseek-flash",  # 官方当前模型名
        "ai_timeout": "120",
        # 以下留空 = 不传该参数，用接口默认值（第三方模型更兼容）
        "ai_temperature": "0",         # 字段抽取建议 0，对话建议 0.6
        "ai_max_tokens": "",           # 官方默认 8K（思考模式 64K）
        "ai_reasoning_effort": "",     # DeepSeek：none / low / high / max
    }
    for key, value in defaults.items():
        if db.session.get(Setting, key) is None:
            set_setting(key, value)

    db.session.commit()
    return report


def app_context():
    from app import create_app
    return create_app().app_context()
