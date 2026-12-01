-- 金方砖综合业务管理平台 · sqlite 建表脚本（由 models.py 自动生成）
-- 初始化时执行：python app.py init-db（会自动建表并写入本文件）

-- table: account_subjects
CREATE TABLE account_subjects (
	id INTEGER NOT NULL, 
	code VARCHAR(32) NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	category VARCHAR(32), 
	status VARCHAR(16), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_account_code UNIQUE (code)
);

-- index: ix_account_subjects_code
CREATE INDEX ix_account_subjects_code ON account_subjects (code);

-- table: custom_fields
CREATE TABLE custom_fields (
	id INTEGER NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	field_key VARCHAR(48) NOT NULL, 
	label VARCHAR(64) NOT NULL, 
	field_type VARCHAR(16) NOT NULL, 
	options_text TEXT, 
	required BOOLEAN, 
	show_in_list BOOLEAN, 
	sort INTEGER, 
	status VARCHAR(16), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_custom_field_key UNIQUE (biz_type, field_key)
);

-- index: ix_custom_fields_biz_type
CREATE INDEX ix_custom_fields_biz_type ON custom_fields (biz_type);

-- table: depts
CREATE TABLE depts (
	id INTEGER NOT NULL, 
	name VARCHAR(64) NOT NULL, 
	parent_id INTEGER, 
	sort INTEGER, 
	status VARCHAR(16), 
	PRIMARY KEY (id), 
	UNIQUE (name), 
	FOREIGN KEY(parent_id) REFERENCES depts (id)
);

-- table: dict_items
CREATE TABLE dict_items (
	id INTEGER NOT NULL, 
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

-- table: invoices
CREATE TABLE invoices (
	id INTEGER NOT NULL, 
	invoice_no VARCHAR(32) NOT NULL, 
	title VARCHAR(255), 
	amount FLOAT NOT NULL, 
	invoice_date DATE, 
	status VARCHAR(16), 
	source VARCHAR(16), 
	remark TEXT, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_invoice_no UNIQUE (invoice_no)
);

-- index: ix_invoices_invoice_no
CREATE INDEX ix_invoices_invoice_no ON invoices (invoice_no);

-- table: materials
CREATE TABLE materials (
	id INTEGER NOT NULL, 
	material_no VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	spec VARCHAR(128), 
	unit VARCHAR(16), 
	category VARCHAR(64), 
	status VARCHAR(16), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_material_no UNIQUE (material_no)
);

-- index: ix_materials_material_no
CREATE INDEX ix_materials_material_no ON materials (material_no);

-- table: op_logs
CREATE TABLE op_logs (
	id INTEGER NOT NULL, 
	operator VARCHAR(64), 
	action VARCHAR(32) NOT NULL, 
	object_type VARCHAR(32), 
	object_id VARCHAR(64), 
	detail TEXT, 
	ip VARCHAR(64), 
	result VARCHAR(16), 
	created_at DATETIME, 
	PRIMARY KEY (id)
);

-- index: ix_op_logs_created_at
CREATE INDEX ix_op_logs_created_at ON op_logs (created_at);

-- table: reminder_logs
CREATE TABLE reminder_logs (
	id INTEGER NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER NOT NULL, 
	window VARCHAR(16) NOT NULL, 
	channel VARCHAR(16), 
	recipients VARCHAR(255), 
	send_date DATE NOT NULL, 
	sent_at DATETIME, 
	result VARCHAR(16), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_reminder_once UNIQUE (biz_type, biz_id, window, send_date)
);

-- table: roles
CREATE TABLE roles (
	id INTEGER NOT NULL, 
	name VARCHAR(64) NOT NULL, 
	status VARCHAR(16), 
	remark VARCHAR(255), 
	PRIMARY KEY (id), 
	UNIQUE (name)
);

-- table: seals
CREATE TABLE seals (
	id INTEGER NOT NULL, 
	seal_no VARCHAR(32) NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	seal_type VARCHAR(32), 
	custodian VARCHAR(64), 
	status VARCHAR(16), 
	remark TEXT, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_seal_no UNIQUE (seal_no)
);

-- index: ix_seals_seal_no
CREATE INDEX ix_seals_seal_no ON seals (seal_no);

-- table: settings
CREATE TABLE settings (
	"key" VARCHAR(64) NOT NULL, 
	value TEXT, 
	updated_at DATETIME, 
	PRIMARY KEY ("key")
);

-- table: custom_field_values
CREATE TABLE custom_field_values (
	id INTEGER NOT NULL, 
	field_id INTEGER NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER NOT NULL, 
	value TEXT, 
	updated_at DATETIME, 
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
	id INTEGER NOT NULL, 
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
	created_at DATETIME, 
	updated_at DATETIME, 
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
	id INTEGER NOT NULL, 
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
	id INTEGER NOT NULL, 
	username VARCHAR(64) NOT NULL, 
	real_name VARCHAR(64) NOT NULL, 
	dept_id INTEGER, 
	role_id INTEGER, 
	email VARCHAR(128), 
	password_hash VARCHAR(255) NOT NULL, 
	must_change_password BOOLEAN, 
	status VARCHAR(16), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id), 
	FOREIGN KEY(role_id) REFERENCES roles (id)
);

-- index: ix_users_username
CREATE UNIQUE INDEX ix_users_username ON users (username);

-- table: attachments
CREATE TABLE attachments (
	id INTEGER NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER NOT NULL, 
	original_name VARCHAR(255) NOT NULL, 
	storage_path VARCHAR(500) NOT NULL, 
	size INTEGER, 
	mime VARCHAR(128), 
	uploader_id INTEGER, 
	uploader_name VARCHAR(64), 
	status VARCHAR(16), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(uploader_id) REFERENCES users (id)
);

-- index: ix_attachments_biz_type
CREATE INDEX ix_attachments_biz_type ON attachments (biz_type);

-- table: customers
CREATE TABLE customers (
	id INTEGER NOT NULL, 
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
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id)
);

-- index: ix_customers_customer_no
CREATE UNIQUE INDEX ix_customers_customer_no ON customers (customer_no);

-- table: expiry_items
CREATE TABLE expiry_items (
	id INTEGER NOT NULL, 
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
	created_at DATETIME, 
	updated_at DATETIME, 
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
	id INTEGER NOT NULL, 
	entry_no VARCHAR(32) NOT NULL, 
	biz_type VARCHAR(32) NOT NULL, 
	biz_id INTEGER NOT NULL, 
	direction VARCHAR(8) NOT NULL, 
	amount FLOAT NOT NULL, 
	summary VARCHAR(255), 
	reverses_id INTEGER, 
	operator_id INTEGER, 
	operator_name VARCHAR(64), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(reverses_id) REFERENCES ledger_entries (id), 
	FOREIGN KEY(operator_id) REFERENCES users (id)
);

-- index: ix_ledger_entries_biz_type
CREATE INDEX ix_ledger_entries_biz_type ON ledger_entries (biz_type);
-- index: ix_ledger_entries_entry_no
CREATE UNIQUE INDEX ix_ledger_entries_entry_no ON ledger_entries (entry_no);

-- table: seal_uses
CREATE TABLE seal_uses (
	id INTEGER NOT NULL, 
	seal_id INTEGER NOT NULL, 
	use_no VARCHAR(32) NOT NULL, 
	borrower VARCHAR(64) NOT NULL, 
	purpose VARCHAR(255), 
	contract_no VARCHAR(32), 
	borrow_date DATE NOT NULL, 
	return_date DATE, 
	status VARCHAR(16), 
	operator_id INTEGER, 
	operator_name VARCHAR(64), 
	remark TEXT, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(seal_id) REFERENCES seals (id), 
	FOREIGN KEY(operator_id) REFERENCES users (id)
);

-- index: ix_seal_uses_use_no
CREATE INDEX ix_seal_uses_use_no ON seal_uses (use_no);

-- table: suppliers
CREATE TABLE suppliers (
	id INTEGER NOT NULL, 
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
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_supplier_no UNIQUE (supplier_no), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id)
);

-- index: ix_suppliers_supplier_no
CREATE INDEX ix_suppliers_supplier_no ON suppliers (supplier_no);

-- table: contracts
CREATE TABLE contracts (
	id INTEGER NOT NULL, 
	contract_no VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	customer_id INTEGER, 
	supplier_id INTEGER, 
	counterparty VARCHAR(255), 
	type VARCHAR(32), 
	amount FLOAT, 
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
	snapshot_at DATETIME, 
	snapshot_stale BOOLEAN, 
	extra_info TEXT, 
	created_at DATETIME, 
	updated_at DATETIME, 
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

-- table: customer_contacts
CREATE TABLE customer_contacts (
	id INTEGER NOT NULL, 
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
	id INTEGER NOT NULL, 
	customer_id INTEGER NOT NULL, 
	follow_date DATE NOT NULL, 
	way VARCHAR(32), 
	content TEXT, 
	next_date DATE, 
	owner_id INTEGER, 
	owner_name VARCHAR(64), 
	status VARCHAR(16), 
	deleted_at DATETIME, 
	deleted_name VARCHAR(64), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

-- table: file_shares
CREATE TABLE file_shares (
	id INTEGER NOT NULL, 
	token VARCHAR(64) NOT NULL, 
	attachment_id INTEGER NOT NULL, 
	passcode VARCHAR(16), 
	expires_at DATETIME, 
	status VARCHAR(16), 
	created_by INTEGER, 
	created_name VARCHAR(64), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(attachment_id) REFERENCES attachments (id), 
	FOREIGN KEY(created_by) REFERENCES users (id)
);

-- index: ix_file_shares_token
CREATE UNIQUE INDEX ix_file_shares_token ON file_shares (token);

-- table: party_links
CREATE TABLE party_links (
	id INTEGER NOT NULL, 
	customer_id INTEGER NOT NULL, 
	supplier_id INTEGER NOT NULL, 
	created_by INTEGER, 
	created_name VARCHAR(64), 
	created_at DATETIME, 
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
	id INTEGER NOT NULL, 
	contract_id INTEGER NOT NULL, 
	from_status VARCHAR(16), 
	to_status VARCHAR(16) NOT NULL, 
	operator_id INTEGER, 
	operator_name VARCHAR(64), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(contract_id) REFERENCES contracts (id), 
	FOREIGN KEY(operator_id) REFERENCES users (id)
);

-- table: invoice_contracts
CREATE TABLE invoice_contracts (
	id INTEGER NOT NULL, 
	invoice_id INTEGER NOT NULL, 
	contract_id INTEGER NOT NULL, 
	allocated_amount FLOAT, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_invoice_contract UNIQUE (invoice_id, contract_id), 
	FOREIGN KEY(invoice_id) REFERENCES invoices (id), 
	FOREIGN KEY(contract_id) REFERENCES contracts (id)
);

-- table: payments
CREATE TABLE payments (
	id INTEGER NOT NULL, 
	payment_no VARCHAR(32) NOT NULL, 
	contract_id INTEGER NOT NULL, 
	amount FLOAT NOT NULL, 
	paid_date DATE NOT NULL, 
	method VARCHAR(32), 
	status VARCHAR(16), 
	source VARCHAR(16), 
	remark TEXT, 
	created_at DATETIME, 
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
