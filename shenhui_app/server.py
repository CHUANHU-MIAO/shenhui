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
    """横幅上显示当前 PostgreSQL 主机与库名。"""
    from sqlalchemy.engine import make_url

    from config import Config

    url = make_url(Config.SQLALCHEMY_DATABASE_URI)
    return f"PostgreSQL · {url.host}:{url.port or 5432}/{url.database}"


def print_banner(port, engine):
    line = "=" * 62
    print("\n" + line)
    print("  申辉精化综合业务管理平台  已启动")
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
    from db_bootstrap import DatabaseBootstrapError, describe_target, ensure_database_exists

    # 首次在新机器上运行：目标库可能还不存在（D93）。先建库，再把失败原因说清楚。
    try:
        state = ensure_database_exists()
    except DatabaseBootstrapError as exc:
        print("[数据库不可用] 已拒绝启动：", file=sys.stderr)
        print(f"  目标：{describe_target()}", file=sys.stderr)
        print(f"  {exc}", file=sys.stderr)
        sys.exit(1)
    if state == "created":
        print(f"数据库已创建：{describe_target()}", flush=True)

    application = create_app()

    if len(sys.argv) > 1 and sys.argv[1] == "init-db":
        with application.app_context():
            init_db()
        print("数据库初始化完成")
        return

    # 表结构只由 Alembic 负责：校验版本并 upgrade head；绝不再 create_all。
    # 结构无法判定时拒绝启动，避免带着不确定的库接请求。
    from migrations.versioning import SchemaStateError

    with application.app_context():
        try:
            report = ensure_schema()
        except SchemaStateError as exc:
            print("[数据库结构无法判定] 已拒绝启动：", file=sys.stderr)
            print(f"  {exc}", file=sys.stderr)
            print("  请先备份，再按 docs/PostgreSQL部署.md §五 处理。", file=sys.stderr)
            sys.exit(1)
    print(f"数据库结构：{report.current_revision}（{report.message}）", flush=True)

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
