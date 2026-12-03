"""传输层优化：gzip 压缩 + 静态资源缓存头。

为什么需要：
- theme.css 单文件 105KB，页面 HTML 15-40KB；走局域网无所谓，走公网/隧道时
  每个页面的传输时间是主要成本，gzip 后体积约为原来的 1/6；
- 静态资源文件名不带哈希，靠 `?v=` 手写版本号，所以不能用 immutable 长缓存，
  取 7 天 + ETag 协商：改样式时 bump 版本号即可立刻生效。

刻意不做的事：
- 不压缩图片/字体（已压缩格式再 gzip 反而更大，且 CPU 白花）；
- 不压缩 < 1KB 的响应（gzip 头比内容还大）。
"""
import gzip
import io

# 值得压缩的类型：文本类都走 gzip，图片/字体/压缩包跳过
COMPRESSIBLE = (
    "text/html", "text/css", "text/plain", "text/xml",
    "application/javascript", "application/json", "application/xml",
    "image/svg+xml",
)
STATIC_TYPES = ("text/css", "application/javascript")
MIN_SIZE = 1024
STATIC_MAX_AGE = 7 * 24 * 3600


def register_perf(app):
    @app.after_request
    def _compress_and_cache(response):
        # 静态资源：文件名带 ?v= 手写版本，7 天内不再请求（改文件时 bump 版本号）
        if response.mimetype in STATIC_TYPES:
            response.headers.setdefault(
                "Cache-Control", f"public, max-age={STATIC_MAX_AGE}"
            )

        if response.status_code >= 300:
            return response
        if response.headers.get("Content-Encoding"):
            return response
        mimetype = response.mimetype or ""
        if not any(mimetype.startswith(t) for t in COMPRESSIBLE):
            return response

        if response.is_streamed:
            # 静态 CSS/JS 走 send_file，是流式响应；放开直通才能读进内存压缩
            if mimetype not in STATIC_TYPES:
                return response
            response.direct_passthrough = False

        data = response.get_data()
        if len(data) < MIN_SIZE:
            return response
        # 用请求上下文取 Accept-Encoding：response.request 在部分 Flask 版本不存在
        from flask import request as flask_request

        accepts = ""
        try:
            accepts = flask_request.headers.get("Accept-Encoding", "") or ""
        except RuntimeError:  # 无请求上下文（离线渲染/导出）
            return response
        if "gzip" not in accepts:
            return response

        buf = io.BytesIO()
        with gzip.GzipFile(mode="wb", fileobj=buf, compresslevel=5) as gz:
            gz.write(data)
        compressed = buf.getvalue()
        if len(compressed) >= len(data):
            return response
        response.set_data(compressed)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(compressed))
        response.headers.add("Vary", "Accept-Encoding")
        return response

    return app
