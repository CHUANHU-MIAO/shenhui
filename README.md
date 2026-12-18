# 申辉综合业务管理台 · V1.3 一期

> 综合业务管理平台（客户主数据 / 公共池 / 流转 / 阶段进展 / 看板 / 钉钉同步 / 样品快递 / 客户智能体）。
> 唯一需求基线：`申辉综合业务管理台需求与实现方案-V1.3.pdf`。

---

## 快速开始（本机 Windows）

```bat
:: 1. 启动（自动拉起 PostgreSQL、初始化数据、启动 Waitress）
一键启动.bat

:: 2. 初始化数据库（首次或需要重建时）
.venv\Scripts\python.exe shenhui_app\app.py init-db

:: 3. 跑单个测试（每个测试文件自带独立的 runtime_* 库）
.venv\Scripts\python.exe tests\test_crm.py

:: 4. 环境自检
.venv\Scripts\python.exe shenhui_app\scripts\doctor.py
```

- 生产/服务器部署见 `deploy/` 与 [PostgreSQL部署](docs/PostgreSQL部署.md)。
- 本地测试环境怎么装、端口超时怎么判读见 [验证环境](docs/验证环境.md)。
- 数据库迁移、备份、回滚见 [运维手册](docs/运维手册-数据库迁移与备份.md)。

## 文档地图（只看这几份就够）

`docs/` 只保留“给活人看”的门面文档，过程记录全部归档到 `docs/archive/`（见文末）。

| 文档 | 什么时候看 |
|---|---|
| [交付范围-V1.3](docs/交付范围-V1.3.md) | 一期到底交付哪些界面、关哪些模块、加购怎么恢复 |
| [架构说明](docs/架构说明.md) | 分层、模块边界、关键设计取舍 |
| [二次开发指南](docs/二次开发指南.md) | 加一个模块/功能的标准做法、容易踩的坑 |
| [运维手册](docs/运维手册-数据库迁移与备份.md) | 迁移、备份、回滚、常见报错 |
| [PostgreSQL部署](docs/PostgreSQL部署.md) | 服务器部署、库连接、升级判定 |
| [现场部署 AI 操作计划（2026-12-19）](docs/现场部署AI操作计划-20261219.md) | 交给现场 DSH 执行 AI 的 Ubuntu 部署、GitHub/钉钉接入、验收与费用预算手册 |
| [验证环境](docs/验证环境.md) | 本机测试环境、端口超时绕行、回归基线 |
| [代码索引](docs/代码索引.md) | 想改某个功能，先查“改哪个文件”，不必通读全仓 |
| [待确认需求清单-发客户](docs/待确认需求清单-发客户.md) | 需要客户拍板的口径（发客户确认用） |
| [钉钉审批数据接入技术方案](docs/钉钉审批数据接入技术方案.md) | 钉钉组织/员工/审批数据接入细节 |
| [设计-审批流引擎-V1.3](docs/设计-审批流引擎-V1.3.md) | 审批流引擎设计（认领/释放/移交） |

> 开发约束与红线以仓库根 [AGENTS.md](AGENTS.md) 为准；它也是 AI/多人协同开发的交接说明。

## 目录速查

```text
shenhui_app/
  app.py             应用入口（组装蓝图层）
  config.py          配置、模块开关（SHENHUI_OFF_MODULES）、PostgreSQL 连接
  models.py          SQLAlchemy ORM（客户是主数据根）
  blueprints/        表现层：路由只做参数校验/权限转发/响应组装
  services/          应用服务层：编排用例
  domain/            纯领域规则（不触库、不触 HTTP）
  repositories/      数据存取封装
  migrations/        Alembic 版本化迁移（0001 … 0024）
  jobs/             定时任务（回收/停滞/通知/健康度/样品对账/钉钉同步）
  templates/ static/ Jinja2 页面与静态资源
tests/               110+ 个独立测试文件（每个钉死自己的 runtime_* 库）
deploy/              Linux systemd / timer / Nginx / 安装脚本
docs/                门面文档（过程文档已归档到 docs/archive/）
```

## 一期交付边界

客户可见界面只包含 V1.3 表 1-1 的能力；合同/应收/时效/供应商/文件库/通用 AI 助手默认关闭
（`SHENHUI_OFF_MODULES=contract,expiry,supplier,file_library,assistant`），代码与数据一律保留。
逐项对照与加购恢复方式见 [交付范围-V1.3](docs/交付范围-V1.3.md)。

## 文档归档说明

`docs/archive/` 保存历史过程文档（`开发进度`、`任务台账-*`、`开发计划-*`、`验收执行-*`、
`施工包/施工单`、`W3b/W4 清单`、`WorkBuddy任务单`、调度盘点、旧需求方案等）。
它们**不是**当前开发依据，仅用于追溯“当初为什么这么设计/取舍”，需要时再翻。
