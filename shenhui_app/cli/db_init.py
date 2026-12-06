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


def migrate_columns():
    """历史数据回填（兼容旧调用点，不再承担建表/补列）。

    DDL 已全部交给 Alembic；这里只做旧字段的数据搬运与权限口径清洗，
    仅用于人工维护旧库，``init-db`` 不再调用。
    """
    from sqlalchemy import text

    # 跨部门授权功能已移除：删除历史 grants 表（确认无业务数据）
    if "grants" in _table_names():
        db.session.execute(text("DROP TABLE grants"))
        db.session.commit()

    # 回填姓名快照：老记录只有 id 时，按当前用户姓名补齐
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
        if not _columns(table):
            continue
        rows = db.session.execute(
            text(f"SELECT id, {id_col} FROM {table} WHERE {name_col} IS NULL AND {id_col} IS NOT NULL")
        ).fetchall()
        for row_id, uid in rows:
            if uid in users:
                db.session.execute(
                    text(f"UPDATE {table} SET {name_col} = :nm WHERE id = :rid"),
                    {"nm": users[uid], "rid": row_id},
                )
                filled = True
    if filled:
        db.session.commit()

    _backfill_contract_parties()
    _enforce_edit_requires_view()


def _enforce_edit_requires_view():
    """编辑必须建立在可查看之上：老库里 view 关闭却有 edit 的行，一律置为 False。

    矩阵界面已做联动、保存时也强制，这里负责把历史数据拉回一致口径。
    """
    if not _columns("permissions"):
        return 0
    view_ok = {
        (p.dept_id, p.module)
        for p in Permission.query.filter_by(action="view", allowed=True).all()
    }
    fixed = 0
    for p in Permission.query.filter(Permission.action != "view", Permission.allowed.is_(True)).all():
        if (p.dept_id, p.module) not in view_ok:
            p.allowed = False
            fixed += 1
    if fixed:
        db.session.commit()
    return fixed


def _backfill_contract_parties():
    """存量合同回填：按对方单位名称挂到客户/供应商档案，并补签约快照。

    只在缺关联/缺快照时执行，重复运行无副作用；匹配不上的保留文本写法，
    不自动建档（存量数据来历不明，建档交给人工或导入流程）。
    """
    from domain import masterdata
    from models import Contract, Customer, Supplier
    from services import masterdata_service

    customers = Customer.query.all()
    suppliers = Supplier.query.all()
    by_role = {
        masterdata.PARTY_CUSTOMER: {masterdata.name_key(c.name): c for c in customers},
        masterdata.PARTY_SUPPLIER: {masterdata.name_key(s.name): s for s in suppliers},
    }
    touched = 0
    for contract in Contract.query.all():
        role = masterdata.party_role(contract.type)
        if contract.customer_id is None and contract.supplier_id is None and contract.counterparty:
            key = masterdata.name_key(contract.counterparty)
            roles = [role] if role else [masterdata.PARTY_CUSTOMER, masterdata.PARTY_SUPPLIER]
            for candidate in roles:
                party = by_role[candidate].get(key)
                if party is None:
                    continue
                if candidate == masterdata.PARTY_CUSTOMER:
                    contract.customer_id = party.id
                else:
                    contract.supplier_id = party.id
                touched += 1
                break
        if masterdata_service.freeze_snapshot(contract):
            touched += 1
    if touched:
        db.session.commit()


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

    from views.finance import VIEW_SQL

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

    for name, ddl in VIEW_SQL.items():
        lines.append(f"-- view: {name}")
        lines.append(f"DROP VIEW IF EXISTS {name};")
        lines.append(ddl.strip() + ";")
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
    for i, name in enumerate(dept_names, 1):
        if not Dept.query.filter_by(name=name).first():
            db.session.add(Dept(name=name, sort=i,
                                dept_type=dept_perms.infer_type(name)))

    # 角色只有四个：超管 / 总经理 / 部门经理 / 员工（见 config.ROLE_SPECS）
    for name, remark in ROLE_SPECS:
        if not Role.query.filter_by(name=name).first():
            db.session.add(Role(name=name, remark=remark))
    db.session.flush()
    normalize_roles()

    # 字典默认项：只补不存在的，不覆盖企业已经改过的显示名/排序/状态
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

    _drop_duplicate_region_dicts()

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

    # 权限按部门授权：每个部门默认四个模块全部 view/edit，超管可逐格调整。
    # 部门类型只用于「新建部门套模板」与权限页的一键套用，这里不按类型收窄，
    # 避免老库升级后有人突然失去原本有的权限。
    backfill_dept_types()
    db.session.flush()
    seed_department_permissions()

    defaults = {
        "unit_name": "申辉精化",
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
        # 加密方式：starttls（587）/ ssl（465）/ none（25，多数邮箱已禁用）
        # 留空时按端口推断，兼容老库；QQ / 163 选 ssl + 465
        "smtp_security": "",
        "mail_mode": "owner",
        "remind_enabled": "1",
        "last_backup_at": "",
        "backup_mirror": "",
        # AI 识别：OCR 接口（专用 Key）→ 对话 API（可填任意 OpenAI 兼容模型）
        "ai_enabled": "0",
        # 两项地址都可改；留空时回退到 DeepSeek 官方地址
        "ai_ocr_url": "https://api.deepseek.com/v1/tools/ocr",
        "ai_ocr_api_key": "",          # OCR 专用 Key（老库留空时回退到 ai_api_key）
        "ai_base_url": "https://api.deepseek.com",  # 官方 OpenAI 格式 Base URL
        "ai_api_key": "",              # 对话 API Key
        "ai_model": "deepseek-flash",  # 官方当前模型名
        "ai_timeout": "120",
        "ai_max_pages": "5",
        "ai_ocr_purpose": "text_recognition",
        "ai_ocr_timeout": "200",       # 官方总时长上限 180 秒，留余量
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


def create_views():
    """兼容旧调用点：重建实时汇总视图（视图定义已随 0001 迁移创建）。"""
    from views import create_views as _create
    return _create()


def app_context():
    from app import create_app
    return create_app().app_context()
