"""财务汇总视图（阶段 5）：合同额 / 已开票 / 已收款 / 应收余额实时算。

重要：规划文档示例用 SUM(DISTINCT) 且两表直接 JOIN，会产生笛卡尔积导致金额虚高。
这里改用相关子查询分别聚合，保证数据同源且不被重复计算。
发票与合同多对多，通过 invoice_contracts 中间表关联（M2 落地时建表）。
"""
from sqlalchemy import text

from extensions import db


VIEW_SQL = {
    "v_contract_finance": """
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
        FROM contracts c
    """,
    "v_customer_summary": """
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
        GROUP BY cu.id
    """,
}


def _table_exists(name):
    """依赖表是否存在（Inspector，SQLite / PostgreSQL 通用）。"""
    from sqlalchemy import inspect

    return inspect(db.engine).has_table(name)


def create_views():
    """重建汇总视图。缺依赖表时跳过对应视图（M1/M2 未上线也不报错）。"""
    dependencies = {
        "v_contract_finance": ["contracts", "invoices", "invoice_contracts", "payments"],
        "v_customer_summary": ["customers", "contracts", "payments"],
    }
    created = []
    for name, ddl in VIEW_SQL.items():
        if not all(_table_exists(t) for t in dependencies[name]):
            continue
        # PostgreSQL 不支持 CREATE VIEW IF NOT EXISTS，SQLite 用同一套写法则两边都能跑
        db.session.execute(text(f"DROP VIEW IF EXISTS {name}"))
        db.session.execute(text(ddl))
        created.append(name)
    return created
