"""启动入口：waitress / Flask 兼容模式、局域网地址与横幅。

从 app.py 拆出（阶段 1）。启动方式完全不变：
    python app.py            （waitress，8 线程）
    python app.py init-db
也可直接用 python server.py，行为一致。
"""
import os
import socket
import sys
import threading
import time

from flask import Flask  # noqa: F401  —— 保持与 app.py 的历史导入兼容


def lan_addresses():
    """获取本机所有非回环 IPv4，用于生成局域网访问地址。"""
    found = set()
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                found.add(ip)
    except OSError:
        pass
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        ip = probe.getsockname()[0]
        if not ip.startswith("127.") and not ip.startswith("169.254."):
            found.add(ip)
    except OSError:
        pass
    finally:
        probe.close()
    return sorted(found)


def db_label():
    """横幅上显示当前数据库（PG 显示主机/库名，SQLite 显示文件路径）。"""
    from config import Config, DB_PATH, is_postgres

    uri = Config.SQLALCHEMY_DATABASE_URI
    if is_postgres(uri):
        from sqlalchemy.engine import make_url

        url = make_url(uri)
        return f"PostgreSQL · {url.host}:{url.port or 5432}/{url.database}"
    return f"SQLite · {DB_PATH}"


def print_banner(port, engine):
    line = "=" * 62
    print("\n" + line)
    print("  金方砖综合业务管理平台  已启动")
    print("-" * 62)
    print(f"  本机访问：    http://127.0.0.1:{port}")
    for ip in lan_addresses():
        print(f"  局域网访问：  http://{ip}:{port}")
    if not lan_addresses():
        print("  局域网访问：  未检测到内网 IP，请检查网络连接")
    print("-" * 62)
    print(f"  运行引擎：    {engine}")
    print(f"  数据库：      {db_label()}")
    print("  停止服务：    按 Ctrl + C")
    print("  局域网访问需放行防火墙端口，且访问者在同一内网")
    print(line + "\n", flush=True)


def main():
    sys.path.insert(0, os.path.dirname(__file__))
    from app import create_app
    from cli.db_init import ensure_schema, init_db

    application = create_app()

    if len(sys.argv) > 1 and sys.argv[1] == "init-db":
        with application.app_context():
            init_db()
        print("数据库初始化完成")
        return

    # 老库升级：补缺表/缺列/视图后再接请求，避免出现 no such table 的 500。
    with application.app_context():
        ensure_schema()

    host = os.environ.get("SHENHUI_HOST", "0.0.0.0")
    port = int(os.environ.get("SHENHUI_PORT", "8000"))
    server = os.environ.get("SHENHUI_SERVER", "auto").lower()

    if server == "flask":
        print_banner(port, "Flask 内置服务器（兼容模式）")
        application.run(host=host, port=port, threaded=True, use_reloader=False)
        return

    # 默认 auto：后台启动 waitress，确认端口真正监听后才输出访问地址；
    # 若触发器被本机网络策略拦截，自动回退到 Flask 内置服务器。
    from waitress import serve

    state = {}

    def _waitress_worker():
        try:
            serve(application, host=host, port=port, threads=8)
        except Exception as exc:  # noqa: BLE001
            state["error"] = exc

    worker = threading.Thread(target=_waitress_worker, daemon=True)
    worker.start()

    ready = False
    deadline = time.time() + 8
    while time.time() < deadline:
        if "error" in state:
            break
        probe = socket.socket()
        probe.settimeout(0.3)
        try:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                ready = True
        finally:
            probe.close()
        if ready:
            break
        time.sleep(0.2)

    if ready:
        print_banner(port, "waitress · 8 线程")
        worker.join()
    else:
        exc = state.get("error")
        hint = f"{type(exc).__name__}: {exc}" if exc else "启动超时"
        print(f"[提示] waitress 未能监听端口（{hint}），已自动切换兼容模式。")
        print_banner(port, "Flask 内置服务器（兼容模式）")
        application.run(host=host, port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
