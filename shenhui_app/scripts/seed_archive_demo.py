"""档案管理工作台演示数据（幂等、只补缺失、不删除已有数据）。

用法（在 shenhui_app 目录下执行）::

    python scripts/seed_archive_demo.py

依赖已有的演示账号（seed_demo.py 创建的 gm01 / mgr01 / mgr02 / sales01-04 /
fin01 / view01 / admin）。档案文件通过 archive_service 写入，分类取
「基础字典 → 档案类别」的启用项，便于直接登录各账号核对权限：

* 员工：只看自己的档案；
* 部门经理：看本部门档案；
* 总经理 / 超级管理员：看全部；
* 档案管理对全部部门开放（财务部、技术部员工也可以上传/查看自己的档案）。
"""
import io
import os
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from werkzeug.datastructures import FileStorage  # noqa: E402

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models import Archive, Attachment, FileShare, User  # noqa: E402
from services import archive_service as svc  # noqa: E402
from services import dept_leader_service as leader_svc  # noqa: E402

TAG = "[demo]"
PASSWORD = "123456"

# (档案名称, 上传账号, 档案类别, 备注)
ARCHIVES = [
    ("演示档案-销售一部陈志远-荣誉证书", "sales01", "荣誉资质", "销售一部员工本人档案"),
    ("演示档案-销售一部陈志远-专利证书", "sales01", "专利证书", "销售一部员工本人档案"),
    ("演示档案-销售一部刘敏-企业资质", "sales02", "企业资质", "销售一部其他员工档案"),
    ("演示档案-销售二部赵鹏-荣誉证书", "sales03", "荣誉资质", "销售二部员工档案"),
    ("演示档案-销售二部孙晓雯-企业资质", "sales04", "企业资质", "销售二部员工档案"),
    ("演示档案-销售一部经理李国强-荣誉证书", "mgr01", "荣誉资质", "销售一部经理档案"),
    ("演示档案-销售二部经理王海燕-专利证书", "mgr02", "专利证书", "销售二部经理档案"),
    ("演示档案-财务部周立-企业资质", "fin01", "企业资质", "财务部员工档案（非销售部门）"),
    ("演示档案-技术部吴静-专利证书", "view01", "专利证书", "技术部员工档案（非销售部门）"),
]

EXPECTED_VISIBLE = {
    "sales01": 2, "sales02": 1, "sales03": 1, "sales04": 1,
    "mgr01": 4, "mgr02": 3, "fin01": 1, "view01": 1,
    "gm01": 9, "admin": 9,
}


def _pdf_bytes(title):
    safe = title.replace("(", "").replace(")", "")
    body = (
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 120]/Contents 4 0 R>>endobj\n"
        + b"4 0 obj<</Length 44>>stream\nBT /F1 12 Tf 20 60 Td ("
        + safe.encode("ascii", "ignore")
        + b") Tj ET\nendstream endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )
    return body


def seed_archives(users_by_name=None):
    """幂等补齐演示档案；返回本次新建数量。"""
    # 部门经理=部门负责人联动（如果历史账号还没联动上，这里一并补齐）
    leader_svc.sync_all_existing()
    db.session.commit()

    categories = {v for v, _label in svc.enabled_categories()}
    if not categories:
        raise SystemExit("档案类别字典为空，请先执行 init-db 或维护基础字典")
    users = users_by_name or {u.username: u for u in User.query.all()}
    created = 0
    archives_by_title = {}
    for title, username, category, remark in ARCHIVES:
        row = Archive.query.filter_by(title=title).first()
        if row is not None:
            archives_by_title[title] = row
            continue
        actor = users.get(username)
        if actor is None:
            print(f"跳过 {title}：账号 {username} 不存在（请先运行 seed_demo.py）")
            continue
        if category not in categories:
            # 分类被企业改名/停用时退回第一个启用类别，保证演示数据能写入
            category = sorted(categories)[0]
        form = {
            "title": title,
            "category": category,
            "remark": f"{TAG} {remark}",
        }
        fs = FileStorage(
            stream=io.BytesIO(_pdf_bytes(title)),
            filename=f"{title}.pdf",
            content_type="application/pdf",
        )
        try:
            arc = svc.create_archive(form, fs, actor)
        except svc.ArchiveError as exc:
            print(f"跳过 {title}：{exc}")
            continue
        archives_by_title[title] = arc
        created += 1

    # 预置两个 72 小时下载链接（销售一部陈志远、销售二部赵鹏），方便直接核对分享入口
    share_targets = [
        ("演示档案-销售一部陈志远-荣誉证书", "sales01"),
        ("演示档案-销售二部赵鹏-荣誉证书", "sales03"),
    ]
    for title, owner_name in share_targets:
        owner = users.get(owner_name)
        target = archives_by_title.get(title)
        if owner is None or target is None:
            continue
        att = svc.active_attachment(target)
        if att is not None and not FileShare.query.filter_by(
                attachment_id=att.id, status="有效").first():
            try:
                svc.create_share(target.id, 72, "", owner)
            except svc.ArchiveError:
                pass
    return created


def main():
    app = create_app()
    with app.app_context():
        created = seed_archives()
        db.session.expire_all()
        users = {u.username: u for u in User.query.all()}
        if created == 0:
            print("演示档案已存在，无需重复创建。")
        else:
            print(f"本次新增演示档案 {created} 份。")

        print("\n档案数量与可见范围核对（直接调用服务层同一口径）：")
        print("  %-8s %-10s %s" % ("账号", "角色", "可见档案数"))
        ok = True
        for username in ("sales01", "sales02", "sales03", "sales04",
                         "mgr01", "mgr02", "fin01", "view01", "gm01", "admin"):
            u = users.get(username)
            if u is None:
                print(f"  {username:<8} 账号不存在")
                ok = False
                continue
            rows, total, _page, _pages = svc.list_archives(u, per_page=100)
            expected = EXPECTED_VISIBLE.get(username)
            mark = "OK" if expected is None or total == expected else f"EXPECT {expected}"
            if expected is not None and total != expected:
                ok = False
            print("  %-8s %-10s %s  %s" % (
                username, u.role.name if u.role else "—", total, mark))
        if not ok:
            raise SystemExit("演示档案数据与预期权限口径不一致，请检查")
        print("\n全部演示账号密码均为 %s；档案管理入口：/archives" % PASSWORD)


if __name__ == "__main__":
    main()
