"""数据模型：底座表 + 首期三业务表 + 通用附件表。
业务数据入库，实体文件入盘；附件通过 biz_type/biz_id 与业务解耦。
"""
from datetime import date, datetime

from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

from extensions import db
from config import DEPT_ADMIN, SUPER_ADMIN, module_enabled
from utils import money


class Money(db.TypeDecorator):
    """金额列类型：PostgreSQL 走 numeric(14,2) 精确十进制，SQLite 走 REAL 存储。

    SQLite 没有原生 decimal，若直接用 Numeric 会触发 SQLAlchemy 的
    "does not support Decimal objects natively" 告警并在结果处理时反复转换。
    这里按方言分派：PG 存精确 numeric；SQLite 存 REAL 但读写都经 utils.money
    量化为两位小数，Python 侧始终拿到 Decimal，业务代码无需关心底层。
    """
    impl = db.Numeric(14, 2)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(db.Float())
        return dialect.type_descriptor(db.Numeric(14, 2))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        amount = money.to_decimal(value)
        return float(amount) if dialect.name == "sqlite" else amount

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return money.to_decimal(value)



# ---------------------------------------------------------------- 设置

class Setting(db.Model):
    __tablename__ = "settings"
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)


def get_setting(key, default=None):
    try:
        row = Setting.query.filter_by(key=key).first()
    except RuntimeError:
        # 无应用上下文（如独立脚本直接调用）时返回默认值
        return default
    if row is None or row.value is None:
        return default
    return row.value


def set_setting(key, value):
    row = db.session.get(Setting, key)
    if row is None:
        row = Setting(key=key, value=str(value) if value is not None else None)
        db.session.add(row)
    else:
        row.value = str(value) if value is not None else None
    return row


# ---------------------------------------------------------------- 底座

class Dept(db.Model):
    __tablename__ = "depts"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False, unique=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("depts.id"), nullable=True)
    sort = db.Column(db.Integer, default=0)
    status = db.Column(db.String(16), default="启用")

    children = db.relationship("Dept", remote_side=[id], backref="parent")


class Role(db.Model):
    __tablename__ = "roles"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False, unique=True)
    status = db.Column(db.String(16), default="启用")
    remark = db.Column(db.String(255))


class DictItem(db.Model):
    """企业可维护的下拉字典：contract_type/customer_type/customer_level/archive_category。"""
    __tablename__ = "dict_items"
    __table_args__ = (
        db.UniqueConstraint("category", "value", name="uq_dict_category_value"),
    )
    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(32), nullable=False, index=True)
    label = db.Column(db.String(64), nullable=False)
    value = db.Column(db.String(64), nullable=False)
    sort = db.Column(db.Integer, default=0)
    status = db.Column(db.String(16), default="启用")


class User(db.Model, UserMixin):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), nullable=False, unique=True, index=True)
    real_name = db.Column(db.String(64), nullable=False)
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id"))
    email = db.Column(db.String(128))
    password_hash = db.Column(db.String(255), nullable=False)
    must_change_password = db.Column(db.Boolean, default=False)
    status = db.Column(db.String(16), default="启用")
    created_at = db.Column(db.DateTime, default=datetime.now)

    dept = db.relationship("Dept")
    role = db.relationship("Role")

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        try:
            return check_password_hash(self.password_hash, password)
        except Exception:
            return False

    @property
    def is_dept_admin(self):
        return bool(self.role and self.role.name == DEPT_ADMIN)

    def has_permission(self, module, action="view"):
        """权限按部门判定：部门矩阵行决定该部门所有人的模块权限；超管直通。

        编辑必须建立在可查看之上：view 未开时 edit 一律视为无权
        （矩阵界面会联动关闭，这里再兜一层，防止历史脏数据放行）。
        交付时被关掉的模块（SHENHUI_OFF_MODULES）对所有人无权，超管也不豁免。
        """
        if not module_enabled(module):
            return False
        if self.role and self.role.name == SUPER_ADMIN:
            return True
        if not self.dept_id:
            return False
        if action != "view" and not self.has_permission(module, "view"):
            return False
        p = Permission.query.filter_by(
            dept_id=self.dept_id, module=module, action=action, allowed=True
        ).first()
        return p is not None


class Permission(db.Model):
    """权限矩阵：部门 × 模块 × 动作。role_id 保留仅为兼容旧库，不再参与判定。"""
    __tablename__ = "permissions"
    __table_args__ = (
        db.UniqueConstraint("dept_id", "module", "action", name="uq_dept_module_action"),
    )
    id = db.Column(db.Integer, primary_key=True)
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"), nullable=True)
    role_id = db.Column(db.Integer, db.ForeignKey("roles.id"), nullable=True)
    module = db.Column(db.String(32), nullable=False)
    action = db.Column(db.String(16), nullable=False)
    allowed = db.Column(db.Boolean, default=False)

    role = db.relationship("Role")


class OpLog(db.Model):
    __tablename__ = "op_logs"
    id = db.Column(db.Integer, primary_key=True)
    operator = db.Column(db.String(64), default="系统")
    action = db.Column(db.String(32), nullable=False)
    object_type = db.Column(db.String(32))
    object_id = db.Column(db.String(64))
    detail = db.Column(db.Text)
    ip = db.Column(db.String(64))
    result = db.Column(db.String(16), default="成功")
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)


class Attachment(db.Model):
    __tablename__ = "attachments"
    id = db.Column(db.Integer, primary_key=True)
    biz_type = db.Column(db.String(32), nullable=False, index=True)
    biz_id = db.Column(db.Integer, nullable=False)
    original_name = db.Column(db.String(255), nullable=False)
    storage_path = db.Column(db.String(500), nullable=False)
    size = db.Column(db.Integer, default=0)
    mime = db.Column(db.String(128))
    uploader_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    uploader_name = db.Column(db.String(64))
    status = db.Column(db.String(16), default="active")
    created_at = db.Column(db.DateTime, default=datetime.now)

    uploader = db.relationship("User")


# ---------------------------------------------------------------- 客户维护

class Customer(db.Model):
    __tablename__ = "customers"
    id = db.Column(db.Integer, primary_key=True)
    customer_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    credit_code = db.Column(db.String(32))
    type = db.Column(db.String(32))
    industry = db.Column(db.String(64))
    region = db.Column(db.String(64))
    level = db.Column(db.String(16))
    status = db.Column(db.String(16), default="合作中")
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    address = db.Column(db.String(255))
    remark = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    owner = db.relationship("User")
    dept = db.relationship("Dept")
    contracts = db.relationship("Contract", back_populates="customer")
    contacts = db.relationship(
        "CustomerContact", back_populates="customer", cascade="all, delete-orphan"
    )
    followups = db.relationship(
        "CustomerFollowup", back_populates="customer", cascade="all, delete-orphan"
    )


class CustomerContact(db.Model):
    __tablename__ = "customer_contacts"
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False)
    name = db.Column(db.String(64), nullable=False)
    position = db.Column(db.String(64))
    phone = db.Column(db.String(64))
    email = db.Column(db.String(128))
    is_primary = db.Column(db.Boolean, default=False)

    customer = db.relationship("Customer", back_populates="contacts")


class CustomerFollowup(db.Model):
    __tablename__ = "customer_followups"
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False)
    follow_date = db.Column(db.Date, nullable=False)
    way = db.Column(db.String(32))
    content = db.Column(db.Text)
    next_date = db.Column(db.Date)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    # 软删除：跟进是客户关系的痕迹，误删要能查回来，不物理删除
    status = db.Column(db.String(16), default="active")     # active / deleted
    deleted_at = db.Column(db.DateTime)
    deleted_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    customer = db.relationship("Customer", back_populates="followups")
    owner = db.relationship("User")


# ---------------------------------------------------------------- 合同

class Contract(db.Model):
    __tablename__ = "contracts"
    id = db.Column(db.Integer, primary_key=True)
    contract_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    # 对方主体：销售合同关联客户，采购合同关联供应商；counterparty 保留"合同上的写法"
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), index=True)
    counterparty = db.Column(db.String(255))
    type = db.Column(db.String(32))
    amount = db.Column(Money, default=0)
    sign_date = db.Column(db.Date)
    start_date = db.Column(db.Date)
    end_date = db.Column(db.Date, index=True)
    status = db.Column(db.String(16), default="pending", index=True)
    region = db.Column(db.String(64))
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    remark = db.Column(db.Text)
    # 签约快照：签约时对方主体的名称/信用代码/地址等，主数据后续变更不回写历史合同
    party_snapshot = db.Column(db.Text)
    snapshot_at = db.Column(db.DateTime)
    # 快照与主数据已不一致（主数据改名/改信用代码），待人工核对
    snapshot_stale = db.Column(db.Boolean, default=False, index=True)
    # AI 识别出的、不在标准字段内的补充信息（JSON 文本）
    extra_info = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    customer = db.relationship("Customer", back_populates="contracts")
    supplier = db.relationship("Supplier", back_populates="contracts")
    owner = db.relationship("User")
    dept = db.relationship("Dept")
    status_logs = db.relationship(
        "ContractStatusLog", back_populates="contract", cascade="all, delete-orphan"
    )

    @property
    def remaining_days(self):
        if not self.end_date:
            return None
        return (self.end_date - date.today()).days

    @property
    def display_status(self):
        # 显示规则集中在 domain/contract.py，模型只做委托（阶段 3）
        from domain.contract import display_status
        return display_status(self.status, self.end_date)

    @property
    def party_role(self):
        """对方主体角色：customer / supplier；未关联档案时为 None。"""
        from domain.masterdata import party_of
        return party_of(self)[0]

    @property
    def party_name(self):
        """对方单位显示名：优先主数据现名，其次合同上的文本写法。"""
        from domain.masterdata import party_display_name
        return party_display_name(self)



class ContractStatusLog(db.Model):
    __tablename__ = "contract_status_logs"
    id = db.Column(db.Integer, primary_key=True)
    contract_id = db.Column(db.Integer, db.ForeignKey("contracts.id"), nullable=False)
    from_status = db.Column(db.String(16))
    to_status = db.Column(db.String(16), nullable=False)
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    contract = db.relationship("Contract", back_populates="status_logs")


# ---------------------------------------------------------------- 时效档案

class ExpiryItem(db.Model):
    __tablename__ = "expiry_items"
    id = db.Column(db.Integer, primary_key=True)
    item_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    name = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(64), nullable=False)
    issuer = db.Column(db.String(255))
    issue_date = db.Column(db.Date)
    expiry_date = db.Column(db.Date, index=True)
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    status = db.Column(db.String(16), default="有效")
    remark = db.Column(db.Text)
    # 换证 / 年审的申报说明：AI 辅助申报的输入之一（轻量迁移，老库自动补列）
    apply_note = db.Column(db.Text)
    # 证书/专利 OCR 识别出的关键字段（老库自动补列）
    cert_no = db.Column(db.String(64))     # 证书号/专利号
    holder = db.Column(db.String(255))     # 权利人/专利权人
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    dept = db.relationship("Dept")
    owner = db.relationship("User")

    @property
    def remaining_days(self):
        if not self.expiry_date:
            return None
        return (self.expiry_date - date.today()).days

    @property
    def level(self):
        # 分级规则集中在 domain/expiry.py，模型只做委托（阶段 4）
        from domain.expiry import level_for
        try:
            w1 = int(get_setting("remind_w1", "10"))
            w2 = int(get_setting("remind_w2", "3"))
        except (TypeError, ValueError):
            w1, w2 = 10, 3
        return level_for(self.expiry_date, self.status, w1=w1, w2=w2)


LEVEL_LABELS = {
    "expired": "已过期",
    "urgent": "紧急",
    "warn": "预警",
    "near": "临期",
    "normal": "正常",
    "longterm": "长期",
    "void": "已作废",
}


class ReminderLog(db.Model):
    __tablename__ = "reminder_logs"
    __table_args__ = (
        db.UniqueConstraint(
            "biz_type", "biz_id", "window", "send_date", name="uq_reminder_once"
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    biz_type = db.Column(db.String(32), nullable=False)
    biz_id = db.Column(db.Integer, nullable=False)
    window = db.Column(db.String(16), nullable=False)
    channel = db.Column(db.String(16), default="mail")
    recipients = db.Column(db.String(255))
    send_date = db.Column(db.Date, nullable=False)
    sent_at = db.Column(db.DateTime, default=datetime.now)
    result = db.Column(db.String(16), default="成功")


# ---------------------------------------------------------------- 主数据（阶段 5）
# 规划：客户/供应商/物料/科目各有唯一主表，全系统唯一数据源，业务表通过外键引用。
# 现阶段先建骨架表（可空），待 M6 采购/M8 MRP 落地时启用。

class Supplier(db.Model):
    """供应商主数据：采购合同的对方主体，与客户档案同构（唯一数据源）。"""
    __tablename__ = "suppliers"
    __table_args__ = (
        db.UniqueConstraint("supplier_no", name="uq_supplier_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    supplier_no = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    credit_code = db.Column(db.String(32))
    contact = db.Column(db.String(64))
    phone = db.Column(db.String(64))
    address = db.Column(db.String(255))
    region = db.Column(db.String(64))
    category = db.Column(db.String(64))
    status = db.Column(db.String(16), default="合作中")
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    owner_name = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    remark = db.Column(db.Text)
    # 建档来源：手工 / 合同识别 / 合同导入，便于追溯自动建档的记录
    data_source = db.Column(db.String(16), default="手工")
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    owner = db.relationship("User")
    dept = db.relationship("Dept")
    contracts = db.relationship("Contract", back_populates="supplier")


class PartyLink(db.Model):
    """客户档案 ↔ 供应商档案的关联：同一家单位既是客户又是供应商时只存一条。

    - 不合并两张表：客户/供应商的编号、责任人、完备度口径本来就不同；
    - 不双向外键：避免循环引用与"两边各存一份"的不一致；
    - 解除关联只删本行，两个档案都保留（历史合同仍挂得住）。
    """
    __tablename__ = "party_links"
    __table_args__ = (
        db.UniqueConstraint("customer_id", "supplier_id", name="uq_party_link"),
    )
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customers.id"), nullable=False, index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("suppliers.id"), nullable=False, index=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    customer = db.relationship("Customer", backref=db.backref("party_link", uselist=False))
    supplier = db.relationship("Supplier", backref=db.backref("party_link", uselist=False))



class Material(db.Model):
    """物料主数据：M8 MRP 的前置依赖。"""
    __tablename__ = "materials"
    __table_args__ = (
        db.UniqueConstraint("material_no", name="uq_material_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    material_no = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    spec = db.Column(db.String(128))
    unit = db.Column(db.String(16))
    category = db.Column(db.String(64))
    status = db.Column(db.String(16), default="启用")
    created_at = db.Column(db.DateTime, default=datetime.now)


class AccountSubject(db.Model):
    """会计科目主数据骨架：不碰财务总账，仅作为业务分类口径。"""
    __tablename__ = "account_subjects"
    __table_args__ = (
        db.UniqueConstraint("code", name="uq_account_code"),
    )
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(128), nullable=False)
    category = db.Column(db.String(32))
    status = db.Column(db.String(16), default="启用")
    created_at = db.Column(db.DateTime, default=datetime.now)


# ---------------------------------------------------------------- 凭证流水（阶段 6）
# 规划：每笔业务动作生成一条不可修改、只能冲销的流水，绝不直接改金额。

class LedgerEntry(db.Model):
    """业务凭证流水：append-only，冲销通过新增反向记录实现，不改原记录。"""
    __tablename__ = "ledger_entries"
    id = db.Column(db.Integer, primary_key=True)
    entry_no = db.Column(db.String(32), nullable=False, unique=True, index=True)
    biz_type = db.Column(db.String(32), nullable=False, index=True)
    biz_id = db.Column(db.Integer, nullable=False)
    direction = db.Column(db.String(8), nullable=False)  # debit 增项 / credit 减项
    amount = db.Column(Money, nullable=False)
    summary = db.Column(db.String(255))
    reverses_id = db.Column(db.Integer, db.ForeignKey("ledger_entries.id"))
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    reverses = db.relationship("LedgerEntry", remote_side=[id])


# ---------------------------------------------------------------- 应收账龄（阶段 8 / M1）
# 规划红线：发票与合同多对多（中间表），开票≠收款，AI 只建议人确认。

class Invoice(db.Model):
    """发票：发票与合同通过 InvoiceContract 多对多关联。"""
    __tablename__ = "invoices"
    __table_args__ = (
        db.UniqueConstraint("invoice_no", name="uq_invoice_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    invoice_no = db.Column(db.String(32), nullable=False, index=True)
    title = db.Column(db.String(255))
    amount = db.Column(Money, nullable=False, default=0)
    invoice_date = db.Column(db.Date)
    status = db.Column(db.String(16), default="有效")
    source = db.Column(db.String(16), default="manual")  # manual / ai
    remark = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)

    contracts = db.relationship(
        "Contract", secondary="invoice_contracts", backref="invoices"
    )


class InvoiceContract(db.Model):
    """发票-合同多对多中间表（一张发票覆盖多合同，一个合同多张票）。"""
    __tablename__ = "invoice_contracts"
    __table_args__ = (
        db.UniqueConstraint("invoice_id", "contract_id", name="uq_invoice_contract"),
    )
    id = db.Column(db.Integer, primary_key=True)
    invoice_id = db.Column(db.Integer, db.ForeignKey("invoices.id"), nullable=False)
    contract_id = db.Column(db.Integer, db.ForeignKey("contracts.id"), nullable=False)
    allocated_amount = db.Column(Money, default=0)


class Payment(db.Model):
    """收款登记：先人工，余额与账龄由明细实时算，不存冗余字段。"""
    __tablename__ = "payments"
    __table_args__ = (
        db.UniqueConstraint("payment_no", name="uq_payment_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    payment_no = db.Column(db.String(32), nullable=False, index=True)
    contract_id = db.Column(db.Integer, db.ForeignKey("contracts.id"), nullable=False)
    amount = db.Column(Money, nullable=False)
    paid_date = db.Column(db.Date, nullable=False)
    method = db.Column(db.String(32))
    status = db.Column(db.String(16), default="有效")
    source = db.Column(db.String(16), default="manual")  # manual / ai
    remark = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)

    contract = db.relationship("Contract", backref="payments")


# ---------------------------------------------------------------- M3 员工档案 + 印章登记
# 规划：员工离职后客户/合同/资料全留下；印章谁借、盖什么、何时还全部留痕。

class Employee(db.Model):
    """员工档案：含离职交接状态。离职只改状态与交接字段，不删档案、不删其名下业务。"""
    __tablename__ = "employees"
    __table_args__ = (
        db.UniqueConstraint("employee_no", name="uq_employee_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    employee_no = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(64), nullable=False)
    gender = db.Column(db.String(8))
    phone = db.Column(db.String(32))
    email = db.Column(db.String(128))
    id_no = db.Column(db.String(32))
    position = db.Column(db.String(64))
    dept_id = db.Column(db.Integer, db.ForeignKey("depts.id"))
    entry_date = db.Column(db.Date)
    leave_date = db.Column(db.Date)
    status = db.Column(db.String(16), default="在职", index=True)
    # 离职交接：接手人、交接状态、交接说明
    handover_to = db.Column(db.String(64))
    handover_status = db.Column(db.String(16), default="未交接")
    handover_note = db.Column(db.Text)
    remark = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    dept = db.relationship("Dept")


class Seal(db.Model):
    """印章台账：一枚章一个档案，使用记录全部留痕。"""
    __tablename__ = "seals"
    __table_args__ = (
        db.UniqueConstraint("seal_no", name="uq_seal_no"),
    )
    id = db.Column(db.Integer, primary_key=True)
    seal_no = db.Column(db.String(32), nullable=False, index=True)
    name = db.Column(db.String(128), nullable=False)
    seal_type = db.Column(db.String(32))       # 公章 / 合同章 / 财务章 / 法人章
    custodian = db.Column(db.String(64))       # 保管人
    status = db.Column(db.String(16), default="在库")
    remark = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)


class SealUse(db.Model):
    """用章登记：谁借的、盖了什么、何时还，不可删除只可作废。"""
    __tablename__ = "seal_uses"
    id = db.Column(db.Integer, primary_key=True)
    seal_id = db.Column(db.Integer, db.ForeignKey("seals.id"), nullable=False)
    use_no = db.Column(db.String(32), nullable=False, index=True)
    borrower = db.Column(db.String(64), nullable=False)   # 借用人
    purpose = db.Column(db.String(255))                    # 用途 / 盖了什么
    contract_no = db.Column(db.String(32))                 # 关联合同编号（可选）
    borrow_date = db.Column(db.Date, nullable=False)
    return_date = db.Column(db.Date)
    status = db.Column(db.String(16), default="借出")      # 借出 / 已归还 / 已作废
    operator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    operator_name = db.Column(db.String(64))
    remark = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.now)

    seal = db.relationship("Seal", backref="uses")


# ---------------------------------------------------------------- M4 统一文件库（专属链接分享）

class FileShare(db.Model):
    """附件专属分享链接：随机 token，可设有效期与提取码；不暴露存储路径。"""
    __tablename__ = "file_shares"
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), nullable=False, unique=True, index=True)
    attachment_id = db.Column(db.Integer, db.ForeignKey("attachments.id"), nullable=False)
    passcode = db.Column(db.String(16))           # 提取码（可选，明文存，非敏感文件）
    expires_at = db.Column(db.DateTime)
    status = db.Column(db.String(16), default="有效")
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_name = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.now)

    attachment = db.relationship("Attachment", backref="shares")


# ---------------------------------------------------------------- 自定义字段

class CustomField(db.Model):
    """自定义字段定义：业务方在页面上自建的扩展列，不用改表结构。

    biz_type 预留扩展（customer 已用；contract 等后续按需开）；
    field_key 生成后不再变，值表靠它关联，改标签不影响数据。
    """
    __tablename__ = "custom_fields"
    id = db.Column(db.Integer, primary_key=True)
    biz_type = db.Column(db.String(32), nullable=False, default="customer", index=True)
    field_key = db.Column(db.String(48), nullable=False)
    label = db.Column(db.String(64), nullable=False)
    field_type = db.Column(db.String(16), nullable=False, default="text")
    options_text = db.Column(db.Text)          # 下拉选项，一行一个
    required = db.Column(db.Boolean, default=False)
    show_in_list = db.Column(db.Boolean, default=False)
    sort = db.Column(db.Integer, default=0)
    status = db.Column(db.String(16), default="启用")   # 启用 / 停用
    created_at = db.Column(db.DateTime, default=datetime.now)

    __table_args__ = (
        db.UniqueConstraint("biz_type", "field_key", name="uq_custom_field_key"),
    )

    @property
    def options(self):
        return [x.strip() for x in (self.options_text or "").splitlines() if x.strip()]


class CustomFieldValue(db.Model):
    """自定义字段的值：一条 (字段, 业务记录) 一行，空值不落库。"""
    __tablename__ = "custom_field_values"
    id = db.Column(db.Integer, primary_key=True)
    field_id = db.Column(db.Integer, db.ForeignKey("custom_fields.id"), nullable=False, index=True)
    biz_type = db.Column(db.String(32), nullable=False, default="customer")
    biz_id = db.Column(db.Integer, nullable=False, index=True)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    field = db.relationship("CustomField")

    __table_args__ = (
        db.UniqueConstraint("field_id", "biz_id", name="uq_custom_field_value"),
    )
