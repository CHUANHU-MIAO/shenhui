"""演示数据：部门、测试账号、客户、供应商、档案。

用法（在 shenhui_app 目录下执行）：
    py -3.14 scripts/seed_demo.py            # 幂等补齐（已存在的跳过）
    py -3.14 scripts/seed_demo.py --reset    # 先删本脚本造的数据再重建

约定：
- 所有演示业务数据的 remark 以 "[demo]" 开头，清理只按这个标记走，不碰真实数据；
- 账号统一密码 123456、不强制改密，用户名固定，便于反复登录验证；
- 编号用 9xxx 段（KH-2026-9001、HT-2026-9001…），避开业务正常递增区间。
"""
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, BASE)

from app import create_app  # noqa: E402
from config import DEPT_MANAGER, GENERAL_MANAGER, STAFF, SUPER_ADMIN  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerClaim,  # noqa: E402
                    CustomerContact, CustomerFollowup, CustomerRelation,
                    CustomerTransfer, Dept, Permission, Role,
                    Supplier, User, set_setting)

TAG = "[demo]"
PASSWORD = "123456"
TODAY = date.today()

# (用户名, 姓名, 部门, 角色)：角色只有四个，身份（经理/总经理）由角色决定
ACCOUNTS = [
    ("gm01", "张总", "综合部", GENERAL_MANAGER),
    ("mgr01", "李国强", "销售一部", DEPT_MANAGER),
    ("mgr02", "王海燕", "销售二部", DEPT_MANAGER),
    ("sales01", "陈志远", "销售一部", STAFF),
    ("sales02", "刘敏", "销售一部", STAFF),
    ("sales03", "赵鹏", "销售二部", STAFF),
    ("sales04", "孙晓雯", "销售二部", STAFF),
    ("fin01", "周立", "财务部", STAFF),
    ("view01", "吴静", "技术部", STAFF),
]

# (名称, 客户类型, 类型枚举, 地区, 等级, 行业, 信用代码尾号, 归属, 池, 认领状态)
CUSTOMERS = [
    ("河北华信建设集团有限公司", "企业", "enterprise", "石家庄", "A", "建筑工程", "1001", "sales01", "private", ""),
    ("邯郸市恒泰路桥工程有限公司", "企业", "enterprise", "邯郸", "A", "市政交通", "1002", "sales01", "private", ""),
    ("石家庄城投置业有限公司", "企业", "enterprise", "石家庄", "B", "房地产开发", "1003", "sales02", "private", ""),
    ("河北中泰环保科技有限公司", "企业", "enterprise", "保定", "B", "环保工程", "1004", "sales02", "private", ""),
    ("唐山港汇物流有限公司", "企业", "enterprise", "唐山", "C", "仓储物流", "1005", "sales03", "private", ""),
    ("廊坊恒盛新材料有限公司", "企业", "enterprise", "廊坊", "B", "新材料", "1006", "sales03", "private", ""),
    ("沧州渤海石化工程有限公司", "企业", "enterprise", "沧州", "A", "石油化工", "1007", "sales04", "private", ""),
    ("邢台建工集团有限公司", "企业", "enterprise", "邢台", "B", "建筑工程", "1008", "sales04", "private", ""),
    ("河北润泽水务投资有限公司", "企业", "enterprise", "衡水", "C", "水利水务", "1009", "mgr01", "private", ""),
    ("张家口新能源开发有限公司", "企业", "enterprise", "张家口", "B", "新能源", "1010", "mgr01", "private", ""),
    ("秦皇岛海天装饰工程有限公司", "企业", "enterprise", "秦皇岛", "C", "装饰装修", "1011", "mgr02", "private", ""),
    ("河北鑫源机电设备有限公司", "企业", "enterprise", "石家庄", "C", "机电安装", "1012", "mgr02", "private", ""),
    ("承德避暑山庄文旅发展有限公司", "企业", "enterprise", "承德", "B", "文化旅游", "1013", "sales01", "private", ""),
    ("保定长城汽车零部件有限公司", "企业", "enterprise", "保定", "A", "汽车零部件", "1014", "sales02", "private", ""),
    ("雄安新区绿色建材有限公司", "企业", "enterprise", "雄安新区", "B", "建筑材料", "1015", "sales03", "private", ""),
    ("邯郸市肥乡区住房和城乡建设局", "政府/事业单位", "government", "邯郸", "A", "政府机构", "2001", "sales01", "private", ""),
    ("邯郸市永年区交通运输局", "政府/事业单位", "government", "邯郸", "B", "政府机构", "2002", "sales02", "private", ""),
    ("石家庄市裕华区教育局", "政府/事业单位", "government", "石家庄", "B", "政府机构", "2003", "sales03", "private", ""),
    ("河北省水利规划设计研究院", "政府/事业单位", "government", "石家庄", "A", "科研设计", "2004", "mgr01", "private", ""),
    # 演示数据口径（D66）：pool 只决定「无主客户是否进公共池」；带主负责人的客户
    # 一律 private —— public 且带 owner/dept 在 V1.3 里是不存在的状态（§5.1），
    # 早前这两行就是那样造的，会让演示库自带 D66 残留。
    ("唐山市曹妃甸区发展和改革局", "政府/事业单位", "government", "唐山", "C", "政府机构", "2005", "mgr02", "private", ""),
    ("张建国", "个人", "individual", "邯郸", "C", "个人客户", "3001", "sales04", "private", ""),
    ("李慧敏", "个人", "individual", "石家庄", "C", "个人客户", "3002", "sales04", "private", ""),
    ("王振宇", "个人", "individual", "保定", "C", "个人客户", "3003", "", "public", ""),
    ("河北天元工程咨询有限公司", "企业", "enterprise", "石家庄", "B", "工程咨询", "1016", "", "public", "待审批"),
    ("河北鼎盛项目管理有限公司", "企业", "enterprise", "邯郸", "C", "项目管理", "1017", "", "public", "总经理锁定"),
]

# 阶段分布：客户不能全是「线索」，否则阶段漏斗/看板一眼假。
# 公共池客户固定停在线索（刚释放/未认领的客户不会已经成交）。
STAGE_PLAN = ("成交", "意向", "意向", "线索", "流失", "成交", "线索", "意向",
              "成交", "停业", "线索", "意向", "成交", "流失", "线索")


def stage_for(idx, pool):
    if pool != "private":
        return "线索"
    return STAGE_PLAN[(idx - 1) % len(STAGE_PLAN)]


SUPPLIERS = [
    ("河北勘察测绘院有限公司", "勘察测绘", "石家庄"),
    ("石家庄建科检测技术有限公司", "检测服务", "石家庄"),
    ("邯郸市宏图印务有限公司", "图文印制", "邯郸"),
    ("河北华通软件科技有限公司", "信息化服务", "石家庄"),
    ("北京中咨华宇环保技术有限公司", "环境评价", "北京"),
    ("河北正大工程监理有限公司", "工程监理", "保定"),
    ("唐山合力劳务服务有限公司", "劳务分包", "唐山"),
    ("河北恒信会计师事务所", "审计服务", "石家庄"),
]

def mark(text=""):
    return (TAG + " " + (text or "")).strip()


def reset():
    """只删本脚本造的数据，按 [demo] 标记与固定编号段定位。"""
    customer_ids = [c.id for c in Customer.query.filter(Customer.remark.like(TAG + "%"))]
    if customer_ids:
        CustomerClaim.query.filter(CustomerClaim.customer_id.in_(customer_ids)).delete(
            synchronize_session=False)
        CustomerTransfer.query.filter(CustomerTransfer.customer_id.in_(customer_ids)).delete(
            synchronize_session=False)
        CustomerFollowup.query.filter(
            CustomerFollowup.customer_id.in_(customer_ids)).delete(synchronize_session=False)
        CustomerContact.query.filter(
            CustomerContact.customer_id.in_(customer_ids)).delete(synchronize_session=False)
    if customer_ids:
        Customer.query.filter(Customer.id.in_(customer_ids)).delete(synchronize_session=False)

    # 档案管理工作台演示数据（附件/分享引用 users 与附件，先清）
    from models import Archive, Attachment, FileShare
    archive_ids = [a.id for a in Archive.query.filter(Archive.remark.like(TAG + "%"))]
    if archive_ids:
        att_ids = [a.id for a in Attachment.query.filter(
            Attachment.biz_type == "archive", Attachment.biz_id.in_(archive_ids))]
        if att_ids:
            FileShare.query.filter(FileShare.attachment_id.in_(att_ids)).delete(
                synchronize_session=False)
            Attachment.query.filter(Attachment.id.in_(att_ids)).delete(
                synchronize_session=False)
        Archive.query.filter(Archive.id.in_(archive_ids)).delete(
            synchronize_session=False)
    demo_user_ids = [u.id for u in User.query.filter(
        User.username.in_([a[0] for a in ACCOUNTS])).all()]
    if demo_user_ids:
        Dept.query.filter(Dept.leader_id.in_(demo_user_ids)).update(
            {Dept.leader_id: None}, synchronize_session=False)

    Supplier.query.filter(Supplier.remark.like(TAG + "%")).delete(synchronize_session=False)
    User.query.filter(User.username.in_([a[0] for a in ACCOUNTS])).delete(
        synchronize_session=False)
    db.session.commit()


def dept_of(name, sort):
    from domain import dept_perms

    row = Dept.query.filter_by(name=name).first()
    if not row:
        # 类型按名字猜，演示数据里也能看到部门类型/模板的效果
        row = Dept(name=name, sort=sort, dept_type=dept_perms.infer_type(name))
        db.session.add(row)
        db.session.flush()
    elif not row.dept_type:
        row.dept_type = dept_perms.infer_type(name)
    return row


def role_of(name):
    row = Role.query.filter_by(name=name).first()
    if not row:
        row = Role(name=name)
        db.session.add(row)
        db.session.flush()
    return row


def main():
    app = create_app()
    with app.app_context():
        reset()

        # ---- 部门 ----
        depts = {}
        for i, name in enumerate(["综合部", "销售一部", "销售二部", "财务部",
                                  "技术部", "生产部", "工程部"], 1):
            depts[name] = dept_of(name, i)

        # ---- 账号 ----
        users = {}
        super_role = role_of(SUPER_ADMIN)
        for username, real_name, dept_name, role_name in ACCOUNTS:
            u = User(username=username, real_name=real_name,
                     dept_id=depts[dept_name].id, role_id=role_of(role_name).id,
                     email="%s@example.com" % username, status="启用",
                     must_change_password=False,
                     is_dept_manager=(role_name == DEPT_MANAGER),
                     is_general_manager=(role_name == GENERAL_MANAGER))
            u.set_password(PASSWORD)
            db.session.add(u)
            users[username] = u
        db.session.flush()
        users["admin"] = User.query.filter_by(username="admin").first()
        from services import dept_leader_service as leader_svc
        leader_svc.sync_all_existing()
        db.session.flush()

        # ---- 权限：部门矩阵（技术部作为“只读部门”关掉编辑）----
        from cli.db_init import seed_department_permissions
        seed_department_permissions()
        db.session.flush()
        tech = depts["技术部"]
        for p in Permission.query.filter_by(dept_id=tech.id).all():
            if p.action == "edit":
                p.allowed = False
        fin = depts["财务部"]
        for p in Permission.query.filter_by(dept_id=fin.id, module="customer").all():
            p.allowed = False
        db.session.flush()

        # ---- 客户 ----
        customers = []
        for idx, (name, ctype, ctype_key, region, level, industry, tail,
                  owner, pool, claim) in enumerate(CUSTOMERS, 1):
            owner_user = users.get(owner)
            row = Customer(
                customer_no="KH-%d-9%03d" % (TODAY.year, idx),
                name=name, credit_code="91130%s%08d" % (tail[:2], idx),
                type=ctype, customer_type=ctype_key, industry=industry,
                region=region, level=level, status="合作中",
                owner_id=owner_user.id if owner_user else None,
                owner_name=owner_user.real_name if owner_user else "",
                dept_id=owner_user.dept_id if owner_user else None,
                address="%s市辖区示例路 %d 号" % (region, 10 + idx),
                remark=mark("演示客户"),
                stage=stage_for(idx, pool),
                pool=pool, claim_status=claim,
            )
            db.session.add(row)
            customers.append(row)
        db.session.flush()

        # 成交客户要有最近成交日期，否则客户 360 的成交信息一片空
        for i, c in enumerate(customers):
            if c.stage == "成交":
                c.last_deal_date = TODAY - timedelta(days=20 + (i * 13) % 200)

        # 联系人
        for i, c in enumerate(customers):
            db.session.add(CustomerContact(
                customer_id=c.id, name="联系人%d" % (i + 1), position="项目负责人",
                phone="138%08d" % (10000000 + i), is_primary=True))

        # ---- 跟进（3 个客户故意长期未跟，触发停滞预警；阈值见下方 crm_stale_days）----
        stale = {0: 210, 5: 195, 11: 240}
        for i, c in enumerate(customers):
            gap = stale.get(i, 12 + (i * 7) % 40)
            last = TODAY - timedelta(days=gap)
            db.session.add(CustomerFollowup(
                customer_id=c.id, follow_date=last, way="电话",
                content="就项目推进计划与对方沟通，等待内部立项。",
                next_date=last + timedelta(days=15),
                owner_id=c.owner_id, owner_name=c.owner_name,
                created_at=datetime.now() - timedelta(days=gap)))
            c.last_followup_date = last
            # last_followup_at 只允许由 refresh_last_followup_times 维护
            # （治理口径，2026-12-16 评审检出 seed_demo 直写违规）
            from services.customer_service import refresh_last_followup_times as _rlf
            _rlf(c)
            if i % 4 == 0:
                db.session.add(CustomerFollowup(
                    customer_id=c.id, follow_date=last + timedelta(days=5),
                    way="上门", content="现场踏勘，确认资料清单与时间节点。",
                    owner_id=c.owner_id, owner_name=c.owner_name,
                    created_at=datetime.now() - timedelta(days=max(gap - 5, 1))))

        # ---- 认领审批单：claim_status='待审批' 的客户必须有真实待审批记录，
        # 否则「认领审批」列表空着而客户详情显示待审批，两边对不上 ----
        claimant = users["sales03"]
        for c in customers:
            if c.claim_status == "待审批":
                db.session.add(CustomerClaim(
                    customer_id=c.id, claimant_id=claimant.id,
                    claimant_name=claimant.real_name, status="pending",
                    reason="该客户与在建项目匹配，申请认领长期维护。"))

        # ---- 客户关联关系：有序客户对只存一条（customer_a_id < customer_b_id）----
        db.session.add(CustomerRelation(
            customer_a_id=customers[0].id, customer_b_id=customers[1].id,
            relation_desc="同一集团下属公司，项目报批材料互相引用。",
            created_by=users["sales01"].id))
        db.session.add(CustomerRelation(
            customer_a_id=customers[2].id, customer_b_id=customers[3].id,
            relation_desc="业主与总包关系，同属一个建设项目。",
            created_by=users["sales02"].id))

        # ---- 供应商 ----
        suppliers = []
        for i, (name, category, region) in enumerate(SUPPLIERS, 1):
            s = Supplier(supplier_no="GYS-%d-9%03d" % (TODAY.year, i), name=name,
                         credit_code="91131%09d" % (i * 37), contact="业务对接%d" % i,
                         phone="139%08d" % (20000000 + i),
                         address="%s示例大道 %d 号" % (region, i), region=region,
                         category=category, status="合作中",
                         owner_id=users["fin01"].id, owner_name=users["fin01"].real_name,
                         dept_id=users["fin01"].dept_id, remark=mark("演示供应商"))
            db.session.add(s)
            suppliers.append(s)
        db.session.flush()

        # ---- 销售一/二部为销售范围（CRM 能力始终开启，无 crm_enabled 开关） ----
        set_setting("crm_sales_depts", "%s,%s" % (depts["销售一部"].id, depts["销售二部"].id))
        # R5-3：停滞阈值基线默认 30 天（180 是意向阶段的回收候选期限，两者不是一回事）
        set_setting("crm_stale_days", "30")

        db.session.commit()

        from scripts.seed_archive_demo import seed_archives
        seed_archives(users)

        print("演示数据已生成：")
        print("  部门 %d 个、账号 %d 个（密码均为 %s）" % (
            Dept.query.count(), len(ACCOUNTS) + 1, PASSWORD))
        print("  客户 %d、供应商 %d、跟进 %d" % (
            Customer.query.count(), Supplier.query.count(),
            CustomerFollowup.query.count()))
        from models import Archive
        print("  档案 %d（档案管理入口 /archives）" % Archive.query.count())
        print("\n可用账号：")
        print("  %-10s %-8s %-10s %s" % ("用户名", "姓名", "部门", "身份"))
        print("  %-10s %-8s %-10s %s" % ("admin", "系统管理员", "综合部", "超级管理员"))
        for username, real_name, dept_name, role_name in ACCOUNTS:
            tag = "总经理" if role_name == GENERAL_MANAGER else (
                "部门经理" if role_name == DEPT_MANAGER else "员工")
            print("  %-10s %-8s %-10s %s" % (username, real_name, dept_name, tag))


if __name__ == "__main__":
    main()
