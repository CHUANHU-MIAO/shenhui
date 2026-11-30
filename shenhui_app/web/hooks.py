"""请求钩子：抽屉跳转、首登强制改密。

从 app.py 拆出（阶段 1）。这些是横切的会话流程控制，与具体业务无关。
"""
from flask import redirect, request, url_for
from flask_login import current_user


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
