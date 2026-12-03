"""传输层优化：gzip 压缩 + 静态资源缓存头。

为什么需要：
- theme.css 单文件 105KB，页面 HTML 15-40KB；走局域网无所谓，走公网/隧道时
  每个页面的传输时间是主要成本，gzip 后体积约为原来的 1/6；
- 静态资源文件名不带哈希，靠 `?v=` 手写版本号，所以不能用 immutable 长缓存，
  取 7 天 + ETag 协商：改样式时 bump 版本号即可立刻生效。

刻意不做的事：
- 不压缩图片/字体（已压缩格式再 gzip 反而更大，且 CPU 白花）；
- 不压缩 < 1KB 的响应（gzip 头比内容还大）。

踩过的坑（改这段之前先读完）：
1. 判"是不是 send_file 的直通响应"必须用 `response.direct_passthrough`，
   不能用 `response.is_streamed`。werkzeug 3.x 的 is_streamed 实现是
   `try: len(self.response) except (TypeError, AttributeError): return True`；
   而 waitress 注入的 `environ["wsgi.file_wrapper"]` 是 ReadOnlyFileBasedBuffer，
   它继承了 FileBasedBuffer.__len__（返回 remain），于是 len() 成功 →
   is_streamed 恒为 False → direct_passthrough 没被解除 →
   get_data() 抛 "Attempted implicit sequence conversion but the response
   object is in direct passthrough mode." → 静态资源 500 → 页面裸奔（CSS/JS 全丢）。
   Flask 自带 dev server 没有 file_wrapper，用的是 werkzeug 自己的 FileWrapper
   （没有 __len__），is_streamed 为 True，所以开发模式不复现、只有 waitress 炸。
2. 但 is_streamed 也不能丢：它负责挡住生成器流式响应（导出下载等），
   避免 get_data() 把整个生成器 materialize 进内存。两个判据要一起用。
3. Python 3.12+ 的 mimetypes 把 .js 判成 text/javascript（不是
   application/javascript），静态资源类型必须按实际 Content-Type 匹配，
   否则静态 JS 既不压缩也拿不到强缓存。
4. Accept-Encoding 协商要用 quality()（能识别 gzip;q=0 表示客户端明确拒绝），
   单纯判断 "gzip" in header 在 q=0 时仍为 True，会压错。
"""
import gzip
import io

# 值得压缩的类型：文本类都走 gzip，图片/字体/压缩包跳过
COMPRESSIBLE = (
    "text/html", "text/css", "text/plain", "text/xml",
    "text/javascript", "application/javascript",
    "application/json", "application/xml",
    "image/svg+xml",
)
# 静态资源类型：强缓存 7 天 + 允许读进内存压缩
STATIC_TYPES = ("text/css", "text/javascript", "application/javascript")
# 静态目录下的文本类后缀：304 响应会被 werkzeug 剥掉 Content-Type，
# 只能靠路径补判，否则 304 上会漏掉 Vary 头
TEXT_SUFFIXES = (".css", ".js", ".html", ".json", ".xml", ".svg", ".txt", ".map")
MIN_SIZE = 1024
STATIC_MAX_AGE = 7 * 24 * 3600


def _add_vary(response, value):
    """合并 Vary 头，避免出现多个 Vary 行或重复项。"""
    existing = response.headers.get("Vary", "") or ""
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    if value.lower() not in [p.lower() for p in parts]:
        parts.append(value)
    response.headers["Vary"] = ", ".join(parts)


def register_perf(app):
    @app.after_request
    def _compress_and_cache(response):
        mimetype = response.mimetype or ""

        # 请求上下文信息：路径 + Accept-Encoding 协商权重
        try:
            from flask import request as flask_request
            req_path = (flask_request.path or "").lower()
            gzip_q = flask_request.accept_encodings.quality("gzip")
        except RuntimeError:  # 无请求上下文（离线渲染/导出）
            req_path = ""
            gzip_q = 0

        compressible = any(mimetype.startswith(t) for t in COMPRESSIBLE)
        text_asset = req_path.startswith("/static/") and req_path.endswith(TEXT_SUFFIXES)

        # 静态资源：文件名带 ?v= 手写版本，7 天内不再请求（改文件时 bump 版本号）
        if mimetype in STATIC_TYPES:
            response.headers.setdefault(
                "Cache-Control", f"public, max-age={STATIC_MAX_AGE}"
            )

        if not (compressible or text_asset):
            return response

        # 声明 Vary：即使本次没压缩（304 / 客户端不接受 gzip），共享缓存也要
        # 知道这个 URL 的表示随 Accept-Encoding 变化，否则会把 gzip 体发给
        # 不支持的客户端
        _add_vary(response, "Accept-Encoding")

        if response.status_code >= 300:
            return response
        if response.headers.get("Content-Encoding"):
            return response
        if response.headers.get("Content-Range"):
            # 字节区间响应压缩后 Range 语义会错，原样返回
            return response
        if gzip_q <= 0:
            # 客户端不接受 gzip（缺头或 gzip;q=0）
            return response

        if response.direct_passthrough:
            # send_file 的直通响应：静态 CSS/JS 放开直通，才能读进内存压缩。
            # 判据必须是 direct_passthrough —— is_streamed 在 waitress 下恒为
            # False（ReadOnlyFileBasedBuffer 有 __len__），用它会漏判。
            if mimetype not in STATIC_TYPES:
                return response
            response.direct_passthrough = False
        elif response.is_streamed:
            # 生成器流式响应（导出下载等）：不 materialize，原样返回
            return response

        data = response.get_data()
        if len(data) < MIN_SIZE:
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
        return response

    return app
