"""数据库体检：一条命令看清"为什么连不上"（D93 配套，只读）。

用法（在 shenhui_app 目录下，或用完整路径）::

    python scripts/doctor.py

输出内容（可直接整段贴给开发排查）：

1. 目标连接串（隐藏密码）与当前环境变量；
2. 本机 PostgreSQL 安装探测结果（与一键启动同一套候选路径）；
3. 集群配置里的 ``port`` / ``listen_addresses`` / ``pg_hba`` 关键行；
4. ``pg_isready`` 对 127.0.0.1 与 localhost 的探测；
5. ``netstat`` 里该端口的监听情况；
6. 直接用 psycopg 连 ``postgres`` 维护库，打印**原始**错误；
7. 数据库日志尾部。

只读：不建库、不改配置、不写业务表。
"""
import os
import platform
import socket
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

CONNECT_TIMEOUT = int(os.environ.get("SHENHUI_DB_CONNECT_TIMEOUT", "5") or 5)


def title(text):
    print("\n" + "=" * 66)
    print(text)
    print("=" * 66)


def mask(url):
    return url.render_as_string(hide_password=True) if hasattr(url, "render_as_string") else str(url)


def candidate_homes():
    """与 一键启动.bat 一致的探测顺序。"""
    here = Path(BASE)
    out = []
    env = os.environ.get("SHENHUI_PG_HOME")
    if env:
        out.append(Path(env))
    out += [here.parent / "pg", here.parent.parent / "pg",
            Path(r"D:\opc\shenhui\pg"), Path(r"E:\opc\pgsql")]
    for ver in ("17", "16", "15"):
        out.append(Path(rf"C:\Program Files\PostgreSQL\{ver}"))
    return out


def find_pg():
    for home in candidate_homes():
        for sub in ("pgsql/bin", "pg17bin/pgsql/bin", "bin"):
            bin_dir = home / sub
            ctl = bin_dir / ("pg_ctl.exe" if os.name == "nt" else "pg_ctl")
            if ctl.exists():
                return home, bin_dir
    return None, None


def run(cmd):
    """执行外部命令并解码输出。

    不能用 text=True：Windows 中文系统上这些命令行工具按 GBK 输出，而 Python 3.15
    默认 UTF-8 模式会解码失败（曾导致 netstat / pg_isready 段全是异常栈，D95）。
    """
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=20)
        out = (done.stdout or b"") + (done.stderr or b"")
        for enc in ("gbk", "utf-8"):
            try:
                return out.decode(enc).strip()
            except UnicodeDecodeError:
                continue
        return out.decode("gbk", errors="replace").strip()
    except Exception as exc:  # noqa: BLE001
        return f"<执行失败 {cmd[0]}: {exc}>"


def main():
    from config import database_uri
    from sqlalchemy.engine import make_url

    title("1. 目标数据库")
    url = make_url(database_uri())
    port = url.port or 5432
    print(f"连接串      ：{mask(url)}")
    print(f"库          ：{url.database}")
    print(f"主机:端口   ：{url.host}:{port}")
    for key in ("SHENHUI_DATABASE_URL", "DATABASE_URL", "SHENHUI_PG_HOME",
                "SHENHUI_PG_DATA", "SHENHUI_PG_PORT", "SHENHUI_DATA_DIR",
                "SHENHUI_DB_CONNECT_TIMEOUT"):
        print(f"{key:<22}：{os.environ.get(key) or '<未设置>'}")
    print(f"Python      ：{sys.version.split()[0]} ({platform.platform()})")

    title("2. 本机 PostgreSQL 探测")
    home, bin_dir = find_pg()
    print(f"PG_HOME     ：{home or '<未找到>'}")
    print(f"pg_ctl      ：{bin_dir / 'pg_ctl.exe' if bin_dir else '<未找到>'}")
    data_dir = None
    if home:
        env_data = os.environ.get("SHENHUI_PG_DATA")
        for cand in ([Path(env_data)] if env_data else []) + [home / "data", home / "pgsql" / "data"]:
            if (cand / "PG_VERSION").exists():
                data_dir = cand
                break
        print(f"数据目录    ：{data_dir or '<未找到 PG_VERSION>'}")

    title("3. 集群配置（只读关键行）")
    if data_dir:
        for name in ("postgresql.conf", "pg_hba.conf"):
            path = data_dir / name
            if not path.exists():
                print(f"{name}: <不存在>")
                continue
            print(f"--- {path}")
            lines = []
            for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                body = raw.split("#", 1)[0].strip()
                if not body:
                    continue
                if name == "postgresql.conf" and (
                        body.startswith("port") or body.startswith("listen_addresses")):
                    lines.append(body)
                elif name == "pg_hba.conf":
                    lines.append(body)
            print("\n".join(lines) or "<无有效配置行>")
    else:
        print("<没有数据目录，跳过>")

    title("4. pg_isready / psql 直连（用 PostgreSQL 自带客户端，绕开 Python）")
    if bin_dir:
        ready = bin_dir / ("pg_isready.exe" if os.name == "nt" else "pg_isready")
        for host in ("127.0.0.1", "localhost"):
            print(f"pg_isready {host}:{port} → "
                  f"{run([str(ready), '-h', host, '-p', str(port)])}")
        psql = bin_dir / ("psql.exe" if os.name == "nt" else "psql")
        if psql.exists():
            print(f"psql 127.0.0.1:{port} → " + run([
                str(psql), "-U", url.username or "postgres", "-h", "127.0.0.1",
                "-p", str(port), "-d", "postgres", "-tAc", "select 1",
            ]))
    else:
        print("<没有 pg_isready / psql，跳过>")

    title("5. 端口监听（netstat）")
    if os.name == "nt":
        lines = [line for line in run(["netstat", "-ano"]).splitlines()
                 if f":{port}" in line]
        print("\n".join(lines) or f"<没有任何进程监听 :{port}>")
    else:
        print(run(["ss", "-ltnp"]))

    title("6. 直接连接测试（psycopg）")
    try:
        import psycopg

        info = {
            "host": url.host or "127.0.0.1", "port": port,
            "user": url.username or "postgres", "dbname": "postgres",
            "connect_timeout": CONNECT_TIMEOUT, "gssencmode": "disable",
        }
        if url.password:
            info["password"] = url.password
        with psycopg.connect(**info) as conn:
            with conn.cursor() as cur:
                cur.execute("select version()")
                print("连接成功：", cur.fetchone()[0])
    except Exception as exc:  # noqa: BLE001
        print(f"连接失败（{type(exc).__name__}）：{exc}")

    title("7. TCP 复测（socket 直连，纯 TCP 握手）")
    for host in ("127.0.0.1", "::1"):
        sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
        sock.settimeout(3)
        try:
            sock.connect((host, port))
            print(f"{host}:{port} → TCP 可建连")
        except Exception as exc:  # noqa: BLE001
            print(f"{host}:{port} → {type(exc).__name__}: {exc}")
        finally:
            sock.close()

    title("8. 防火墙与安全软件（回环超时最常见的元凶）")
    ps = ["powershell", "-NoProfile", "-Command"]
    print("--- 防火墙配置：")
    print(run(ps + ["Get-NetFirewallProfile | ForEach-Object { "
                    "'{0}: Enabled={1} DefaultInbound={2}' -f $_.Name, "
                    "$_.Enabled, $_.DefaultInboundAction }"]))
    print("--- 涉及 postgres 的防火墙规则（Action=Block 就是它拦的）：")
    print(run(ps + ["Get-NetFirewallApplicationFilter | Where-Object { $_.Program -like '*postgres*' } | "
                    "ForEach-Object { $r = $_ | Get-NetFirewallRule; "
                    "'{0} | {1} | {2} | {3}' -f $r.DisplayName, $r.Direction, $r.Action, $_.Program }"]) or
          "<没有针对 postgres 的规则>")
    print("--- 第三方安全软件 / 代理与 TUN 进程（都可能拦回环）：")
    print(run(ps + ["Get-Process | Where-Object { $_.ProcessName -match "
                    "'360|hr|hips|huorong|qqpcmgr|kxetray|avp|mcafee|symantec|norton|eset|kav|"
                    "clash|verge|mihomo|v2ray|sing-box|singbox|proxifier|netch|tun2socks|nekoray|hiddify|"
                    "atrust|sangfor|tianqing|qianxin|asiainfo' } | "
                    "Select-Object -ExpandProperty ProcessName -Unique"]) or "<未发现>")
    print("--- 所有非 Windows 目录的常驻进程（最能暴露安全/管控软件，取前 40 个）：")
    print(run(ps + ["Get-Process | Where-Object { $_.Path -and $_.Path -notlike 'C:\\Windows\\*' } | "
                    "Sort-Object ProcessName -Unique | Select-Object -First 40 | "
                    "ForEach-Object { '{0}  ←  {1}' -f $_.ProcessName, $_.Path }"]) or "<无>")
    print("--- 代理/虚拟网卡相关的服务（Running 且名字可疑）：")
    print(run(["sc", "query", "type=", "service", "state=", "all"]) and
          "\n".join(line for line in run(["sc", "query", "type=", "service", "state=", "all"])
                    .splitlines()
                    if any(key in line.lower() for key in
                           ("clash", "verge", "tun", "tap", "vpn", "proxy", "wintun")))
          or "<无>")
    print("--- 路由表里的 TUN/虚拟网卡（有的话代理软件可能在劫持 TCP）：")
    routes = run(["route", "print", "-4"]) if os.name == "nt" else ""
    print(routes[:1200] or "<无>")

    title("9. 数据库日志尾部")
    if home:
        for log in (home / "pg.log", home / "logs" / "server.log"):
            if log.exists():
                print(f"--- {log}")
                tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-25:]
                print("\n".join(tail))
                break
        else:
            print(f"<{home} 下没有 pg.log / logs/server.log>")
    print("\n体检结束。把以上整段输出发回来即可定位。")


if __name__ == "__main__":
    main()
