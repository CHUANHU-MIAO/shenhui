"""演示数据预置：只在空的演示库里执行一次，业务代码零改动。

数据全部相对「今天」生成，所以不管哪天打开演示链接，
到期色阶（紧急 / 临期 / 正常 / 已过期）都能看到真实效果。
本文件只写演示库（./runtime），不触碰正式库 D:\\shenhui。
"""
from datetime import date, datetime, timedelta
from pathlib import Path

from config import MODULE_KEYS
from extensions import db
from models import (
    Attachment, Contract, ContractStatusLog, Customer, CustomerContact,
    CustomerFollowup, Dept, ExpiryItem, OpLog, Permission, Role, User,
    get_setting, set_setting,
)

ASSET_DIR = Path(__file__).resolve().parent / "demo_assets" / "raw"

DEMO_PASSWORD = "demo123"


def _dept(name):
    return Dept.query.filter_by(name=name).first()


def _role(name):
    return Role.query.filter_by(name=name).first()


def _attach(biz_type, biz_id, asset, display_name, uploader, dept_name, days_ago=3):
    """把预置素材登记成一条正式附件记录（文件落盘 + 入库）。"""
    from config import UPLOAD_DIR
    import uuid

    src = ASSET_DIR / asset
    if not src.exists():
        return None
    ext = src.suffix.lower().lstrip(".")
    mime = "text/plain" if ext in {"txt", "csv"} else "image/jpeg"
    folder = {"contract": "合同文件", "expiry": "资质证照", "customer": "客户资料"}.get(
        biz_type, "其他"
    )
    rel = f"{dept_name}/{date.today().year}年度/{folder}/{uuid.uuid4().hex}.{ext}"
    target = Path(UPLOAD_DIR) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(src.read_bytes())

    att = Attachment(
        biz_type=biz_type,
        biz_id=biz_id,
        original_name=display_name,
        storage_path=rel,
        size=target.stat().st_size,
        mime=mime,
        uploader_id=uploader.id,
        uploader_name=uploader.real_name,
        created_at=datetime.now() - timedelta(days=days_ago),
    )
    db.session.add(att)
    return att


def ensure_admin():
    """演示统一以超管身份进入：免改密、角色固定为超级管理员。"""
    admin = User.query.filter_by(username="admin").first()
    if admin is None:
        return False
    super_role = _role("超级管理员")
    if super_role is not None:
        admin.role_id = super_role.id
    if not admin.dept_id:
        dept = _dept("综合部")
        admin.dept_id = dept.id if dept else None
    admin.must_change_password = False
    admin.status = "启用"
    admin.set_password(DEMO_PASSWORD)
    db.session.commit()
    return True


# 演示用部门权限矩阵：让切换账号后菜单与按钮真的不一样（只写演示库）
# 元组含义：(允许的查看, 允许的编辑)；缺省模块 = 该部门不可见
DEMO_PERMISSIONS = {
    "综合部": {
        "contract": ("view", "edit"), "expiry": ("view", "edit"),
        "customer": ("view", "edit"), "dept": ("view", "edit"),
    },
    "生产部": {
        "contract": ("view",), "expiry": ("view", "edit"),
    },
    "技术部": {
        "contract": ("view", "edit"), "expiry": ("view", "edit"),
        "customer": ("view",), "dept": ("view", "edit"),
    },
    "工程部": {
        "contract": ("view",), "expiry": ("view",),
    },
}


def ensure_demo_permissions():
    """把演示库权限矩阵对齐到预置差异。

    启动时调用一次（重启即可还原）；演示期间访客可在「部门与权限」页现场开关，
    也可点「恢复演示默认」调用本函数即时还原。此函数只写演示库，正式系统不调用。
    """
    for dept_name, mods in DEMO_PERMISSIONS.items():
        dept = _dept(dept_name)
        if dept is None:
            continue
        for module in MODULE_KEYS:
            allowed_actions = mods.get(module, ())
            for action, allowed in (
                ("view", "view" in allowed_actions),
                ("edit", "edit" in allowed_actions),
            ):
                row = Permission.query.filter_by(
                    dept_id=dept.id, module=module, action=action
                ).first()
                if row is None:
                    db.session.add(Permission(
                        dept_id=dept.id, module=module, action=action, allowed=allowed,
                    ))
                else:
                    row.allowed = allowed
    db.session.commit()
    return len(DEMO_PERMISSIONS)


def seed():
    if get_setting("demo_seeded") == "1":
        return "skip"

    today = date.today()
    dept_all = _dept("综合部")
    dept_prod = _dept("生产部")
    dept_tech = _dept("技术部")
    if dept_all is None:
        return "no-dept"

    # ---------------------------------------------------------------- 账号
    admin = User.query.filter_by(username="admin").first()
    if admin:
        admin.must_change_password = False

    people = [
        ("demo", "马立亚", "部门管理员", dept_all.id, "demo@shenhui.local"),
        ("lijing", "李静", "合同经办", dept_all.id, ""),
        ("wangqiang", "王强", "普通成员", dept_prod.id, ""),
        ("zhaomin", "赵敏", "部门管理员", dept_tech.id if dept_tech else dept_all.id, ""),
    ]
    users = {}
    for username, real_name, role_name, dept_id, email in people:
        u = User.query.filter_by(username=username).first()
        if u is None:
            u = User(
                username=username,
                real_name=real_name,
                role_id=_role(role_name).id,
                dept_id=dept_id,
                email=email,
                must_change_password=False,
            )
            u.set_password(DEMO_PASSWORD)
            db.session.add(u)
        users[username] = u
    db.session.flush()
    demo = users["demo"]

    # ---------------------------------------------------------------- 客户
    # 编号 / 名称 / 信用代码 / 类型 / 行业 / 地区 / 等级 / 状态 / 地址 / 备注 / 联系人 / 职务 / 电话
    customers_spec = [
        ("KH-2026-001", "河北中科新材料有限公司", "91130101MA07T9K21C", "企业",
         "新材料", "石家庄", "A", "合作中", "石家庄市循环化工园区化工南路 6 号",
         "年度框架客户，A-17 中间体主要采购方", "张建国", "采购总监", "138****6721"),
        ("KH-2026-002", "邯郸市恒源包装制品有限公司", "91130402MA08H2LQ7X", "企业",
         "包装印刷", "邯郸", "B", "合作中", "邯郸市复兴区工业路 22 号",
         "编织袋、纸塑袋供应商，账期 30 天", "刘卫东", "销售经理", "139****3385"),
        ("KH-2026-003", "唐山三友化工股份有限公司", "91130200104752361K", "企业",
         "基础化工", "唐山", "A", "合作中", "唐山市南堡开发区三友路 1 号",
         "大宗原料长期供应，年度合同", "赵海涛", "供应链部长", "135****9027"),
        ("KH-2026-004", "沧州大化集团有限责任公司", "91130900106623014B", "企业",
         "化工", "沧州", "B", "合作中", "沧州市运河区永济东路 15 号",
         "技改项目合作方，付款节点需盯", "孙立群", "项目经理", "137****5518"),
        ("KH-2026-005", "石家庄正定新区热力公司", "91130192MA09K7T65D", "政府/事业单位",
         "公用事业", "石家庄", "C", "合作中", "石家庄市正定新区正无路 8 号",
         "蒸汽供应，按月结算", "周敏", "综合部", "136****4402"),
        ("KH-2026-006", "山东蓝帆新材料有限公司", "91370300MA3C1N8Q6T", "企业",
         "新材料", "淄博", "B", "合作中", "淄博市临淄区齐鲁化学工业区",
         "复配助剂 P-7 稳定采购，季度定价", "陈锋", "采购主管", "133****7719"),
        ("KH-2026-007", "天津渤天化工有限责任公司", "91120116103621478K", "企业",
         "基础化工", "天津", "B", "潜在客户", "天津市滨海新区南港工业区",
         "溶剂年度框架正在询价，尚未签约", "吴桐", "商务经理", "138****2046"),
        ("KH-2026-008", "河南心连心深冷能源股份有限公司", "91410700MA40YQ8L2M", "企业",
         "化肥化工", "新乡", "C", "已终止", "新乡市经济技术开发区",
         "液氮配送合同提前终止，待复盘流失原因", "李文博", "供应科长", "137****8830"),
        ("KH-2026-009", "保定天威薄膜科技有限公司", "91130605MA09QF3X8P", "企业",
         "新材料", "保定", "B", "合作中", "保定市高新区朝阳北大街 1898 号",
         "薄膜级助剂试供货，小批量转年度", "郑晓宇", "技术总监", "135****6692"),
        ("KH-2026-010", "山西阳煤丰喜肥业有限责任公司", "91140800731920388D", "企业",
         "化肥", "运城", "C", "合作中", "运城市盐湖区禹都经济开发区",
         "催化剂年度采购，验收周期较长", "董建军", "设备部长", "139****1157"),
    ]
    cust = {}
    for (no, name, code, ctype, industry, region, level, status, addr,
         remark, contact, position, phone) in customers_spec:
        c = Customer.query.filter_by(customer_no=no).first()
        if c is None:
            c = Customer(
                customer_no=no, name=name, credit_code=code, type=ctype,
                industry=industry, region=region, level=level, status=status,
                owner_id=demo.id, owner_name=demo.real_name, dept_id=dept_all.id,
                address=addr, remark=remark,
                created_at=datetime.now() - timedelta(days=120),
            )
            db.session.add(c)
            db.session.flush()
            db.session.add(CustomerContact(
                customer_id=c.id, name=contact, position=position,
                phone=phone, email="", is_primary=True,
            ))
        cust[no] = c
    db.session.flush()

    # ---------------------------------------------------------------- 客户跟进
    followups = [
        ("KH-2026-001", 12, "电话", "确认 12 月发货计划，对方要求提前 5 天备货。", 2),
        ("KH-2026-003", 6, "拜访", "年度合同续签沟通，价格按上年度下调 1.5%。", 4),
        ("KH-2026-004", 20, "微信", "催收技改项目第二期进度款，对方称月底走流程。", 6),
        ("KH-2026-002", 30, "电话", "包装袋新样稿已发对方打样，等回样确认。", -3),
        ("KH-2026-006", 9, "电话", "P-7 季度价格沟通，对方希望锁定到明年一季度。", 5),
        ("KH-2026-007", 15, "拜访", "溶剂框架首次报价已提交，等对方比价结果。", 3),
        ("KH-2026-009", 24, "微信", "试供货第二批检测合格，讨论年度框架条款。", 8),
        ("KH-2026-010", 40, "电话", "催化剂验收资料补齐，准备走付款流程。", -1),
    ]
    for no, ago, way, content, next_in in followups:
        c = cust[no]
        if CustomerFollowup.query.filter_by(
            customer_id=c.id, follow_date=today - timedelta(days=ago)
        ).first() is None:
            db.session.add(CustomerFollowup(
                customer_id=c.id,
                follow_date=today - timedelta(days=ago),
                way=way,
                content=content,
                next_date=today + timedelta(days=next_in),
                owner_id=demo.id,
                owner_name=demo.real_name,
                created_at=datetime.now() - timedelta(days=ago),
            ))

    # ---------------------------------------------------------------- 合同
    # 编号 / 名称 / 客户 / 对方单位 / 类型 / 金额 / 签约前N天 / 生效前N天 / 到期还有N天 / 状态 / 地区
    contracts_spec = [
        ("HT-2026-0412", "精制级化工中间体 A-17 产品销售合同", "KH-2026-001",
         "河北中科新材料有限公司", "销售合同", 1286000, 6, 360, 5, "active", "石家庄"),
        ("HT-2026-0408", "包装材料年度采购合同", "KH-2026-002",
         "邯郸市恒源包装制品有限公司", "采购合同", 486500, 29, 25, 173, "active", "邯郸"),
        ("HT-2026-0375", "大宗化工原料年度采购合同", "KH-2026-003",
         "唐山三友化工股份有限公司", "采购合同", 2340000, 210, 330, 18, "active", "唐山"),
        ("HT-2026-0331", "生产装置技术改造服务合同", "KH-2026-004",
         "沧州大化集团有限责任公司", "销售合同", 760000, 300, 400, -12, "active", "沧州"),
        ("HT-2026-0298", "蒸汽供应与计量服务合同", "KH-2026-005",
         "石家庄正定新区热力公司", "采购合同", 158000, 150, 240, 120, "active", "石家庄"),
        ("HT-2026-0420", "成品仓储与装卸服务合同", None,
         "河北冀中物流有限公司", "采购合同", 96000, 3, 0, 400, "pending", "邢台"),
        ("HT-2025-0186", "2025 年度零星维修框架合同", "KH-2026-002",
         "邯郸市恒源包装制品有限公司", "采购合同", 62000, 420, 500, -60, "archived", "邯郸"),
        ("HT-2026-0431", "A-17 中间体季度补充协议", "KH-2026-001",
         "河北中科新材料有限公司", "销售合同", 326000, 11, 10, 2, "active", "石家庄"),
        ("HT-2026-0392", "复配助剂 P-7 采购合同", "KH-2026-006",
         "山东蓝帆新材料有限公司", "采购合同", 218000, 48, 45, 45, "active", "淄博"),
        ("HT-2026-0358", "工业级溶剂年度框架合同", "KH-2026-007",
         "天津渤天化工有限责任公司", "采购合同", 965000, 75, 70, 62, "active", "天津"),
        ("HT-2026-0274", "液氮供应与配送服务合同", "KH-2026-008",
         "河南心连心深冷能源股份有限公司", "采购合同", 142000, 130, 125, -25, "terminated", "新乡"),
        ("HT-2026-0211", "薄膜级助剂试供货协议", "KH-2026-009",
         "保定天威薄膜科技有限公司", "销售合同", 88000, 160, 155, 210, "active", "保定"),
        ("HT-2026-0440", "催化剂年度采购合同", "KH-2026-010",
         "山西阳煤丰喜肥业有限责任公司", "采购合同", 372000, 4, 2, 8, "active", "运城"),
        ("HT-2026-0198", "2026 年度危废处置服务合同", None,
         "河北衡水环保科技有限公司", "采购合同", 134000, 190, 185, 300, "pending", "衡水"),
    ]
    con = {}
    for (no, name, cno, cp, ctype, amount, sign_ago, start_ago, end_in,
         status, region) in contracts_spec:
        c = Contract.query.filter_by(contract_no=no).first()
        if c is None:
            c = Contract(
                contract_no=no, name=name,
                customer_id=cust[cno].id if cno else None,
                counterparty=cp, type=ctype, amount=amount,
                sign_date=today - timedelta(days=sign_ago),
                start_date=today - timedelta(days=start_ago),
                end_date=today + timedelta(days=end_in),
                status=status, region=region,
                owner_id=demo.id, owner_name=demo.real_name, dept_id=dept_all.id,
                remark="已履行完毕，归档留存。" if status == "archived" else "",
                created_at=datetime.now() - timedelta(days=min(sign_ago, 220)),
            )
            db.session.add(c)
            db.session.flush()
            db.session.add(ContractStatusLog(
                contract_id=c.id, from_status=None, to_status="pending",
                operator_id=demo.id, operator_name=demo.real_name,
                created_at=datetime.now() - timedelta(days=sign_ago),
            ))
            if status != "pending":
                db.session.add(ContractStatusLog(
                    contract_id=c.id, from_status="pending", to_status=status,
                    operator_id=demo.id, operator_name=demo.real_name,
                    created_at=datetime.now() - timedelta(days=max(sign_ago - 1, 0)),
                ))
        con[no] = c
    db.session.flush()

    # ---------------------------------------------------------------- 时效文件
    # 编号 / 名称 / 类别 / 发证机构 / 发证前N天 / 到期还有N天(None=长期) / 申报说明
    expiry_spec = [
        ("SX-2026-001", "营业执照（副本）", "企业资质", "邯郸市肥乡区市场监督管理局",
         4300, None, "每年 1 月 1 日至 6 月 30 日完成工商年报公示，主体信息如有变更须先办变更登记。"),
        ("SX-2026-002", "危险化学品经营许可证", "企业资质", "邯郸市应急管理局",
         780, 7, "有效期届满前 3 个月提出换证申请，经营品种、储存设施与经营范围本次均不变；需附上一周期无行政处罚情况说明。"),
        ("SX-2026-003", "质量管理体系认证证书 ISO 9001", "荣誉资质", "北京中化联合认证有限公司",
         890, 26, "三年有效期届满需做再认证审核，提前 2 个月联系认证机构排审核计划，准备近一年内部审核与管理评审记录。"),
        ("SX-2026-004", "排污许可证", "企业资质", "邯郸市生态环境局",
         400, 180, ""),
        ("SX-2026-005", "高新技术企业证书", "荣誉资质", "河北省科学技术厅",
         1400, -20, ""),
        ("SX-2026-006", "安全生产许可证", "企业资质", "河北省应急管理厅",
         620, 45, "有效期届满前 3 个月办理延期，需提供有效期内安全评价报告与主要负责人安全资格证。"),
        ("SX-2026-007", "环境管理体系认证 ISO 14001", "荣誉资质", "北京中化联合认证有限公司",
         510, 92, ""),
        ("SX-2026-008", "实用新型专利证书（一种精馏塔回流装置）", "专利证书", "国家知识产权局",
         900, None, ""),
        ("SX-2026-009", "危险化学品登记证", "企业资质", "河北省危险化学品登记中心",
         350, -5, ""),
    ]
    exp = {}
    for (no, name, category, issuer, issue_ago, end_in, note) in expiry_spec:
        e = ExpiryItem.query.filter_by(item_no=no).first()
        if e is None:
            e = ExpiryItem(
                item_no=no, name=name, category=category, issuer=issuer,
                issue_date=today - timedelta(days=issue_ago),
                expiry_date=None if end_in is None else today + timedelta(days=end_in),
                dept_id=dept_all.id, owner_id=demo.id, owner_name=demo.real_name,
                status="有效", remark="", apply_note=note,
                created_at=datetime.now() - timedelta(days=min(issue_ago, 400)),
            )
            db.session.add(e)
            db.session.flush()
        exp[no] = e
    db.session.flush()

    # ---------------------------------------------------------------- 固定附件
    # 合同原件
    _attach("contract", con["HT-2026-0412"].id, "01_contract_sales.jpg",
            "产品销售合同_河北中科_扫描件.jpg", demo, "综合部", days_ago=6)
    _attach("contract", con["HT-2026-0408"].id, "02_contract_purchase.jpg",
            "包装材料采购合同_恒源包装_盖章页.jpg", demo, "综合部", days_ago=29)
    # 证照原件（有申报说明的档案 → 列表出现「AI 辅助申报」按钮）
    _attach("expiry", exp["SX-2026-001"].id, "03_license_business.jpg",
            "营业执照_副本扫描件.jpg", demo, "综合部", days_ago=410)
    _attach("expiry", exp["SX-2026-002"].id, "04_license_hazchem.jpg",
            "危险化学品经营许可证_扫描件.jpg", demo, "综合部", days_ago=160)
    _attach("expiry", exp["SX-2026-003"].id, "05_cert_iso9001.jpg",
            "ISO9001 证书_扫描件.jpg", demo, "综合部", days_ago=95)
    _attach("expiry", exp["SX-2026-006"].id, "03_license_business.jpg",
            "安全生产许可证_扫描件.jpg", demo, "综合部", days_ago=120)
    # 这一条用「申报说明附件」而不是文本字段，演示两种输入方式
    _attach("expiry", exp["SX-2026-005"].id, "05_cert_iso9001.jpg",
            "高新技术企业证书_扫描件.jpg", demo, "综合部", days_ago=380)
    _attach("expiry", exp["SX-2026-005"].id, "06_declare_note.txt",
            "高新技术企业证书_换证申报说明.txt", demo, "综合部", days_ago=30)
    # 只有原件、没有申报说明 → 不显示按钮
    _attach("expiry", exp["SX-2026-004"].id, "04_license_hazchem.jpg",
            "排污许可证_扫描件.jpg", demo, "综合部", days_ago=80)
    _attach("expiry", exp["SX-2026-009"].id, "03_license_business.jpg",
            "危险化学品登记证_扫描件.jpg", demo, "综合部", days_ago=60)

    # ---------------------------------------------------------------- 操作日志
    log_spec = [
        ("登录", "用户", "admin", "演示数据初始化，免登录进入工作台", 0),
        ("登记合同", "合同", "HT-2026-0412", "登记 A-17 产品销售合同并上传扫描件", 6),
        ("登记合同", "合同", "HT-2026-0408", "登记包装材料年度采购合同", 29),
        ("上传附件", "时效文件", "SX-2026-002", "危险化学品经营许可证_扫描件.jpg", 12),
        ("修改状态", "合同", "HT-2026-0375", "待签署 → 履行中", 9),
        ("登记跟进", "客户", "KH-2026-003", "年度合同续签沟通", 6),
        ("导出", "合同台账", "—", "导出合同台账 Excel", 3),
        ("登记跟进", "客户", "KH-2026-007", "溶剂框架首次报价已提交", 1),
    ]
    for action, obj_type, obj_id, detail, ago in log_spec:
        db.session.add(OpLog(
            operator="马立亚" if action != "登录" else "系统管理员",
            action=action, object_type=obj_type, object_id=obj_id,
            detail=detail, ip="10.0.12.36", result="成功",
            created_at=datetime.now() - timedelta(days=ago),
        ))

    # ---------------------------------------------------------------- 设置
    set_setting("unit_name", "金方砖")
    set_setting("system_name", "综合业务管理平台")
    set_setting("remind_w1", "10")
    set_setting("remind_w2", "3")
    # 演示环境不保留任何 API 密钥，也不启用外部 AI 调用
    set_setting("ai_enabled", "0")
    set_setting("ai_api_key", "")
    set_setting("ai_model", "deepseek-chat")
    set_setting("demo_seeded", "1")

    db.session.commit()
    return "seeded"
