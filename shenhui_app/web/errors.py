"""统一错误页：401/403/404/413/500。

从 app.py 拆出（阶段 1）。用 register_errors(app) 注册到应用。
"""
from flask import render_template


def register_errors(app):
    @app.errorhandler(401)
    def err_401(_e):
        return render_template("error.html", code=401, message="请先登录"), 401

    @app.errorhandler(403)
    def err_403(_e):
        return render_template("error.html", code=403, message="当前账号无权访问该模块"), 403

    @app.errorhandler(404)
    def err_404(_e):
        return render_template("error.html", code=404, message="页面不存在"), 404

    @app.errorhandler(413)
    def err_413(_e):
        return render_template(
            "error.html", code=413,
            message="上传文件总体积超过上限，请减少文件数量或单个文件大小后重试",
        ), 413

    @app.errorhandler(500)
    def err_500(_e):
        return render_template("error.html", code=500, message="服务异常，请查看操作日志"), 500
