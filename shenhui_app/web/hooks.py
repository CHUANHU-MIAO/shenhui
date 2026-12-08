"""请求钩子：抽屉跳转、首登强制改密。

从 app.py 拆出（阶段 1）。这些是横切的会话流程控制，与具体业务无关。
"""
from flask import abort, redirect, request, url_for
from flask_login import current_user

#: 蓝图 → 模块 key。交付时关掉的模块（SHENHUI_OFF_MODULES）连直达 URL 也不可用，
#: 返回 404 而不是 403：不提示"存在但无权"，避免客户追问为什么看不到。
BLUEPRINT_MODULE = {
    "contracts": "contract",
    "expiry": "expiry",
    # 应收/发票/回款没有独立权限行，权限挂在 contract 上（receivables.py 用
    # module_permission("contract", ...)）。这里也映射到 contract，让"关合同"
    # 时应收同样返回 404 而不是 403 —— 与其它已关闭模块口径一致（2026-12-06
    # 用户确认：应收也关，不单独拆模块 key）。
    "receivables": "contract",
    # custom_fields 是客户档案的扩展字段管理，跟着客户模块一起开关
    "customers": "customer",
    "custom_fields": "customer",
    "suppliers": "supplier",
    "employees": "employee",
    # 样品快递台账（V1.3 §11 / P0-8）：本身没有权限行（权限挂在 customer 上，
    # 见 blueprints/samples.py 的 module_permission），这里只登记交付裁剪开关，
    # 让 SHENHUI_OFF_MODULES=sample 时直达 URL 也返回 404。
    "samples": "sample",
    # 下面两个不在权限矩阵里（没有模块权限行），但同样支持交付裁剪
    "file_library": "file_library",
    "assistant": "assistant",
}


def register_hooks(app):
    @app.route("/sh/saved")
    def sh_saved():
        """抽屉内表单保存成功后：通知父窗口关闭抽屉并跳转。"""
        import json as _json

        nxt = request.args.get("next", "/")
        payload = _json.dumps({"sh": "done", "url": nxt}, ensure_ascii=False)
        return (
            '<!doctype html><html><head><meta charset="utf-8"></head>'
            '<body style="background:#F4F6FA;margin:0;font-family:system-ui,sans-serif">'
            '<script>parent.postMessage(' + payload + ', location.origin);</script>'
            '<p style="color:#4C5A72;text-align:center;padding:44px 16px;font-size:14px">已保存，正在返回…</p>'
            '</body></html>'
        )

    @app.after_request
    def embed_redirect(resp):
        """抽屉内的表单提交成功是 302 跳转，这里改成跳到 /sh/saved 通知父窗口。

        注意：先判断状态码再读取 request.form。413（上传超限）等情况下解析表单
        会再次抛异常，把 413 变成 500。
        """
        if resp.status_code not in (301, 302, 303):
            return resp
        try:
            is_embed = bool(request.form.get("embed"))
        except Exception:
            is_embed = False
        if is_embed:
            loc = resp.headers.get("Location", "")
            if loc.startswith("/"):
                resp.headers["Location"] = url_for("sh_saved", next=loc)
        return resp

    @app.before_request
    def hide_disabled_modules():
        """交付时关闭的模块：路由层直接 404，导航由 has_permission 同步隐藏。"""
        from config import disabled_modules

        module = BLUEPRINT_MODULE.get(request.blueprint or "")
        if module and module in disabled_modules():
            abort(404)

    @app.before_request
    def force_password_change():
        if not current_user.is_authenticated:
            return None
        if not getattr(current_user, "must_change_password", False):
            return None
        allowed = {
            "auth.change_password",
            "auth.logout",
            "static",
        }
        if request.endpoint in allowed:
            return None
        return redirect(url_for("auth.change_password"))
