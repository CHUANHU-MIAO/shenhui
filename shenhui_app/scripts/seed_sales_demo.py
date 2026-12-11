"""销售三部示例数据 + 权限自检（V1.3 §3.1.3 数据范围 / 表 3-2）。

用途
----
客户现状是"销售部有三个部门"。本脚本把这三条组织线、对应账号和一批客户灌进去，
然后在同一进程里用**真实的**数据范围函数算一遍"每个账号应该看到什么"，
让权限实现可以肉眼核对（而不是靠文档承诺）。

用法（两种都行）::

    python shenhui_app/scripts/seed_sales_demo.py
    cd shenhui_app && python scripts/seed_sales_demo.py

行为：幂等（按用户名 / 客户编号 upsert），可反复运行；只加不清，
不会删除你已有的任何数据。所有示例客户编号都以 ``KH-DEMO-`` 开头。

账号（密码统一 123456，仅首次创建时设置，之后不会覆盖）
-----------------------------------------------------
========================  ==========  ==========
账号                       角色        部门
========================  ==========  ==========
gm01                      总经理      综合部
mgr1 / mgr2 / mgr3        部门经理    销售一/二/三部
s1a / s1b                 员工        销售一部
s2a / s2b                 员工        销售二部
s3a / s3b                 员工        销售三部
========================  ==========  ==========

权限口径（本次要验证的）
------------------------
* 超级管理员：全部数据（但**不参与**业务写操作：不能编辑/移交客户）；
* 总经理：全部部门的数据，不受本部门限制；
* 部门经理：本部门；
* 员工：本人主负责 + 本人协办（协办可以跨部门）。
"""
import os
import sys
from datetime import date, datetime, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from app import create_app  # noqa: E402
from cli.db_init import init_db  # noqa: E402
from config import DEPT_MANAGER, GENERAL_MANAGER, STAFF  # noqa: E402
from domain import customer as rules  # noqa: E402
from domain import customer_pool as pool_rules  # noqa: E402
from domain.masterdata import name_key  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerClaim, CustomerCoOwner, CustomerFollowup,  # noqa: E402
                    Dept, Employee, Permission, Role, User)
from services import customer_transfer_service as flow  # noqa: E402
from utils.context_factory import build_permission_context  # noqa: E402
from utils.customer_scope import (can_edit_customer, customer_query,  # noqa: E402
                                  customer_visible)

PASSWORD = "123456"
DEPT_NAMES = ["销售一部", "销售二部", "销售三部"]

# (工号, 姓名, 角色, 部门名, 是否部门经理)
# 与系统约定一致：**工号即登录名**（见 services/people_ops_service.issue_account
# 与 login.html「请使用工号登录」）。employee_no 与 username 用同一个值。
USERS = [
    ("10001", "张总", GENERAL_MANAGER, "综合部", False),
    ("10011", "李一", DEPT_MANAGER, "销售一部", True),
    ("10012", "王二", DEPT_MANAGER, "销售二部", True),
    ("10013", "赵三", DEPT_MANAGER, "销售三部", True),
    ("10021", "陈一", STAFF, "销售一部", False),
    ("10022", "孙二", STAFF, "销售一部", False),
    ("10031", "周三", STAFF, "销售二部", False),
    ("10032", "吴四", STAFF, "销售二部", False),
    ("10041", "郑五", STAFF, "销售三部", False),
    ("10042", "冯六", STAFF, "销售三部", False),
]

# 早期示例数据用的是 gm01/s1a 这类短号（与"工号登录"约定不符），
# 这里做一次幂等改名：短号 → 工号，已归属的客户/进展都不动（它们存的是 user_id）。
LEGACY_USERNAMES = {
    "gm01": "10001", "mgr1": "10011", "mgr2": "10012", "mgr3": "10013",
    "s1a": "10021", "s1b": "10022", "s2a": "10031", "s2b": "10032",
    "s3a": "10041", "s3b": "10042",
}

# (编号, 名称, 负责人账号, 阶段, 备注)  —— 12 家私有客户，每部门 4 家
CUSTOMERS = [
    ("001", "邯郸市恒达建材有限公司", "10021", rules.STAGE_INTENT, "老客户，年底有复购计划"),
    ("002", "河北宏远机械制造有限公司", "10022", rules.STAGE_DEFAULT, ""),
    ("003", "石家庄聚力环保科技有限公司", "10021", rules.STAGE_DEAL, "已签年度框架协议"),
    ("004", "邢台市新和商贸有限公司", "10022", rules.STAGE_LOST, "价格未谈拢"),
    ("005", "唐山市润丰钢铁贸易有限公司", "10031", rules.STAGE_INTENT, "等招标结果"),
    ("006", "保定市华信电气有限公司", "10032", rules.STAGE_DEFAULT, ""),
    ("007", "秦皇岛港城物流有限公司", "10031", rules.STAGE_DEAL, "一期已验收"),
    ("008", "沧州市泰德管道装备有限公司", "10032", rules.STAGE_CLOSED, "客户已停产"),
    ("009", "廊坊市金桥工程咨询有限公司", "10041", rules.STAGE_INTENT, "方案已提交"),
    ("010", "衡水市远大市政工程有限公司", "10042", rules.STAGE_DEFAULT, ""),
    ("011", "定州市龙腾钢结构有限公司", "10041", rules.STAGE_INVALID, "非目标行业"),
    ("012", "辛集市盛达纺织有限公司", "10042", rules.STAGE_DEFAULT, ""),
]

# 跨部门协办：让「员工看得见外部门客户」这条口径可验证
COOWNERS = [("003", "10031"), ("006", "10021")]


def _apply_depts():
    depts = {}
    for i, name in enumerate(DEPT_NAMES, 1):
        row = Dept.query.filter_by(name=name).first()
        if row is None:
            row = Dept(name=name, sort=10 + i, dept_type="sales")
            db.session.add(row)
            db.session.flush()
        row.dept_type = "sales"
        depts[name] = row
    db.session.commit()
    # 销售条线白名单 = 这三个部门（空值表示"不限制"）。设上之后，
    # 生产部/技术部等非销售部门的账号看不到公共池（V1.3 §3.1.3）。
    # CRM 能力（公共池/认领审批/进展看板/客户关系智能体）始终开启，
    # 2026-12-10 起不再有 crm_enabled 开关。
    from models import set_setting
    set_setting("crm_sales_depts", ",".join(str(depts[name].id) for name in DEPT_NAMES))
    db.session.commit()
    return depts


def _apply_permissions(depts):
    """三个销售部门的权限矩阵行：客户 + 员工档案的 view/edit（合同等模块本期关闭）。"""
    for dept in depts.values():
        for module in ("customer", "employee"):
            for action in ("view", "edit"):
                row = Permission.query.filter_by(
                    dept_id=dept.id, module=module, action=action).first()
                if row is None:
                    db.session.add(Permission(
                        dept_id=dept.id, module=module, action=action, allowed=True))
                else:
                    row.allowed = True
    db.session.commit()


def _rename_legacy_accounts():
    """把早期示例数据的短号（gm01/s1a…）改名为工号，幂等。

    系统约定是**工号即登录名**（login.html「请使用工号登录」、
    people_ops_service.issue_account「登录名=工号」）。早期种子用了短号，
    这里一次性纠正：只改 username / employee_no，归属关系存的是 user_id，
    客户、进展、认领、流水一条都不动。
    """
    renamed = []
    for old, new in LEGACY_USERNAMES.items():
        if User.query.filter_by(username=new).first() is not None:
            continue                        # 已经是工号，跳过
        row = User.query.filter_by(username=old).first()
        if row is None:
            continue
        row.username = new
        emp = Employee.query.filter_by(employee_no=f"EMP-{old.upper()}").first()
        if emp is not None and Employee.query.filter_by(employee_no=new).first() is None:
            emp.employee_no = new
        renamed.append(f"{old}→{new}")
    if renamed:
        db.session.commit()
        print("已把早期示例账号改为工号登录：" + "、".join(renamed))


def _apply_users(depts):
    users = {}
    for username, real_name, role_name, dept_name, is_manager in USERS:
        role = Role.query.filter_by(name=role_name).first()
        if role is None:
            raise SystemExit(f"缺少角色 {role_name}，请先运行 init-db")
        dept = depts.get(dept_name) or Dept.query.filter_by(name=dept_name).first()
        row = User.query.filter_by(username=username).first()
        created = row is None
        if created:
            row = User(username=username, real_name=real_name)
            row.set_password(PASSWORD)
            db.session.add(row)
        row.real_name = real_name
        row.role_id = role.id
        row.dept_id = dept.id if dept else None
        row.is_dept_manager = is_manager
        row.is_general_manager = (role_name == GENERAL_MANAGER)
        row.status = "启用"
        row.must_change_password = False
        db.session.flush()
        users[username] = row
        # 员工档案：工号与登录名同一个值（发账号时就是这么约定的）
        emp = Employee.query.filter_by(employee_no=username).first()
        if emp is None:
            emp = Employee(employee_no=username, name=real_name)
            db.session.add(emp)
        emp.name = real_name
        emp.dept_id = row.dept_id
        emp.position = "部门经理" if is_manager else ("总经理" if role_name == GENERAL_MANAGER else "销售顾问")
        emp.status = "在职"
        if emp.entry_date is None:
            emp.entry_date = date(2024, 1, 1)
    db.session.commit()
    return users


def _apply_customers(users):
    today = date.today()
    rows = {}
    for no, name, owner_key, stage, remark in CUSTOMERS:
        owner = users[owner_key]
        customer_no = f"KH-DEMO-{no}"
        row = Customer.query.filter_by(customer_no=customer_no).first()
        if row is None:
            row = Customer(customer_no=customer_no, name=name)
            db.session.add(row)
        row.name = name
        row.std_name = name_key(name)
        row.type = "企业客户"
        row.stage = stage
        row.level = "B"
        row.status = rules.CUSTOMER_STATUS_DEFAULT
        row.region = "河北省"
        row.address = f"河北省示例市示例路 {int(no)} 号"
        row.remark = remark
        row.tax_no = f"91130400DEMO{no}00X"
        row.owner_id = owner.id
        row.owner_name = owner.real_name
        row.dept_id = owner.dept_id
        row.pool_status = pool_rules.PRIVATE
        row.claim_status = pool_rules.CLAIM_STATUS_NONE
        row.release_reason = None
        row.is_deleted = False
        if stage == rules.STAGE_DEAL:
            row.last_deal_date = today - timedelta(days=30)
        db.session.flush()
        rows[no] = row
    db.session.commit()
    return rows


def _apply_coowners(rows, users):
    for no, username in COOWNERS:
        customer, user = rows[no], users[username]
        exists = CustomerCoOwner.query.filter_by(
            customer_id=customer.id, user_id=user.id, status="active").first()
        if exists is None:
            db.session.add(CustomerCoOwner(
                customer_id=customer.id, user_id=user.id, status="active",
                added_by=customer.owner_id, added_at=datetime.now()))
    db.session.commit()


def _apply_followups(rows, users):
    """给几家客户各写几条进展，让「最新进展 / 停滞天数」有数据。

    直接写 ORM（不经过表单校验）：示例数据要覆盖「早就该跟进」的场景。
    ``last_followup_at`` **不在这里直接赋值** —— 它由
    ``customer_service.refresh_last_followup_times`` 统一重算（D71：全仓只允许
    一个写入点），这里补完进展后调用它，保持单一写入口径。
    """
    today = date.today()
    plan = [
        ("001", "10021", 5, "电话沟通，客户确认下周二到厂里看样机", "电话"),
        ("001", "10021", 40, "上门拜访，采购部反馈预算要到明年一季度", "拜访"),
        ("005", "10031", 12, "微信沟通，项目仍在评标阶段，等通知", "微信"),
        ("009", "10041", 3, "邮件发送方案修订版，客户已确认收到", "邮件"),
        ("012", "10042", 75, "电话回访，对方表示暂无采购计划", "电话"),
    ]
    touched = set()
    for no, username, days_ago, content, way in plan:
        customer, user = rows[no], users[username]
        follow_date = today - timedelta(days=days_ago)
        exists = CustomerFollowup.query.filter_by(
            customer_id=customer.id, content=content).first()
        if exists is None:
            at = datetime.combine(follow_date, datetime.min.time()) + timedelta(hours=10)
            db.session.add(CustomerFollowup(
                customer_id=customer.id, follow_date=follow_date,
                way=way, content=content,
                next_date=follow_date + timedelta(days=14),
                next_at=datetime.combine(follow_date + timedelta(days=14), datetime.min.time()),
                user_id=user.id, owner_id=user.id, owner_name=user.real_name,
                created_at=at,
            ))
        touched.add(no)
    db.session.commit()
    from services import customer_service
    for no in sorted(touched):
        customer_service.refresh_last_followup_times(rows[no])
    db.session.commit()


def _apply_pool_and_claims(rows, users):
    """公共池 / 锁定 / 认领审批的示例（复用服务层，产生真实流水）。"""
    gm = users["10001"]

    # 1) 释放一家到公共池（走服务层：写归属流水 + 清 dept_id，D66 口径）
    released = rows["012"]
    if released.pool_status == pool_rules.PRIVATE:
        flow.release(released, actor=gm, reason="LONG_NO_DEAL", note="示例：长期未成交")

    # 2) 公共池里再造一家「待审批认领」的客户
    pending_customer = _ensure_public_customer(
        "KH-DEMO-014", "承德市避暑山庄文旅发展有限公司")
    existing = CustomerClaim.query.filter_by(
        customer_id=pending_customer.id, status="pending").first()
    if existing is None and pending_customer.claim_status != pool_rules.CLAIM_STATUS_PENDING:
        flow.claim(pending_customer, users["10032"], actor=users["10032"], reason="测试认领理由", followup_plan="测试跟进计划")

    # 3) 一家被总经理锁定（从公共池里挑）
    locked_customer = _ensure_public_customer(
        "KH-DEMO-015", "邯郸市丛台区鑫源商贸有限公司")
    if locked_customer.pool_status == pool_rules.PUBLIC:
        flow.lock(locked_customer, actor=gm, reason="KEY_ACCOUNT")

    # 4) 一条已通过的认领：公共池 → 员工私有（验证「认领后部门跟认领人」）
    claimed = _ensure_public_customer(
        "KH-DEMO-016", "张家口市坝上草原食品有限公司")
    if claimed.pool_status == pool_rules.PUBLIC and claimed.owner_id is None \
            and claimed.claim_status != pool_rules.CLAIM_STATUS_PENDING:
        claim_row = flow.claim(claimed, users["10041"], actor=users["10041"], reason="测试认领理由", followup_plan="测试跟进计划")
        if getattr(claim_row, "id", None) is not None:
            flow.approve_claim(claim_row, True, actor=gm)


def _ensure_public_customer(customer_no, name):
    row = Customer.query.filter_by(customer_no=customer_no).first()
    if row is None:
        row = Customer(customer_no=customer_no, name=name)
        db.session.add(row)
    row.name = name
    row.std_name = name_key(name)
    row.type = "企业客户"
    row.stage = rules.STAGE_DEFAULT
    row.level = "C"
    row.status = rules.CUSTOMER_STATUS_DEFAULT
    row.region = "河北省"
    row.owner_id = None
    row.owner_name = None
    row.dept_id = None
    row.pool_status = pool_rules.PUBLIC
    row.claim_status = pool_rules.CLAIM_STATUS_NONE
    row.release_reason = "OTHER"
    row.is_deleted = False
    db.session.commit()
    return db.session.get(Customer, row.id)


def _matrix(users, rows):
    """用真实的范围函数算一遍「每个账号应该看到什么」。"""
    sample_dept3 = rows["009"]          # 销售三部客户，用作"外部门客户"探针
    ctxs = {k: build_permission_context(u) for k, u in users.items()}
    all_private = Customer.query.filter(
        Customer.pool_status == pool_rules.PRIVATE,
        Customer.is_deleted.is_(False)).count()

    result = []
    for username in ("admin", "10001", "10011", "10012", "10013",
                     "10021", "10031", "10041"):
        user = User.query.filter_by(username=username).first()
        if user is None:
            continue
        ctx = ctxs.get(username) or build_permission_context(user)
        visible = customer_query(ctx).all()
        nos = sorted(c.customer_no.replace("KH-DEMO-", "") for c in visible)
        result.append({
            "username": username,
            "role": getattr(getattr(user, "role", None), "name", "-"),
            "dept": getattr(getattr(user, "dept", None), "name", "-") or "-",
            "visible": nos,
            "count": len(nos),
            "all_private": all_private,
            "can_see_dept3_detail": customer_visible(sample_dept3, ctx),
            "can_edit_dept3": can_edit_customer(sample_dept3, ctx),
            "can_edit_own": can_edit_customer(
                next((c for c in visible if c.owner_id == user.id), sample_dept3), ctx),
            "public_visible": bool(customer_visible(
                _public_probe(rows), ctx)),
        })
    return result


def _public_probe(rows):
    row = Customer.query.filter_by(customer_no="KH-DEMO-014").first()
    return row


def _print_matrix(m):
    header = f"{'账号':<8}{'角色':<10}{'部门':<10}{'可见私有':>8}  {'全部私有':>8}  {'看他部门详情':<12}{'可编辑他部门':<12}{'看公共池':<8}"
    print("\n" + header)
    print("-" * len(header))
    for r in m:
        print(f"{r['username']:<8}{r['role']:<10}{r['dept']:<10}"
              f"{r['count']:>8}  {r['all_private']:>8}  "
              f"{('可以' if r['can_see_dept3_detail'] else '不可以'):<12}"
              f"{('可以' if r['can_edit_dept3'] else '不可以'):<12}"
              f"{('可以' if r['public_visible'] else '不可以'):<8}")
    print("\n客户编号明细（可见私有客户）：")
    for r in m:
        print(f"  {r['username']:<8} {r['visible']}")


def _check(m):
    """把用户声明的口径写成断言，失败则返回非零退出码。"""
    by = {r["username"]: r for r in m}
    problems = []

    def expect(cond, msg):
        if not cond:
            problems.append(msg)

    expect(by["admin"]["count"] == by["admin"]["all_private"],
           "超管应看到全部私有客户")
    expect(by["10001"]["count"] == by["10001"]["all_private"],
           "总经理应看到全部私有客户（不受本部门限制）")
    expect(by["10001"]["can_see_dept3_detail"], "总经理应能打开其它部门客户详情")
    expect(by["10001"]["can_edit_dept3"], "总经理应能编辑其它部门客户")
    expect(by["admin"]["can_edit_dept3"],
           "超管参与业务且不受部门限制，应能编辑客户（2026-12-08 客户裁定）")
    expect(by["10011"]["count"] <= 4, "一部经理只应看到本部门（最多 4 家）客户")
    expect(by["10011"]["can_edit_dept3"] is False, "一部经理不应能编辑三部客户")
    expect("006" in by["10021"]["visible"],
           "员工应通过协办看到其它部门的客户（DEMO-006）")
    expect("005" not in by["10021"]["visible"],
           "员工不应看到未协办、未负责的其它部门客户（DEMO-005）")
    expect(by["10041"]["can_edit_dept3"], "员工应能编辑自己负责的客户")
    for r in m:
        expect(r["public_visible"], f"{r['username']} 应能看到公共池（销售条线）")

    if problems:
        print("\n权限自检：发现问题")
        for p in problems:
            print(f"  [FAIL] {p}")
        return 1
    print("\n权限自检：全部通过 [OK]")
    return 0


def main():
    app = create_app()
    with app.app_context():
        init_db()
        depts = _apply_depts()
        _apply_permissions(depts)
        _rename_legacy_accounts()
        users = _apply_users(depts)
        rows = _apply_customers(users)
        _apply_coowners(rows, users)
        _apply_followups(rows, users)
        _apply_pool_and_claims(rows, users)

        print("\n示例数据已就绪（客户编号前缀 KH-DEMO-，密码 123456）：")
        print("  部门：销售一部 / 销售二部 / 销售三部")
        print("  销售条线白名单已设为这三个部门（系统设置 → crm_sales_depts）：")
        print("    其它部门（综合部/生产部/技术部/工程部）的账号看不到客户数据与公共池")
        print("  CRM 能力始终开启：公共池 / 认领审批 / 进展看板 / 客户关系智能体可用")
        print("  工号即登录名：10001（总经理）、10011~10013（部门经理）、"
              "10021/10022、10031/10032、10041/10042（员工）")
        print("  客户：12 家私有 + 公共池（含 1 条待审批认领、1 家锁定、1 条已通过认领）")

        matrix = _matrix(users, rows)
        _print_matrix(matrix)
        return _check(matrix)


if __name__ == "__main__":
    sys.exit(main())
