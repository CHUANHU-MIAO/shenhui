-- 金方砖综合业务管理平台 · SQLite 建表脚本（由 models.py 自动生成）
-- 初始化时执行：python app.py init-db（会自动建表并写入本文件）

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

-- table: contracts
CREATE TABLE contracts (
	id INTEGER NOT NULL, 
	contract_no VARCHAR(32) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	customer_id INTEGER, 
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
	extra_info TEXT, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id)
);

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
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(customer_id) REFERENCES customers (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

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
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(dept_id) REFERENCES depts (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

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

-- table: settings
CREATE TABLE settings (
	"key" VARCHAR(64) NOT NULL, 
	value TEXT, 
	updated_at DATETIME, 
	PRIMARY KEY ("key")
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

-- index: ix_attachments_biz_type
CREATE INDEX ix_attachments_biz_type ON attachments (biz_type);

-- index: ix_contracts_contract_no
CREATE UNIQUE INDEX ix_contracts_contract_no ON contracts (contract_no);

-- index: ix_contracts_end_date
CREATE INDEX ix_contracts_end_date ON contracts (end_date);

-- index: ix_contracts_status
CREATE INDEX ix_contracts_status ON contracts (status);

-- index: ix_customers_customer_no
CREATE UNIQUE INDEX ix_customers_customer_no ON customers (customer_no);

-- index: ix_dict_items_category
CREATE INDEX ix_dict_items_category ON dict_items (category);

-- index: ix_expiry_items_expiry_date
CREATE INDEX ix_expiry_items_expiry_date ON expiry_items (expiry_date);

-- index: ix_expiry_items_item_no
CREATE UNIQUE INDEX ix_expiry_items_item_no ON expiry_items (item_no);

-- index: ix_op_logs_created_at
CREATE INDEX ix_op_logs_created_at ON op_logs (created_at);

-- index: ix_users_username
CREATE UNIQUE INDEX ix_users_username ON users (username);
