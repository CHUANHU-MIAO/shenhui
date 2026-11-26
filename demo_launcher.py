"""演示版启动器：把演示数据、免登录与只读拦截叠在正式应用之上。

说明：扩展功能、时效文件 AI 辅助申报、申报说明字段属于产品功能，
已直接写进 shenhui_app；本文件只负责演示态（数据、免登录、只读、AI 入口提示）。

做四件事：
1. 用独立数据目录（默认 ./runtime）初始化空库并灌入演示数据与固定附件；
2. 打开免登录演示模式：访问链接直接进工作台首页，不出现登录页；
3. 挂一层只读拦截：浏览、筛选、导出、附件预览/下载可用，上传与新增/修改一律拦下；
4. AI 合同识别主页换成「演示版不提供 API 调用 + 自动回填字段示例」页；
   其余 AI / OCR 子接口仍统一显示「功能模块正在调试」提示。

启动：python demo_launcher.py        访问 http://127.0.0.1:8000
托管：读取 PORT 环境变量并在 0.0.0.0 上监听，可直接挂到云服务器 / Nginx 后面。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_DIR = ROOT / "shenhui_app"
os.environ.setdefault("SHENHUI_DATA_DIR", str(ROOT / "runtime"))
# 必须在 create_app() 之前设置：Config 在导入时读取该变量
os.environ["SHENHUI_NO_LOGIN"] = "1"
sys.path.insert(0, str(APP_DIR))

from flask import Response, request  # noqa: E402
from flask_login import current_user, login_user  # noqa: E402

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402

DEMO_USERNAME = "admin"

app = create_app()
# 演示态标记：让合同台账 / 详情显示 AI 识别入口，并让识别主页渲染纯前端示例
app.config["DEMO_MODE"] = True
# 演示只读：关掉 CSRF 校验，避免"被拦截的提交"先被 400 掉，看到的提示不友好
app.config["WTF_CSRF_ENABLED"] = False

with app.app_context():
    try:
        init_db()
    except Exception as exc:  # 写 schema.sql 失败等非致命问题不阻断演示
        print("[demo] init-db 警告:", exc)
        db.create_all()
    import demo_seed

    print("[demo] 演示数据:", demo_seed.seed())
    demo_seed.ensure_admin()
    print("[demo] 免登录演示模式已开启：访问 / 直接进入工作台")


# ------------------------------------------------------------------ 提示页

BASE_CSS = """
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:#F4F6FA;color:#0F1E36;
 font-family:-apple-system,"Segoe UI","Microsoft YaHei",system-ui,sans-serif;
 display:flex;align-items:center;justify-content:center;padding:32px 18px}
.card{width:100%;max-width:560px;background:#fff;border:1px solid #E4E9F1;
 border-radius:14px;padding:34px 34px 30px;box-shadow:0 12px 34px rgba(15,30,54,.07)}
.tag{display:inline-block;font-size:12.5px;letter-spacing:.08em;color:#B0863C;
 background:rgba(176,134,60,.1);border:1px solid rgba(176,134,60,.28);
 border-radius:999px;padding:4px 12px}
h1{font-size:22px;margin:16px 0 10px;letter-spacing:-.2px}
p{font-size:14.5px;line-height:1.75;color:#42506A;margin:0 0 10px}
p b{color:#0F1E36}
.muted{color:#6B7891;font-size:13.5px}
.btns{display:flex;gap:10px;margin-top:22px;flex-wrap:wrap}
button,.btnx{font:inherit;font-size:14px;border-radius:9px;padding:10px 18px;
 cursor:pointer;border:1px solid #D7DEE9;background:#fff;color:#0F1E36;text-decoration:none}
button.primary,.btnx.primary{background:#0F1E36;border-color:#0F1E36;color:#fff}
button:hover,.btnx:hover{filter:brightness(.97)}
.embed{padding:0;background:#F4F6FA;display:block;min-height:auto}
.embed .card{box-shadow:none;border:none;border-radius:0;pad:0;background:transparent;padding:26px 22px}
.embed h1{font-size:17px;margin:14px 0 8px}
.embed p{font-size:13.5px}
"""

READONLY_FULL = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>演示环境 · 只读模式</title><style>%s</style></head><body><div class="card">
<span class="tag">演示环境</span>
<h1>该操作已关闭</h1>
<p>当前链接是「金方砖综合业务管理平台」的功能演示版本，<b>不支持上传文件、新增或修改数据</b>，
以保证演示内容始终与预置样例一致。</p>
<p class="muted">台账浏览、详情查看、筛选排序、统计看板、附件预览与下载、Excel 导出均可正常使用。</p>
<div class="btns">
  <button class="primary" onclick="if(history.length>1){history.back()}else{location.href='/'}">返回上一页</button>
  <a class="btnx" href="/">回到工作台</a>
</div></div></body></html>""" % BASE_CSS

READONLY_EMBED = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>演示环境 · 只读模式</title><style>%s</style></head>
<body class="embed"><div class="card">
<span class="tag">演示环境</span>
<h1>登记 / 编辑已关闭</h1>
<p>演示链接为只读版本，不支持保存、上传文件或新增记录。<br>
如需查看完整功能，可在正式部署环境中体验。</p>
<div class="btns"><button class="primary" onclick="parent.shClose()">关闭</button></div>
</div></body></html>""" % BASE_CSS

AI_DEBUG = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI 识别 · 调试中</title><style>%s
.tag.gold{color:#B0863C}
.flow{display:flex;gap:8px;margin:20px 0 6px;flex-wrap:wrap}
.flow span{font-size:12.5px;color:#6B7891;background:#F6F8FC;border:1px dashed #DCE3EE;
 border-radius:8px;padding:7px 11px}
</style></head><body><div class="card">
<span class="tag">功能调试中</span>
<h1>AI 合同识别 / OCR 暂未开放</h1>
<p>该功能模块<b>正在调试中</b>，演示链接不调用外部 OCR 与模型接口，避免产生费用与误识别。</p>
<p class="muted">正式版路径：上传合同原件 → OCR 逐页提取文字 → 按标准字段归纳回填 → 人工核对保存。</p>
<div class="flow"><span>① 原件上传</span><span>② OCR 取字</span><span>③ 字段归纳</span><span>④ 核对入账</span></div>
<div class="btns">
  <button class="primary" onclick="if(history.length>1){history.back()}else{location.href='/contracts'}">返回上一页</button>
  <a class="btnx" href="/contracts">回到合同台账</a>
</div></div></body></html>""" % BASE_CSS


def _html(body):
    return Response(body, mimetype="text/html; charset=utf-8")


# ------------------------------------------------------------------ 拦截层

@app.before_request
def demo_guard():
    path = request.path

    if path.startswith("/static"):
        return None

    # 演示账号自动登录：点开链接直接进工作台，不卡在登录页
    if not current_user.is_authenticated and path != "/login" and request.method in ("GET", "HEAD"):
        from models import User

        user = User.query.filter_by(username=DEMO_USERNAME).first()
        if user and user.status == "启用":
            login_user(user)

    # AI 识别主页：交给蓝图渲染「演示版不提供 API 调用 + 自动回填示例」页（纯前端，无写操作）
    if path == "/contracts/ai-recognize":
        return None

    # AI / OCR 子接口：一律显示调试提示（含系统设置里的「测试 AI 连接」）
    if path.startswith("/contracts/ai-recognize/") or path == "/settings/test-ai":
        return _html(AI_DEBUG)

    # 只读：除登录外的所有写操作（上传、新增、编辑、删除、作废、改状态）一律拦截
    if request.method == "POST" and request.endpoint != "auth.login":
        embed = bool(request.form.get("embed") or request.args.get("embed"))
        return _html(READONLY_EMBED if embed else READONLY_FULL)

    return None


if __name__ == "__main__":
    host = os.environ.get("SHENHUI_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT") or os.environ.get("SHENHUI_PORT") or 8000)
    print(f"[demo] 演示链接已启动：http://127.0.0.1:{port}  免登录，打开即进工作台", flush=True)
    try:
        from waitress import serve

        serve(app, host=host, port=port, threads=8)
    except ImportError:
        app.run(host=host, port=port, threaded=True, use_reloader=False)
