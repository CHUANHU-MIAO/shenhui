"""合同驱动 ERP · 回归基线测试。

用途：架构分层改造前后各跑一次，确认"界面/功能完全不变"。
运行：python tests/regression.py
说明：使用独立的临时数据目录（runtime_regression），不影响正式库。
"""
import io
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "runtime_regression"
APP_DIR = ROOT / "shenhui_app"

# 必须在 import app 之前设置：Config 在导入时读取这些环境变量
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_regression")
sys.path.insert(0, str(APP_DIR))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import User, Role, Dept, SUPER_ADMIN  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
    else:
        FAIL.append(f"{name} {detail}")
    print(("  OK  " if cond else " FAIL ") + name + (("  " + detail) if detail and not cond else ""))


def fresh():
    if DATA.exists():
        shutil.rmtree(DATA)
    DATA.mkdir(parents=True)


def main():
    fresh()
    app = create_app()
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        # PG 下 fresh() 只删了数据目录，数据库本身还在：先清表，保证每次是干净基线
        db.session.remove()
        if db.engine.dialect.name == "postgresql":
            # 库里有 v_contract_finance 等视图，必须 CASCADE 才能删表
            from sqlalchemy import text
            with db.engine.begin() as conn:
                for table in reversed(db.metadata.sorted_tables):
                    conn.execute(text(f'DROP TABLE IF EXISTS "{table.name}" CASCADE'))
        else:
            db.drop_all()
        init_db()
        # 测试夹具：清掉"首次登录强制改密码"标记，否则所有页面都被 302 到改密页
        admin = User.query.filter_by(username="admin").first()
        admin.must_change_password = False
        db.session.commit()
        admin_id = admin.id

    c = app.test_client()
    # 演示免登录已移除，用会话注入模拟正常登录
    with c.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)
        sess["_fresh"] = True

    # ---- 1. 登录与首页 ----
    r = c.get("/")
    check("首页 200", r.status_code == 200, f"got {r.status_code}")

    # ---- 2. 客户模块 ----
    r = c.get("/customers")
    check("客户列表 200", r.status_code == 200, f"got {r.status_code}")
    r = c.post("/customers/new", data={
        "customer_no": "KH-TEST-0001", "name": "回归测试客户",
        "type": "企业", "status": "合作中",
    }, follow_redirects=True)
    check("新增客户", r.status_code == 200 and "回归测试客户".encode() in r.data,
          f"got {r.status_code}")

    with app.app_context():
        from models import Customer
        cust = Customer.query.filter_by(customer_no="KH-TEST-0001").first()
        cid = cust.id if cust else None
    check("客户入库", cid is not None)

    if cid:
        r = c.get(f"/customers/{cid}")
        check("客户详情 200", r.status_code == 200, f"got {r.status_code}")
        r = c.post(f"/customers/{cid}/contacts", data={"name": "联系人甲", "is_primary": "1"},
                   follow_redirects=True)
        check("新增联系人", r.status_code == 200 and "联系人甲".encode() in r.data)
        # R5-1（W5a 校订）：进展的跟进方式 / 内容摘要（≥10 字）/ 下次跟进时间
        # 三项由服务端强制必填；原夹具只带 follow_date + 4 字内容，编码的是 D49
        # 的旧宽松行为，故补齐 way 与 next_at 并把内容加长（仍包含"电话跟进"，
        # 下面的断言语义不变：页面必须能看到这条已登记的进展）。
        r = c.post(f"/customers/{cid}/followups", data={
            "follow_date": "2026-11-30", "way": "电话", "next_at": "2026-12-07",
            "content": "电话跟进：客户确认下周寄样",
        }, follow_redirects=True)
        check("登记跟进", r.status_code == 200 and "电话跟进".encode() in r.data)
        r = c.post(f"/customers/{cid}/edit", data={"name": "回归测试客户(改)", "status": "合作中"},
                   follow_redirects=True)
        check("编辑客户", r.status_code == 200 and "回归测试客户(改)".encode() in r.data)

    # ---- 3. 合同模块 ----
    r = c.get("/contracts")
    check("合同列表 200", r.status_code == 200, f"got {r.status_code}")
    r = c.get("/contracts/new")
    check("合同登记页 200", r.status_code == 200, f"got {r.status_code}")
    r = c.post("/contracts/new", data={
        "contract_no": "HT-TEST-0001", "name": "回归测试合同",
        "customer_id": str(cid or ""), "counterparty": "回归测试客户",
        "type": "销售合同", "amount": "100000", "sign_date": "2026-01-01",
        "end_date": "2027-01-01", "status": "pending",
    }, follow_redirects=True)
    check("新增合同", r.status_code == 200 and "回归测试合同".encode() in r.data,
          f"got {r.status_code}")

    with app.app_context():
        from models import Contract, ContractStatusLog
        con = Contract.query.filter_by(contract_no="HT-TEST-0001").first()
        con_id = con.id if con else None
        check("状态日志自动写", ContractStatusLog.query.filter_by(contract_id=con_id).count() >= 1
              if con_id else False)

    if con_id:
        r = c.get(f"/contracts/{con_id}")
        check("合同详情 200", r.status_code == 200, f"got {r.status_code}")
        r = c.post(f"/contracts/{con_id}/status", data={"status": "active"}, follow_redirects=True)
        check("状态流转 pending→active", r.status_code == 200)
        with app.app_context():
            from models import Contract
            con = db.session.get(Contract, con_id)
            check("状态已变更", con.status == "active", f"got {con.status}")
        # active→archived 是合法流转，先记录；再用 pending 态测真正的非法流转
        with app.app_context():
            con = db.session.get(Contract, con_id)
            con.status = "pending"  # 重置为待签署，便于测非法流转
            db.session.commit()
        r = c.post(f"/contracts/{con_id}/status", data={"status": "archived"}, follow_redirects=True)
        with app.app_context():
            from models import Contract
            check("非法流转被拒", db.session.get(Contract, con_id).status == "pending")
        with app.app_context():
            con = db.session.get(Contract, con_id)
            con.status = "active"
            db.session.commit()
        r = c.post(f"/contracts/{con_id}/void", data={"reason": "回归作废"}, follow_redirects=True)
        check("作废合同", r.status_code == 200)
        r = c.get("/contracts/export")
        check("Excel 导出 200", r.status_code == 200 and len(r.data) > 1000)

    # ---- 4. 时效模块 ----
    r = c.get("/expiry")
    check("时效列表 200", r.status_code == 200, f"got {r.status_code}")
    r = c.post("/expiry/new", data={
        "item_no": "SX-TEST-0001", "name": "回归测试资质", "category": "企业资质",
        "expiry_date": "2026-12-05", "status": "有效",
    }, follow_redirects=True)
    check("新增时效", r.status_code == 200 and "回归测试资质".encode() in r.data)

    # ---- 5. 看板 / 后台 / 设置 ----
    for url, name in [
        ("/contracts/dashboard", "合同看板"),
        ("/admin", "后台首页"),
        ("/settings", "邮件设置"),
        ("/settings/ai", "AI 设置"),
        ("/settings/api", "数据接口设置"),
        ("/settings/basic", "基础设置"),
        ("/settings/logs", "最近操作"),
        ("/employees", "员工档案"),
        ("/receivables", "应收账款"),
    ]:
        r = c.get(url)
        check(f"{name} 200", r.status_code == 200, f"got {r.status_code}")

    # ---- 6. 权限矩阵 ----
    with app.app_context():
        admin = User.query.filter_by(username="admin").first()
        check("超管全权限", admin.has_permission("contract", "edit"))
        role = Role.query.filter_by(name="员工").first()
        u = User.query.filter_by(username="regression_reader").first()
        if u is None:
            u = User(username="regression_reader", real_name="回归只读", role_id=role.id,
                     dept_id=Dept.query.filter_by(name="技术部").first().id, email="")
            u.set_password("123456")
            db.session.add(u)
            db.session.commit()
        uid = u.id
    # 用员工账号登录，验证部门矩阵生效
    c2 = app.test_client()
    with c2.session_transaction() as sess:
        sess["_user_id"] = str(uid)
        sess["_fresh"] = True
    r = c2.get("/contracts")
    check("员工可查看合同", r.status_code == 200, f"got {r.status_code}")

    # ---- 汇总 ----
    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} / 失败 {len(FAIL)}")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
        sys.exit(1)
    print("回归基线全部通过。")


if __name__ == "__main__":
    main()
