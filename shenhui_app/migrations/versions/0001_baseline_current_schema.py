"""0001 baseline: current PostgreSQL schema before V1.3 customer changes.

Existing production databases must be marked with:
    alembic stamp 0001_baseline_current_schema

New empty databases run this revision to create the legacy baseline, then
upgrade through the V1.3 revisions.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001_baseline_current_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BASELINE_TABLES = ['account_subjects', 'custom_fields', 'depts', 'dict_items', 'external_id_map', 'invoices', 'materials', 'op_logs', 'reminder_logs', 'roles', 'settings', 'sync_checkpoint', 'sync_log', 'custom_field_values', 'employees', 'permissions', 'users', 'ai_conversations', 'attachments', 'customers', 'expiry_items', 'ledger_entries', 'sample_mails', 'suppliers', 'ai_actions', 'contracts', 'customer_claims', 'customer_contacts', 'customer_followups', 'customer_transfers', 'file_shares', 'party_links', 'contract_status_logs', 'invoice_contracts', 'payments']
BASELINE_VIEWS = ['v_contract_finance', 'v_customer_summary']

BASELINE_SQL = r"""-- 申辉精化综合业务管理平台 · postgresql 建表脚本（由 models.py 自动生成）
-- 初始化时执行：python app.py init-db（会自动建表并写入本文件）

-- table: account_subjects
CREATE TABLE account_subjects (
	id SERIAL NOT NULL, 
	code VARCHAR(32) NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	category VARCHAR(32), 
	status VARCHAR(16), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_account_code UNIQUE (code)
);

-- index: ix_account_subjects_code
CREATE INDEX ix_account_subjects_code ON account_subjects (code);

-- table: custom_fields
CREATE TABLE custom_fields (
	id SERIAL NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	field_key VARCHAR(48) NOT NULL, 
	label VARCHAR(64) NOT NULL, 
	field_type VARCHAR(16) NOT NULL, 
	options_text TEXT, 
	required BOOLEAN, 
	show_in_list BOOLEAN, 
	sort INTEGER, 
	status VARCHAR(16), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_custom_field_key UNIQUE (biz_type, field_key)
);

-- index: ix_custom_fields_biz_type
CREATE INDEX ix_custom_fields_biz_type ON custom_fields (biz_type);

-- table: depts
CREATE TABLE depts (
	id SERIAL NOT NULL, 
	name VARCHAR(64) NOT NULL, 
	parent_id INTEGER, 
	sort INTEGER, 
	status VARCHAR(16), 
	dingtalk_dept_id VARCHAR(64), 
	dept_type VARCHAR(16), 
	PRIMARY KEY (id), 
	UNIQUE (name), 
	FOREIGN KEY(parent_id) REFERENCES depts (id)
);

-- index: ix_depts_dingtalk_dept_id
CREATE INDEX ix_depts_dingtalk_dept_id ON depts (dingtalk_dept_id);

-- table: dict_items
CREATE TABLE dict_items (
	id SERIAL NOT NULL, 
	category VARCHAR(32) NOT NULL, 
	label VARCHAR(64) NOT NULL, 
	value VARCHAR(64) NOT NULL, 
	sort INTEGER, 
	status VARCHAR(16), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_dict_category_value UNIQUE (category, value)
);

-- index: ix_dict_items_category
CREATE INDEX ix_dict_items_category ON dict_items (category);

-- table: external_id_map
CREATE TABLE external_id_map (
	id SERIAL NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	external_id VARCHAR(128) NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_external_id_map UNIQUE (source, external_id, biz_type)
);

-- index: ix_external_id_map_source
CREATE INDEX ix_external_id_map_source ON external_id_map (source);

-- table: invoices
CREATE TABLE invoices (
	id SERIAL NOT NULL, 
	invoice_no VARCHAR(32) NOT NULL, 
	title VARCHAR(255), 
	amount NUMERIC(14, 2) NOT NULL, 
	invoice_date DATE, 
	status VARCHAR(16), 
	source VARCHAR(16), 
	remark TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_invoice_no UNIQUE (invoice_no)
);

-- index: ix_invoices_invoice_no
CREATE INDEX ix_invoices_invoice_no ON invoices (invoice_no);

-- table: materials
CREATE TABLE materials (
	id SERIAL NOT NULL, 
	material_no VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	spec VARCHAR(128), 
	unit VARCHAR(16), 
	category VARCHAR(64), 
	status VARCHAR(16), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_material_no UNIQUE (material_no)
);

-- index: ix_materials_material_no
CREATE INDEX ix_materials_material_no ON materials (material_no);

-- table: op_logs
CREATE TABLE op_logs (
	id SERIAL NOT NULL, 
	operator VARCHAR(64), 
	action VARCHAR(32) NOT NULL, 
	object_type VARCHAR(32), 
	object_id VARCHAR(64), 
	detail TEXT, 
	ip VARCHAR(64), 
	result VARCHAR(16), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id)
);

-- index: ix_op_logs_created_at
CREATE INDEX ix_op_logs_created_at ON op_logs (created_at);

-- table: reminder_logs
CREATE TABLE reminder_logs (
	id SERIAL NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER NOT NULL, 
	"window" VARCHAR(16) NOT NULL, 
	channel VARCHAR(16), 
	recipients VARCHAR(255), 
	send_date DATE NOT NULL, 
	sent_at TIMESTAMP WITHOUT TIME ZONE, 
	result VARCHAR(16), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_reminder_once UNIQUE (biz_type, biz_id, "window", send_date)
);

-- table: roles
CREATE TABLE roles (
	id SERIAL NOT NULL, 
	name VARCHAR(64) NOT NULL, 
	status VARCHAR(16), 
	remark VARCHAR(255), 
	PRIMARY KEY (id), 
	UNIQUE (name)
);

-- table: settings
CREATE TABLE settings (
	key VARCHAR(64) NOT NULL, 
	value TEXT, 
	updated_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (key)
);

-- table: sync_checkpoint
CREATE TABLE sync_checkpoint (
	id SERIAL NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	job VARCHAR(32) NOT NULL, 
	process_code VARCHAR(128), 
	cursor_value VARCHAR(128), 
	last_success_at TIMESTAMP WITHOUT TIME ZONE, 
	updated_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_sync_checkpoint UNIQUE (source, job)
);

-- table: sync_log
CREATE TABLE sync_log (
	id SERIAL NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	job VARCHAR(32) NOT NULL, 
	result VARCHAR(16), 
	summary TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id)
);

-- index: ix_sync_log_created_at
CREATE INDEX ix_sync_log_created_at ON sync_log (created_at);
-- index: ix_sync_log_source
CREATE INDEX ix_sync_log_source ON sync_log (source);

-- table: custom_field_values
CREATE TABLE custom_field_values (
	id SERIAL NOT NULL, 
	field_id INTEGER NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER NOT NULL, 
	value TEXT, 
	updated_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_custom_field_value UNIQUE (field_id, biz_id), 
	FOREIGN KEY(field_id) REFERENCES custom_fields (id)
);

-- index: ix_custom_field_values_biz_id
CREATE INDEX ix_custom_field_values_biz_id ON custom_field_values (biz_id);
-- index: ix_custom_field_values_field_id
CREATE INDEX ix_custom_field_values_field_id ON custom_field_values (field_id);

-- table: employees
CREATE TABLE employees (
	id SERIAL NOT NULL, 
	employee_no VARCHAR(32) NOT NULL, 
	name VARCHAR(64) NOT NULL, 
	gender VARCHAR(8), 
	phone VARCHAR(32), 
	email VARCHAR(128), 
	id_no VARCHAR(32), 
	position VARCHAR(64), 
	dept_id INTEGER, 
	entry_date DATE, 
	leave_date DATE, 
	status VARCHAR(16), 
	handover_to VARCHAR(64), 
	handover_status VARCHAR(16), 
	handover_note TEXT, 
	remark TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	updated_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_employee_no UNIQUE (employee_no), 
	FOREIGN KEY(dept_id) REFERENCES depts (id)
);

-- index: ix_employees_employee_no
CREATE INDEX ix_employees_employee_no ON employees (employee_no);
-- index: ix_employees_status
CREATE INDEX ix_employees_status ON employees (status);

-- table: permissions
CREATE TABLE permissions (
	id SERIAL NOT NULL, 
	dept_id INTEGER, 
	role_id INTEGER, 
	module VARCHAR(32) NOT NULL, 
	action VARCHAR(16) NOT NULL, 
	allowed BOOLEAN, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_dept_module_action UNIQUE (dept_id, module, action), 
	FOREIGN KEY(dept_id) REFERENCES depts (id), 
	FOREIGN KEY(role_id) REFERENCES roles (id)
);

-- table: users
CREATE TABLE users (
	id SERIAL NOT NULL, 
	username VARCHAR(64) NOT NULL, 
	real_name VARCHAR(64) NOT NULL, 
	dept_id INTEGER, 
	role_id INTEGER, 
	email VARCHAR(128), 
	password_hash VARCHAR(255) NOT NULL, 
	must_change_password BOOLEAN, 
	status VARCHAR(16), 
	is_dept_manager BOOLEAN, 
	is_general_manager BOOLEAN, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id), 
	FOREIGN KEY(role_id) REFERENCES roles (id)
);

-- index: ix_users_username
CREATE UNIQUE INDEX ix_users_username ON users (username);

-- table: ai_conversations
CREATE TABLE ai_conversations (
	id SERIAL NOT NULL, 
	user_id INTEGER NOT NULL, 
	user_role VARCHAR(32), 
	dept_id INTEGER, 
	question TEXT, 
	answer_summary TEXT, 
	visible_scope VARCHAR(255), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

-- index: ix_ai_conversations_created_at
CREATE INDEX ix_ai_conversations_created_at ON ai_conversations (created_at);
-- index: ix_ai_conversations_user_id
CREATE INDEX ix_ai_conversations_user_id ON ai_conversations (user_id);

-- table: attachments
CREATE TABLE attachments (
	id SERIAL NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER NOT NULL, 
	original_name VARCHAR(255) NOT NULL, 
	storage_path VARCHAR(500) NOT NULL, 
	size INTEGER, 
	mime VARCHAR(128), 
	uploader_id INTEGER, 
	uploader_name VARCHAR(64), 
	status VARCHAR(16), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(uploader_id) REFERENCES users (id)
);

-- index: ix_attachments_biz_type
CREATE INDEX ix_attachments_biz_type ON attachments (biz_type);

-- table: customers
CREATE TABLE customers (
	id SERIAL NOT NULL, 
	customer_no VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	credit_code VARCHAR(32), 
	type VARCHAR(32), 
	industry VARCHAR(64), 
	region VARCHAR(64), 
	level VARCHAR(16), 
	status VARCHAR(16), 
	owner_id INTEGER, 
	owner_name VARCHAR(64), 
	dept_id INTEGER, 
	address VARCHAR(255), 
	remark TEXT, 
	pool VARCHAR(16), 
	customer_type VARCHAR(16), 
	claim_status VARCHAR(16), 
	last_followup_date DATE, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	updated_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id)
);

-- index: ix_customers_customer_no
CREATE UNIQUE INDEX ix_customers_customer_no ON customers (customer_no);
-- index: ix_customers_pool
CREATE INDEX ix_customers_pool ON customers (pool);

-- table: expiry_items
CREATE TABLE expiry_items (
	id SERIAL NOT NULL, 
	item_no VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	category VARCHAR(64) NOT NULL, 
	issuer VARCHAR(255), 
	issue_date DATE, 
	expiry_date DATE, 
	dept_id INTEGER, 
	owner_id INTEGER, 
	owner_name VARCHAR(64), 
	status VARCHAR(16), 
	remark TEXT, 
	apply_note TEXT, 
	cert_no VARCHAR(64), 
	holder VARCHAR(255), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	updated_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

-- index: ix_expiry_items_expiry_date
CREATE INDEX ix_expiry_items_expiry_date ON expiry_items (expiry_date);
-- index: ix_expiry_items_item_no
CREATE UNIQUE INDEX ix_expiry_items_item_no ON expiry_items (item_no);

-- table: ledger_entries
CREATE TABLE ledger_entries (
	id SERIAL NOT NULL, 
	entry_no VARCHAR(32) NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER NOT NULL, 
	direction VARCHAR(8) NOT NULL, 
	amount NUMERIC(14, 2) NOT NULL, 
	summary VARCHAR(255), 
	reverses_id INTEGER, 
	operator_id INTEGER, 
	operator_name VARCHAR(64), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(reverses_id) REFERENCES ledger_entries (id), 
	FOREIGN KEY(operator_id) REFERENCES users (id)
);

-- index: ix_ledger_entries_biz_type
CREATE INDEX ix_ledger_entries_biz_type ON ledger_entries (biz_type);
-- index: ix_ledger_entries_entry_no
CREATE UNIQUE INDEX ix_ledger_entries_entry_no ON ledger_entries (entry_no);

-- table: sample_mails
CREATE TABLE sample_mails (
	id SERIAL NOT NULL, 
	process_instance_id VARCHAR(128) NOT NULL, 
	process_code VARCHAR(128), 
	applicant_unionid VARCHAR(128), 
	employee_id INTEGER, 
	dept_id INTEGER, 
	sample_name VARCHAR(255), 
	receiver VARCHAR(64), 
	receiver_phone VARCHAR(32), 
	address VARCHAR(255), 
	carrier VARCHAR(64), 
	tracking_no VARCHAR(64), 
	mail_date DATE, 
	status VARCHAR(16), 
	dingtalk_status VARCHAR(16), 
	submitted_at TIMESTAMP WITHOUT TIME ZONE, 
	approved_at TIMESTAMP WITHOUT TIME ZONE, 
	raw_form TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_sample_mail_instance UNIQUE (process_instance_id), 
	FOREIGN KEY(employee_id) REFERENCES users (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id)
);

-- index: ix_sample_mails_process_instance_id
CREATE INDEX ix_sample_mails_process_instance_id ON sample_mails (process_instance_id);
-- index: ix_sample_mails_status
CREATE INDEX ix_sample_mails_status ON sample_mails (status);

-- table: suppliers
CREATE TABLE suppliers (
	id SERIAL NOT NULL, 
	supplier_no VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	credit_code VARCHAR(32), 
	contact VARCHAR(64), 
	phone VARCHAR(64), 
	address VARCHAR(255), 
	region VARCHAR(64), 
	category VARCHAR(64), 
	status VARCHAR(16), 
	owner_id INTEGER, 
	owner_name VARCHAR(64), 
	dept_id INTEGER, 
	remark TEXT, 
	data_source VARCHAR(16), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	updated_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_supplier_no UNIQUE (supplier_no), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id)
);

-- index: ix_suppliers_supplier_no
CREATE INDEX ix_suppliers_supplier_no ON suppliers (supplier_no);

-- table: ai_actions
CREATE TABLE ai_actions (
	id SERIAL NOT NULL, 
	conversation_id INTEGER NOT NULL, 
	action VARCHAR(32), 
	customer_id INTEGER, 
	from_user_id INTEGER, 
	to_user_id INTEGER, 
	preview TEXT, 
	confirmed BOOLEAN, 
	result VARCHAR(32), 
	operator_id INTEGER, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(conversation_id) REFERENCES ai_conversations (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id)
);

-- index: ix_ai_actions_conversation_id
CREATE INDEX ix_ai_actions_conversation_id ON ai_actions (conversation_id);

-- table: contracts
CREATE TABLE contracts (
	id SERIAL NOT NULL, 
	contract_no VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	customer_id INTEGER, 
	supplier_id INTEGER, 
	counterparty VARCHAR(255), 
	type VARCHAR(32), 
	amount NUMERIC(14, 2), 
	sign_date DATE, 
	start_date DATE, 
	end_date DATE, 
	status VARCHAR(16), 
	region VARCHAR(64), 
	owner_id INTEGER, 
	owner_name VARCHAR(64), 
	dept_id INTEGER, 
	remark TEXT, 
	party_snapshot TEXT, 
	snapshot_at TIMESTAMP WITHOUT TIME ZONE, 
	snapshot_stale BOOLEAN, 
	extra_info TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	updated_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(supplier_id) REFERENCES suppliers (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id)
);

-- index: ix_contracts_contract_no
CREATE UNIQUE INDEX ix_contracts_contract_no ON contracts (contract_no);
-- index: ix_contracts_customer_id
CREATE INDEX ix_contracts_customer_id ON contracts (customer_id);
-- index: ix_contracts_end_date
CREATE INDEX ix_contracts_end_date ON contracts (end_date);
-- index: ix_contracts_snapshot_stale
CREATE INDEX ix_contracts_snapshot_stale ON contracts (snapshot_stale);
-- index: ix_contracts_status
CREATE INDEX ix_contracts_status ON contracts (status);
-- index: ix_contracts_supplier_id
CREATE INDEX ix_contracts_supplier_id ON contracts (supplier_id);

-- table: customer_claims
CREATE TABLE customer_claims (
	id SERIAL NOT NULL, 
	customer_id INTEGER NOT NULL, 
	claimant_id INTEGER NOT NULL, 
	claimant_name VARCHAR(64), 
	approver_id INTEGER, 
	approver_name VARCHAR(64), 
	status VARCHAR(16), 
	opinion TEXT, 
	submitted_at TIMESTAMP WITHOUT TIME ZONE, 
	approved_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(claimant_id) REFERENCES users (id), 
	FOREIGN KEY(approver_id) REFERENCES users (id)
);

-- index: ix_customer_claims_customer_id
CREATE INDEX ix_customer_claims_customer_id ON customer_claims (customer_id);
-- index: ix_customer_claims_status
CREATE INDEX ix_customer_claims_status ON customer_claims (status);

-- table: customer_contacts
CREATE TABLE customer_contacts (
	id SERIAL NOT NULL, 
	customer_id INTEGER NOT NULL, 
	name VARCHAR(64) NOT NULL, 
	position VARCHAR(64), 
	phone VARCHAR(64), 
	email VARCHAR(128), 
	is_primary BOOLEAN, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id)
);

-- table: customer_followups
CREATE TABLE customer_followups (
	id SERIAL NOT NULL, 
	customer_id INTEGER NOT NULL, 
	follow_date DATE NOT NULL, 
	way VARCHAR(32), 
	content TEXT, 
	next_date DATE, 
	owner_id INTEGER, 
	owner_name VARCHAR(64), 
	status VARCHAR(16), 
	deleted_at TIMESTAMP WITHOUT TIME ZONE, 
	deleted_name VARCHAR(64), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

-- table: customer_transfers
CREATE TABLE customer_transfers (
	id SERIAL NOT NULL, 
	customer_id INTEGER NOT NULL, 
	from_user_id INTEGER, 
	from_user_name VARCHAR(64), 
	to_user_id INTEGER, 
	to_user_name VARCHAR(64), 
	operator_id INTEGER, 
	operator_name VARCHAR(64), 
	action VARCHAR(16) NOT NULL, 
	reason TEXT, 
	source VARCHAR(16), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(from_user_id) REFERENCES users (id), 
	FOREIGN KEY(to_user_id) REFERENCES users (id), 
	FOREIGN KEY(operator_id) REFERENCES users (id)
);

-- index: ix_customer_transfers_created_at
CREATE INDEX ix_customer_transfers_created_at ON customer_transfers (created_at);
-- index: ix_customer_transfers_customer_id
CREATE INDEX ix_customer_transfers_customer_id ON customer_transfers (customer_id);

-- table: file_shares
CREATE TABLE file_shares (
	id SERIAL NOT NULL, 
	token VARCHAR(64) NOT NULL, 
	attachment_id INTEGER NOT NULL, 
	passcode VARCHAR(16), 
	expires_at TIMESTAMP WITHOUT TIME ZONE, 
	status VARCHAR(16), 
	created_by INTEGER, 
	created_name VARCHAR(64), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(attachment_id) REFERENCES attachments (id), 
	FOREIGN KEY(created_by) REFERENCES users (id)
);

-- index: ix_file_shares_token
CREATE UNIQUE INDEX ix_file_shares_token ON file_shares (token);

-- table: party_links
CREATE TABLE party_links (
	id SERIAL NOT NULL, 
	customer_id INTEGER NOT NULL, 
	supplier_id INTEGER NOT NULL, 
	created_by INTEGER, 
	created_name VARCHAR(64), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_party_link UNIQUE (customer_id, supplier_id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(supplier_id) REFERENCES suppliers (id), 
	FOREIGN KEY(created_by) REFERENCES users (id)
);

-- index: ix_party_links_customer_id
CREATE INDEX ix_party_links_customer_id ON party_links (customer_id);
-- index: ix_party_links_supplier_id
CREATE INDEX ix_party_links_supplier_id ON party_links (supplier_id);

-- table: contract_status_logs
CREATE TABLE contract_status_logs (
	id SERIAL NOT NULL, 
	contract_id INTEGER NOT NULL, 
	from_status VARCHAR(16), 
	to_status VARCHAR(16) NOT NULL, 
	operator_id INTEGER, 
	operator_name VARCHAR(64), 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(contract_id) REFERENCES contracts (id), 
	FOREIGN KEY(operator_id) REFERENCES users (id)
);

-- table: invoice_contracts
CREATE TABLE invoice_contracts (
	id SERIAL NOT NULL, 
	invoice_id INTEGER NOT NULL, 
	contract_id INTEGER NOT NULL, 
	allocated_amount NUMERIC(14, 2), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_invoice_contract UNIQUE (invoice_id, contract_id), 
	FOREIGN KEY(invoice_id) REFERENCES invoices (id), 
	FOREIGN KEY(contract_id) REFERENCES contracts (id)
);

-- table: payments
CREATE TABLE payments (
	id SERIAL NOT NULL, 
	payment_no VARCHAR(32) NOT NULL, 
	contract_id INTEGER NOT NULL, 
	amount NUMERIC(14, 2) NOT NULL, 
	paid_date DATE NOT NULL, 
	method VARCHAR(32), 
	status VARCHAR(16), 
	source VARCHAR(16), 
	remark TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_payment_no UNIQUE (payment_no), 
	FOREIGN KEY(contract_id) REFERENCES contracts (id)
);

-- index: ix_payments_payment_no
CREATE INDEX ix_payments_payment_no ON payments (payment_no);

-- view: v_contract_finance
DROP VIEW IF EXISTS v_contract_finance;
CREATE VIEW v_contract_finance AS
        SELECT
            c.id AS contract_id,
            c.contract_no,
            c.name AS contract_name,
            c.customer_id,
            c.amount AS contract_amount,
            COALESCE((
                SELECT SUM(i.amount) FROM invoices i
                JOIN invoice_contracts ic ON ic.invoice_id = i.id
                WHERE ic.contract_id = c.id AND i.status = '有效'
            ), 0) AS invoiced,
            COALESCE((
                SELECT SUM(p.amount) FROM payments p
                WHERE p.contract_id = c.id AND p.status = '有效'
            ), 0) AS received,
            c.amount - COALESCE((
                SELECT SUM(p.amount) FROM payments p
                WHERE p.contract_id = c.id AND p.status = '有效'
            ), 0) AS receivable_balance
        FROM contracts c;

-- view: v_customer_summary
DROP VIEW IF EXISTS v_customer_summary;
CREATE VIEW v_customer_summary AS
        SELECT
            cu.id AS customer_id,
            cu.customer_no,
            cu.name AS customer_name,
            COUNT(co.id) AS contract_count,
            COALESCE(SUM(co.amount), 0) AS total_amount,
            COALESCE(SUM((
                SELECT SUM(p.amount) FROM payments p
                WHERE p.contract_id = co.id AND p.status = '有效'
            )), 0) AS total_received,
            COALESCE(SUM(co.amount), 0) - COALESCE(SUM((
                SELECT SUM(p.amount) FROM payments p
                WHERE p.contract_id = co.id AND p.status = '有效'
            )), 0) AS total_receivable
        FROM customers cu
        LEFT JOIN contracts co ON co.customer_id = cu.id
        GROUP BY cu.id;
"""


def upgrade() -> None:
    """Create the pre-V1.3 schema, including the two reporting views."""
    op.get_bind().exec_driver_sql(BASELINE_SQL)


def downgrade() -> None:
    """Remove the baseline objects; Alembic version bookkeeping is retained."""
    bind = op.get_bind()
    for view in BASELINE_VIEWS:
        bind.exec_driver_sql(f'DROP VIEW IF EXISTS "{view}"')
    for table in reversed(BASELINE_TABLES):
        bind.exec_driver_sql(f'DROP TABLE IF EXISTS "{table}" CASCADE')
