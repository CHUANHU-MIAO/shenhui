# 申辉综合业务管理平台 · 交付说明

**架构**：Flask + waitress + PostgreSQL，账号登录，只监听内网端口、由 Nginx 反代对外。

**代码结构**

```
shenhui_app/        应用主体（app.py 入口、blueprints/ 路由、domain/ 领域规则、
                    models/ 数据模型、templates/ 页面、static/ 静态资源）
deploy/             服务器部署脚本、systemd 服务、Nginx 反代配置
design/             界面方案与设计稿（ui-v3.html 可直接打开预览）
tests/              回归与模块测试
requirements.txt    Python 依赖
```

> **官网已拆分**：jinfangzhuan.cn 的静态页（`index.html` + `assets/`）、官网 Nginx 段与官网部署说明已迁到独立仓库 **`guanwang-jfz`**，本仓库只保留业务系统。官网首页两个按钮的跳转地址在 `guanwang-jfz/assets/demo-config.js` 配置，指向本业务系统的公网地址。

> 原免登录演示副本（`demo_launcher.py` / `demo_seed.py` / `demo_assets/`、只读拦截、样例数据）已从代码中移除。若服务器上仍留有旧演示进程，见最后一节「从旧演示副本迁移」。

## 一、目标服务器现状

- 80/443 已有 Nginx 站点 `hbxazx.cn`、`godsay.icu`，**不要动**；
- `5005` 是项目管理系统 PMS（`ysxt-demo.service`），**保持原样**；
- `5001` / `3000` 是其它服务，`127.0.0.1:8080` 已被一个 python3 服务占用；
- 公网 IP `121.43.152.108`；官网域名 `jinfangzhuan.cn`；
- **Cloudflare 隧道**：`yanshi` 为 Dashboard 远程管理（服务器无本地 `config.yml`）。在后台 `Public Hostname` 添加 `jinfangzhuan.cn` / `www.jinfangzhuan.cn`，服务必须填 **`http://127.0.0.1:80`**（不是 `https://`，80 是明文 HTTP，填 https 会 TLS 握手失败返回 502）。HTTPS 由 CF 边缘终止，回源走 HTTP，服务器上不用证书。

## 二、本地启动（正式系统）

数据库已切换为 **PostgreSQL**（本地没有 PG 时可继续用 SQLite 文件库跑起来）：

```bash
pip install -r requirements.txt

# 接 PostgreSQL（正式环境必配）
export SHENHUI_DATABASE_URL="postgresql://shenhui:密码@127.0.0.1:5432/shenhui"
python app.py init-db     # 首次建表 + 权限播种 + 重建视图
python app.py             # 默认 8000 端口，账号登录
```

不设 `SHENHUI_DATABASE_URL` 时自动回落 SQLite（`runtime/instance/system.db`），
适合本地改代码和跑测试。生产模式（`SHENHUI_ENV=prod`）未配 PG 会直接启动失败。

Windows 可双击 `shenhui_app/一键启动.bat`。浏览器打开 <http://127.0.0.1:8000>，使用账号密码登录（首次登录强制改密）。
数据库连接串只认环境变量 `SHENHUI_DATABASE_URL`，服务器上写在 `/etc/shenhui/db.env`。

## 三、Ubuntu 一键部署

服务器上 `git clone` 本仓库后，在仓库目录执行：

```bash
# 端口与现有服务冲突时（本服务器 8080 被占用，统一用 8081）：
DEMO_PORT=8081 sudo -E bash deploy/install_ubuntu.sh jinfangzhuan.cn
```

脚本只部署业务系统：端口预检、依赖安装（含 PostgreSQL）、**建库建角色并写入 `/etc/shenhui/db.env`**、`init-db` 建表、虚拟环境、systemd 服务 `shenhui`（`ExecStart=shenhui_app/app.py`，账号登录）、Nginx 反代配置（`DEMO_PORT` → `127.0.0.1:APP_PORT`）、防火墙放行与本机健康检查；安装时已执行 `init-db` 建表，不灌样例数据。

脚本不复制任何静态页、不监听 80/443，因此服务器上已有的 Nginx 站点不受影响。官网要上线时，去 `guanwang-jfz` 仓库按其 README 部署（那边有独立的官网 Nginx 配置）。

`8080` 已被现有服务占用，**本服务器一律用 `DEMO_PORT=8081` 覆盖**。

### 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `HOST` | `121.43.152.108` | 域名或 IP，由第一个位置参数传入 |
| `APP_PORT` | `8000` | Flask 后端，只监听 `127.0.0.1`，不对公网开放 |
| `DEMO_PORT` | `8080` | Nginx 对外承载业务系统；本服务器用 `8081` |
| `WEB_PORT` | `80` | 保留变量，本脚本不再使用（官网段已迁出） |
| `WEBSITE` | `0` | 已固定为 `0`；传 `1` 会提示并按 `0` 执行 |
| `DEMO_PUBLIC_URL` | `http://121.43.152.108:${DEMO_PORT}/` | 仅打印提示用；官网按钮地址在 `guanwang-jfz` 仓库配置 |
| `SHENHUI_DATA_DIR` | 运行目录下 `runtime` | 数据库、附件、备份目录，必须可写 |

### 常用命令

```bash
systemctl status shenhui              # 看状态
systemctl restart shenhui            # 重启业务系统
journalctl -u shenhui -f             # 看实时日志
sudo bash deploy/check_ports.sh      # 查端口与服务
```

更新代码：在仓库目录执行 `sudo git pull`，再重跑安装脚本（不会清空业务数据）。

## 四、官网（已拆分到独立仓库）

官网是纯静态单页，已独立成 **`guanwang-jfz`** 仓库：页面（`index.html`）、图片（`assets/`）、入口按钮配置（`assets/demo-config.js`）、官网 Nginx 段（`deploy/nginx-website.conf`）和部署说明都在那边，本仓库不再包含任何官网文件。

业务系统换 IP 或换端口后，只需要去 `guanwang-jfz` 改 `assets/demo-config.js` 的两行按钮地址：

```js
window.DEMO_URL_PMS = "http://121.43.152.108:5005/";   // PMS
window.DEMO_URL = "http://121.43.152.108:8081/";       // 本业务系统
```

两边通过这两行地址解耦，业务系统代码不需要知道官网在哪。

## 五、HTTPS

官网的证书与 Cloudflare 隧道配置见 `guanwang-jfz` 仓库 README。业务系统走 `IP:8081` 时不签证书（certbot 只处理 80/443），跳转能打开，但地址栏会提示"不安全"（导航跳转不属混合内容拦截）。

## 六、上线检查清单

业务系统：

1. `curl -I http://IP:8081/` → 200，打开后是**账号登录页**（若直接进工作台说明还在跑旧演示进程）；
2. `curl -I http://IP:5005/` → 正常（PMS 原有服务未被影响）；
3. `systemctl is-active shenhui` → `active`；
4. 浏览器登录后，工作台、合同、时效、应收账龄等页面正常。

官网（`curl -I http://IP/`、配图 200、`demo-config.js` 两行地址）见 `guanwang-jfz` 仓库 README 的检查清单。

## 七、端口规划

| 端口 | 用途 |
| --- | --- |
| 80 / 443 | 官网静态站（在 `guanwang-jfz` 部署，现有站点不要动） |
| 5005 | 项目管理系统 PMS，保持不动 |
| 8081 | 综合业务管理平台对外入口（Nginx 反代） |
| 8000 | Flask 业务进程，只监听 `127.0.0.1` |

## 八、只读数据接口（给 BI / OA / 第三方取数）

**只读**：不提供写入端点，写操作仍走界面，保证操作日志完整。

启用：超管登录 → 系统设置 → 数据接口设置 → 状态选「启用」、数据范围选「全公司」或某部门 → 「生成令牌」（`shk_` 开头）→ 保存。停用或重新生成令牌会让旧令牌立刻失效。

```http
GET /api/v1/contracts HTTP/1.1
Host: 客户域名
Authorization: Bearer shk_xxxxxxxxxxxxxxxx
```

也接受 `X-API-Token` 头。令牌等同密码，不要写进前端代码或提交到仓库。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/ping` | 探活，不需要令牌，返回 `server_time` |
| GET | `/api/v1/contracts` | 合同；支持 `status`、`type` 过滤 |
| GET | `/api/v1/customers` | 客户；支持 `status` 过滤 |
| GET | `/api/v1/suppliers` | 供应商；支持 `status` 过滤 |
| GET | `/api/v1/expiry-items` | 时效档案；支持 `status` 过滤 |

通用参数：`page`（默认 1）、`size`（默认 50，上限 200）、`updated_since`（`YYYY-MM-DD` 或 `YYYY-MM-DD HH:MM:SS`，取 `updated_at >=` 该值的记录）。

返回结构为 `{data, page, size, total, server_time}`。**金额是固定两位小数的字符串**，不要用浮点解析后再入库；日期 `YYYY-MM-DD`，时间戳为本地时间 `YYYY-MM-DD HH:MM:SS`。

增量同步：首次全量拉完记下 `server_time`，之后按 `updated_since=<上次 server_time>` 翻页直到 `len(data) < size`；同一记录被多次修改会重复返回，按 `id` 覆盖写即可。

| 状态码 | code | 含义 |
|---|---|---|
| 401 | `invalid_token` | 令牌错误或缺失 |
| 403 | `api_disabled` | 接口未启用 |
| 403 | `token_missing` | 已启用但没有生成令牌 |
| 429 | `rate_limited` | 超过每分钟 120 次（按令牌计数，进程内实现） |
| 404 | `not_found` | 路径不存在（检查 `/api/v1` 前缀） |

## 九、从旧演示副本迁移

若服务器上还留有旧的免登录演示副本，先停掉再部署正式系统：

```bash
sudo systemctl stop shenhui-demo
sudo systemctl disable shenhui-demo
sudo rm -f /etc/systemd/system/shenhui-demo.service
sudo systemctl daemon-reload
```

旧的 `/opt/shenhui-demo/runtime` 目录里若有需要保留的数据，先备份再删除。官网配置在 `guanwang-jfz` 仓库，按钮指向的已是账号登录的正式系统。

## 十、安全提示

**升级必须跑一次 `python app.py init-db`**：时效文件表新增 `apply_note`（申报说明）列，正常启动不会自动迁移，老库缺列会导致时效详情/编辑页报错。该命令内含 `migrate_columns()`，只补列不重建业务表、不丢数据。

**API 密钥**：正式库及历史备份中的 `ai_api_key` 已置空，代码与文档里也没有硬编码 Key。由于该 Key 曾落库并被旧演示环境沿用，**建议到 DeepSeek 控制台把这个 Key 撤销或轮换一次**，避免旧 Key 在别处仍可调用计费。AI 识别会把所选附件内容发送给 DeepSeek，涉密合同请先确认数据条款或改用内网模型服务。
