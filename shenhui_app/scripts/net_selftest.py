"""回环 TCP 自检：区分"系统层把回环掐了"还是"只是 postgres 被拦"（D95 配套）。

用法::

    python scripts/net_selftest.py

做四件事（全部只读，临时端口用完即关）：

1. 在本机 127.0.0.1 上开一个临时 TCP 监听，自己连自己 —— 验证**回环 TCP 是否可用**；
2. 在 ::1 上重复一次 —— 验证 IPv6 回环；
3. 若 PostgreSQL 在跑，连它的 5432 —— 验证"只有 postgres 被拦"还是"整个回环都不通"；
4. 打印结论与下一步。

判读：
- 1/2 通、3 超时  → 回环本身没问题，是**防火墙/安全软件针对 postgres.exe** 的规则；
- 1/2 也超时      → **整个回环被过滤**（WFP 过滤驱动：代理服务、安全软件、LSP 残留），
                    与 PostgreSQL、Python 都无关。
"""
import os
import socket
import sys
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))


def _serve_once(sock):
    try:
        conn, _ = sock.accept()
        conn.sendall(b"ok")
        conn.close()
    except OSError:
        pass


def loopback_roundtrip(family, host, label):
    """本地起服务再连自己，返回 (ok, detail)。"""
    server = socket.socket(family, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind((host, 0))
        server.listen(1)
        port = server.getsockname()[1]
    except OSError as exc:
        server.close()
        return None, f"{label}: 无法在 {host} 监听（{exc}）"
    thread = threading.Thread(target=_serve_once, args=(server,), daemon=True)
    thread.start()
    client = socket.socket(family, socket.SOCK_STREAM)
    client.settimeout(3)
    started = time.time()
    try:
        client.connect((host, port))
        data = client.recv(8)
        elapsed = (time.time() - started) * 1000
        return data == b"ok", f"{label}: {host}:{port} 建连并收到 {data!r}（{elapsed:.0f} ms）"
    except Exception as exc:  # noqa: BLE001
        return False, f"{label}: {host}:{port} 失败 → {type(exc).__name__}: {exc}"
    finally:
        client.close()
        server.close()


def check_postgres_port():
    from config import database_uri
    from sqlalchemy.engine import make_url

    url = make_url(database_uri())
    host, port = url.host or "127.0.0.1", url.port or 5432
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(3)
    started = time.time()
    try:
        sock.connect((host, port))
        return True, f"PostgreSQL: {host}:{port} TCP 可建连（{(time.time()-started)*1000:.0f} ms）"
    except Exception as exc:  # noqa: BLE001
        return False, f"PostgreSQL: {host}:{port} 失败 → {type(exc).__name__}: {exc}"
    finally:
        sock.close()


def main():
    print("=== 回环 TCP 自检（只读，临时端口） ===")
    v4, msg4 = loopback_roundtrip(socket.AF_INET, "127.0.0.1", "IPv4 回环")
    print("  " + msg4)
    v6, msg6 = loopback_roundtrip(socket.AF_INET6, "::1", "IPv6 回环")
    print("  " + msg6)

    pg_ok, pg_msg = check_postgres_port()
    print("  " + pg_msg)

    print("\n=== 结论 ===")
    if v4 or v6:
        print("  回环 TCP 本身可用。")
        if pg_ok:
            print("  数据库端口也可连 —— 运行环境 OK，可以直接启动。")
        else:
            print("  但 PostgreSQL 端口连不上（超时/拒绝）→ 是**针对 postgres.exe 的拦截**：")
            print("   · Windows 防火墙放行：New-NetFirewallRule -DisplayName 'PostgreSQL' "
                  "-Direction Inbound -Program '<PG>\\pg17bin\\pgsql\\bin\\postgres.exe' -Action Allow")
            print("   · 或安全软件（火绒/360/深信服/天擎）里把 postgres.exe 加白")
            print("   · 也可能它没在跑：用 doctor.py 看第 5 段 netstat 有没有 LISTENING")
    else:
        print("  **整个回环都被过滤**（不是 PostgreSQL 的问题）：")
        print("   · 先彻底停掉代理/加速器的服务与内核驱动：")
        print("       sc stop clash-verge-service      （管理员；或在 Clash Verge 关服务模式/TUN）")
        print("       sc stop wintun / sc stop tap0901 （若装过 TUN 驱动）")
        print("   · 再关掉安全软件的「网络防护/流量监控」或临时退出")
        print("   · 仍不行：netsh winsock reset 后重启（清 LSP/WFP 残留）")
    return 0 if (v4 or v6) and pg_ok else 1


if __name__ == "__main__":
    sys.exit(main())
