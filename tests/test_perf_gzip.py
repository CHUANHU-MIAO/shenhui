"""传输层 gzip / 静态资源缓存回归测试。

覆盖的坑：waitress 注入 `environ["wsgi.file_wrapper"] = ReadOnlyFileBasedBuffer`，
该类继承了 `FileBasedBuffer.__len__`（返回 remain），于是 werkzeug 的
`response.is_streamed` 恒为 False。若拿 `is_streamed` 判断"是不是 send_file 的
直通响应"，`direct_passthrough` 不会被解除，`get_data()` 抛 RuntimeError →
静态资源 500 → 页面 CSS/JS 全丢、页面裸奔。
（Flask 自带 dev server 没有 file_wrapper，用 werkzeug 自己的 FileWrapper，
没有 __len__，所以开发模式不复现，只有 waitress 生产引擎炸。）

跑法：python -m unittest discover -s tests
"""
import gzip
import json
import sys
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_perf_test")

from waitress.buffers import ReadOnlyFileBasedBuffer  # noqa: E402

from app import create_app  # noqa: E402

app = create_app()

CSS = "/static/css/theme.css"
CSS_FILE = ROOT / "shenhui_app" / "static" / "css" / "theme.css"
GZIP_HEADERS = {"Accept-Encoding": "gzip, deflate, br"}


# 探针路由：只验证压缩行为，不碰数据库
@app.route("/_perf_probe.json")
def _perf_probe():
    from flask import jsonify
    return jsonify({"payload": "x" * 4096})


class StaticGzipTest(unittest.TestCase):
    """静态资源在 waitress 语义下必须 200 + gzip，且内容完整。"""

    def _get(self, path, headers=None):
        client = app.test_client()
        return client.get(
            path,
            headers=headers or {},
            # 注入 waitress 的 file_wrapper，复现生产引擎语义
            environ_overrides={"wsgi.file_wrapper": ReadOnlyFileBasedBuffer},
        )

    def test_static_css_200_with_gzip(self):
        resp = self._get(CSS, GZIP_HEADERS)
        self.assertEqual(
            resp.status_code, 200,
            "静态资源 500：gzip 钩子把 send_file 的直通响应搞崩了",
        )
        self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", resp.headers.get("Vary", ""))
        cache_control = resp.headers.get("Cache-Control", "")
        self.assertIn("max-age=604800", cache_control)
        self.assertIn("public", cache_control)

        raw = resp.data
        self.assertEqual(raw[:2], b"\x1f\x8b", "不是 gzip 魔数")
        body = gzip.decompress(raw)
        # 内容必须完整：waitress 的文件包装器按块迭代，别把 CSS 截断了
        self.assertEqual(len(body), CSS_FILE.stat().st_size)
        self.assertEqual(body, CSS_FILE.read_bytes())

    def test_static_css_without_gzip_accepted(self):
        resp = self._get(CSS, {"Accept-Encoding": "identity"})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.headers.get("Content-Encoding"))
        self.assertEqual(resp.data, CSS_FILE.read_bytes())

    def test_static_css_q0_rejects_gzip(self):
        """gzip;q=0 表示客户端明确不接受 gzip，不能压。"""
        resp = self._get(CSS, {"Accept-Encoding": "gzip;q=0"})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.headers.get("Content-Encoding"))

    def test_json_probe_gzip(self):
        resp = self._get("/_perf_probe.json", GZIP_HEADERS)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
        data = json.loads(gzip.decompress(resp.data))
        self.assertEqual(len(data["payload"]), 4096)

    def test_static_js_gets_cache_and_gzip(self):
        """Python 3.12+ 把 .js 判成 text/javascript，静态 JS 也要压 + 强缓存。"""
        resp = self._get("/static/js/async-ui.js", GZIP_HEADERS)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
        self.assertIn("max-age=604800", resp.headers.get("Cache-Control", ""))


class AssetVersionTest(unittest.TestCase):
    """静态资源引用必须统一走 asset_url()：静态资源有 7 天强缓存，
    漏了 ?v= 的引用在浏览器里会一直用旧文件，样式改了也不生效。"""

    def test_versions_point_to_existing_files(self):
        from web.context import STATIC_VERSIONS

        static_dir = ROOT / "shenhui_app" / "static"
        for name, version in STATIC_VERSIONS.items():
            self.assertTrue((static_dir / name).exists(), f"清单里的 {name} 不存在")
            self.assertTrue(version, f"{name} 缺版本号")

    def test_templates_use_asset_url_only(self):
        import re

        templates = ROOT / "shenhui_app" / "templates"
        bad = []
        for path in sorted(templates.rglob("*.html")):
            text = path.read_text(encoding="utf-8")
            if re.search(r"url_for\(\s*['\"]static['\"]", text):
                bad.append(f"{path.name}: 用了 url_for('static')")
            if re.search(r"[\"']/static/", text):
                bad.append(f"{path.name}: 硬编码 /static/ 路径")
        self.assertEqual(bad, [], "静态资源引用必须统一走 asset_url()")

    def test_theme_css_same_cache_key_everywhere(self):
        import re

        client = app.test_client()
        urls = set()
        for url in ("/login", "/nonexistent-page-xyz"):
            html = client.get(url).get_data(as_text=True)
            urls.update(re.findall(r'href="(/static/css/theme\.css[^"]*)"', html))
        self.assertEqual(len(urls), 1, f"theme.css 版本号不一致：{urls}")
        self.assertRegex(next(iter(urls)), r"\?v=\w+$")


class RealWaitressTest(unittest.TestCase):
    """端到端：真的用 waitress 起一个服务拉静态资源。"""

    def test_static_css_over_real_waitress(self):
        try:
            from waitress.server import create_server
        except ImportError:  # pragma: no cover
            self.skipTest("waitress 未安装")

        server = create_server(app, host="127.0.0.1", port=0, threads=2)
        worker = threading.Thread(target=server.run, daemon=True)
        worker.start()
        try:
            port = server.effective_port
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{CSS}",
                headers={"Accept-Encoding": "gzip, deflate"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
                body = gzip.decompress(resp.read())
            self.assertEqual(body, CSS_FILE.read_bytes())
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
