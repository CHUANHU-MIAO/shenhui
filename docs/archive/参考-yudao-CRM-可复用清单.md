# 参考：yudao（ruoyi-vue-pro）CRM 模块可复用清单

> 用途：把对 `YunaiV/ruoyi-vue-pro`（MIT，40,831★，2026-12-07 仍在提交）CRM 模块的源码级调研，
> 转成**可直接排期的开发任务**。
>
> 调研方式：GitHub API 定位 + `raw.githubusercontent.com` 逐文件读取真实源码（**非文档转述**）。
> 覆盖面：客户核心 / 公海与权限 / 跟进·联系人·商机·操作日志 / 全表 DDL / 统计与前端 / 线索·合同·回款·产品 /
> **系统级权限（RBAC + DataScope）**，共 7 个分片，均给出文件级出处。
>
> ⚠️ **本文档的定位**：**参考资料 + 任务来源**，不改变任何基线。
> 冲突时优先级仍为：**V1.3 PDF > `AGENTS.md` > 现有架构文档 > 本文档**（`AGENTS.md` §0.4）。
> 本文档**不是**"推翻重来"的依据；`0002/0003` 迁移链与 `utils/customer_scope.py` 已解决的部分，
> 本文档只做**对照与补细节**。
>
> 生成时间：2026-12-08 · 分支 `shenhui1203` · 上游快照：`master @ 44e5ecef77ec1f9335160f1147a7009ec5e086f4`

---

## 0. 来源可靠性与既有前提（读取本清单前必读）

### 0.1 上游事实核查

| 项 | 核查结果 |
|---|---|
| License | **MIT**（GitHub API `license.spdx_id`），README 自述"比 Apache 2.0 更宽松，个人与企业 100% 免费使用" |
| 与 `ruoyi-office` 的关系 | **是两个不同项目**。`yuqing2026/ruoyi-office`（537★）是另一作者基于 yudao 血统做的，走了 Flowable。**代码不可混引** |
| CRM 表数量 | **21 张**（当前 master）。**没有**操作日志表（走 `system_operate_log`）、**没有**独立客户池表、**没有**统计表；产品"单位"是**字典**不是表 |
| 舞台版本 | 9 个迁移并存：`master`(JDK8/SB2.7)、`master-jdk17`(SB3.5)、`master-jdk25`(SB4.x)。本清单按 **`master`** 读取 |

### 0.2 ⚠️ 最重要的一条：**官方脚本里没有 CRM 建表语句**

`sql/postgresql/ruoyi-vue-pro.sql`（2,939,027 字节、11,193 行）**整文件逐行统计**：

| 项 | 实测 |
|---|---|
| `-- Table structure for` 的表 | **49 张**，全部是 `dual` / `infra_*`(11) / `system_*`(33) / `yudao_demo*`(5) |
| `CREATE TABLE crm_...` | **0 个** |
| 文件内 `crm_` 出现次数 | 70 次，**全部在 `system_dict_data` 的字典 INSERT 里** |

**全部方言脚本**（MySQL / PostgreSQL / Oracle / SQLServer / 达梦 / 人大金仓 / openGauss / 瀚高 / OceanBase）结论一致。

**所以：任何"从官方 PG 脚本抄 CRM DDL"的路径都不存在。** 可靠来源只有两处：

1. **官方文档** `doc.iocoder.cn/crm/*`（MySQL 语法，**特意省略** `creator/create_time/updater/update_time/deleted/tenant_id`）
2. **模块自测脚本** `yudao-module-crm/src/test/resources/sql/create_tables.sql`（3,718 字节，PG/H2 风格、**含通用字段**，但**只有 5 张表**）

### 0.3 全库 0 外键 / 0 唯一约束 / 索引极少

对本地完整 PG 主脚本计数：`FOREIGN KEY` = **0**、`REFERENCES` = **0**、`UNIQUE` = **0**、`ADD CONSTRAINT` 48 处**全是主键**、`CREATE INDEX` 28 条**全部不带 `deleted`**。

**"芋道索引都带 deleted"是流传很广的误解。** CRM 侧更严重：除 `crm_customer.owner_user_id` 外，二级索引几乎为零——`customer_id` / `contract_id` / `business_id` / `contact_next_time` 全部无索引，而 `crm_permission`（每次列表查询都要 JOIN）**连 `(biz_type,biz_id,user_id)` 都没有**。

**结论：索引设计必须自己定，不跟它。**

### 0.4 与既有迁移链的关系

当前 head 为 **`0007_customer_release_dept`**；`docs/待确认需求清单-发客户.md` C1 已裁定需 **`0010`**（`depts.segment` + `customers.segment`）。

本文档**不指定任何 revision 号**。新增 schema 一律按 `AGENTS.md` §6 规则（结构 → 回填 → 索引/约束 → 校验）并入既有链，revision 由施工时按实际 head 顺延。

### 0.5 已裁定的客户意见（与本清单相关，直接约束落地）

| 编号 | 裁定 | 对本文档的影响 |
|---|---|---|
| A1 | **超管参与业务并拥有最高权限**；**授权点下发由超管执行** | 影响 §5 权限相关任务；D96（`permission_grants` 零写入路径）成为授权点任务的前置 |
| A2 | 公共池完整档案对**总经理与超管**开放，部门经理与员工仍只看名称+地区 | 决定"字段级可见性"如何配置 |
| A5 | 释放**清空 `dept_id`**，原部门从 `customer_transfers.from_dept_id` 追溯 | 影响 §2 回收/释放任务的统计口径 |
| C1 | **板块改按部门取值**（销售部给部门打国内/国外标签） | 影响看板任务的前置 |

---

## 1. 可抄清单（Task 表）

> 难度：**低** = 直接翻译（半天内）/ **中** = 需设计（1–3 天）/ **高** = 需架构决策
> "必须改"列是**红线**：抄的时候必须同时修掉，否则把隐患搬进来。

### Task-A / 归属 · 流水 · 回收

| ID | 抄什么 | 出处 | 对应 V1.3 | 难度 | 必须改什么 |
|---|---|---|---|---|---|
| **A1** | **归属只能走专用接口**：通用 `update` 里硬把负责人字段置空，归属只能经 移交/释放/领取 三个专用方法 | `service/customer/CrmCustomerServiceImpl.updateCustomer` | **R1-8**「任何入口都不允许直接改写归属字段」 | 低 | 置空后需**回填旧值再写 diff 日志**，否则误报"删除负责人" |
| **A2** | **`owner_time` 独立计时字段**：回收判定用它而非 `update_time`，任何编辑不刷新计时 | `crm_customer.owner_time` | R5-3 停滞判定、§5.4 回收候选 | 低 | yudao **进池时不清空** `owner_time` → 下游会把公海客户误判为"有主"。建议**进池时一并置 NULL** 或加 `pooled_at` |
| **A3** | **归属变更流水表** `(biz_type, biz_id, pre_owner_user_id, post_owner_user_id)`，**`post` 为 NULL 表示进公海** | `dal/dataobject/permission/CrmOwnerRecordDO` | `AGENTS.md` §2.6 + §5-7 归属流水 | 低 | ① yudao **只在公海路径写**，`transferCustomer` 不写 → **我们让移交也写**；② 需补 `reason` / `operator_id` / `source` |
| **A4** | **双阈值回收 + `min()` 倒计时 + 提前提醒窗口**（成交超期看 `owner_time`；跟进超期看 `owner_time` + `contact_last_time`，含 NULL=从未跟进） | `dal/mysql/customer/CrmCustomerMapper.selectListByAutoPool`、`buildPutPoolRemindCustomerQuery` | §5.4 三类回流、停滞阈值 | 低 | `max(expire-notify, 0)` 防负数直接抄；但**回收与提醒的基准字段必须统一**（yudao 两处算法不一致） |
| **A5** | **批量操作单条隔离**：逐条独立事务 + `try/catch` 吞异常 + 返回成功条数 | `CrmCustomerServiceImpl.autoPutCustomerPool` | §6.3「失败条目单独返回原因，不整体回滚」 | 低 | APScheduler 下必须补 **Redis 任务锁 + 分批 + `FOR UPDATE SKIP LOCKED`**（yudao 三者全无，并发重跑会重复写流水） |
| **A6** | **锁定语义全链路一致**：锁定的客户不回收、不可领取/分配、不可手动入池、不计入倒计时 | `selectListByAutoPool`、`validateCustomerIsLocked`、`lockCustomer` | §5.3 R2-6 | 低 | 用一个状态位覆盖 4 条链路，实现成本极低 |

### Task-B / 权限与数据范围

| ID | 抄什么 | 出处 | 对应 V1.3 | 难度 | 必须改什么 |
|---|---|---|---|---|---|
| **B1** | **场景枚举收敛取数视角**：`OWNER`(我负责的) / `INVOLVED`(我参与的) / `SUBORDINATE`(下属负责的)，配一个统一的数据范围构造函数 | `enums/common/CrmSceneTypeEnum`、`util/CrmPermissionUtils.appendPermissionCondition` | `AGENTS.md` §2.4「所有查询、详情、导出、AI 工具共用同一数据范围函数」 | 中 | `INVOLVED` 实现是 `innerJoin(权限表)` + `level in (READ,WRITE)` + `ne(owner_user_id, 自己)` → **天然排除自己主负责的客户，避免"主负责+协办"重复计数**，这个写法值得照搬 |
| **B2** | **三级权限用等值函数而非数值比较**：`OWNER(1) / READ(2) / WRITE(3)`，注释写 `OWNER > WRITE > READ` 但**数值与强弱无关** | `enums/permission/CrmPermissionLevelEnum`、`isUserPermissionValid` | §3.4 权限矩阵 | 低 | 语义：要求 READ 时 OWNER/READ/WRITE 都过；要求 WRITE 时 OWNER/WRITE 过；要求 OWNER 时**只有 OWNER 过**。跨语言时**别把"数值大=权限大"写反** |
| **B3** | **公海数据对所有人默认可读**：无权限行 + 要求 READ → 放行；有权限行但无 OWNER + 要求 READ → 放行 | `CrmPermissionAspect.validatePermission` | §5.1 公共池开放范围 | 低 | 需与 A2 裁定（总经理/超管可看完整档案）配合，不能全放开 |
| **B4** | **转移时老负责人"降级为协办"而非直接移除**：`oldOwnerPermissionLevel == null` → 移除；传 READ/WRITE → 保留为团队成员 | `CrmPermissionServiceImpl.transferPermission` | §3.3 表 3-2 协办人 | 中 | 并校验"老负责人级别只能是只读/读写"→ **防出现第二个负责人** |
| **B5** | **客户转移可勾选级联**：`toBizTypes` 列举要连带转移的子对象，且**只转移原负责人名下的** | `CrmCustomerTransferReqVO`、`CrmCustomerServiceImpl.transfer` | §6.2 R3-4 | 低 | 对应"移交只转移主负责人归属，协办关系默认保留，可选择清空" |

#### Task-B-2 / 系统级权限（RBAC + DataScope）——**P0-2 的主要参照**

> 与 CRM 的记录级 ACL 是**两套完全独立的机制**（证据见 §3.1）。这一组是"功能权限 + 部门数据范围"的正解。

| ID | 抄什么 | 出处 | 对应 V1.3 | 难度 | 必须改什么 |
|---|---|---|---|---|---|
| **B6** | **权限串即菜单/按钮行**：`permission`（`${系统}:${模块}:${操作}`）存在菜单表上，一份数据同时服务前端按钮显隐与后端接口校验；**取权限串必须先于建菜单树**（按钮会被从树里移除） | `dal/dataobject/permission/MenuDO.permission`、`controller/admin/auth/AuthController.getPermissionInfo` | §3.4 权限矩阵 | 低 | 需与 A1 裁定（超管参与业务 + 授权点下发）配合 |
| **B7** | **反向查询 + 双侧缓存 + 严格模式**：`permission → menuIds`、`menuId → roleIds` 各自缓存；**权限串找不到菜单也判无权限** | `PermissionServiceImpl.hasAnyPermission` | §2.3「权限必须服务端强制校验」 | 低 | ⭐ 这一行是防**"权限串拼错反而放行"**的经典漏洞，务必抄 |
| **B8** | **数据范围三态结构 `{all, self, dept_ids}`**，构造时**默认全 false / 空集**（fail-closed），只有显式命中才置真 | `framework/yudao-common/.../biz/system/permission/dto/DeptDataPermissionRespDTO` | §3.1 数据可见范围；`AGENTS.md` §4 P0-2 | 低 | 无 `onlySelf` 字段；三态是设计精髓 |
| **B9** | **数据范围五档**：`ALL(1) / DEPT_CUSTOM(2) / DEPT_ONLY(3) / DEPT_AND_CHILD(4) / SELF(5)` | `enums/permission/DataScopeEnum` | §3.1 | 低 | ⚠️ **缺一档"我负责的部门及子部门"——必须自己补**，见 §3.2 |
| **B10** | **零权限 = 恒假条件**（`WHERE null = null`），**绝不返回 null**（null 意味着"不加条件"＝全量放行） | `DeptDataPermissionRule.getExpression` | §2.3 | 低 | 你们用 `Customer.id.is_(None)` 等价实现 |
| **B11** | **组合语义写死并写进注释**：**角色之间 = 并集**；**`dept_ids` 与 `self` 之间 = OR**（`WHERE dept_id IN (...) OR owner_id = :uid`） | `DeptDataPermissionRule.getExpression` 注释原文 | — | 低 | 不写清，实现者必然写成"取最严"或 AND |
| **B12** | **子部门递归 = 本部门 ∪ 全部子孙**，逐层 BFS + 空集终止 + 防环；结果缓存，且**构建缓存时必须关闭数据范围** | `DeptServiceImpl.getChildDeptList`、`getChildDeptIdListFromCache` 的 `@DataPermission(enable=false)` | §3.1 | 低 | 注释原文：**"禁用数据权限，避免建立不正确的缓存"** |
| **B13** | **批量操作前先整体校验数据范围**，任一超出则**整体拒绝** | `DeptServiceImpl.validateDeptListDataScope` | §6.3、R6-3 批量移交/批量释放 | 低 | ⭐ 源码注释：**"数据权限插件只会删除范围内的部门，导致批量删除时『部分成功』"** → 与 V1.3"失败条目单独列出、不整体回滚"需**明确取舍**（见 §4 待确认） |
| **B14** | **显式逃生舱 + 强制写原因**：注解关（`@DataPermission(enable=false)`）、规则筛（`includeRules`/`excludeRules`）、编程关（`executeIgnore`）三种粒度，且**每个使用点都注释"为什么必须关"** | `framework/datapermission/core/annotation/DataPermission`、`util/DataPermissionUtils` | §2.4 | 中 | 对应 Flask 的 `with_data_scope_disabled()` 上下文管理器；例外必须可审计 |
| **B15** | **授权接口必须做提权校验**：不能改自己角色 / 不能授予自己没有的角色 / 不能授予超出自身数据范围的数据范围 | ⚠️ **yudao 缺失**，见 §2 N25 | §3.4「授权调整留痕」；**D96 授权点下发** | 中 | ⭐ 这是 yudao 最明显的漏洞，**我们不能照抄**；与 D96 一起设计 |
| **B16** | **超管保护**：`super_admin` 是角色数据行（**不是 `*:*:*` 通配串**，通配串只存在于前端指令）；禁止通过 API 创建该 code 的角色（`ROLE_ADMIN_CODE_ERROR`）；内置角色不可删改（`ROLE_CAN_NOT_UPDATE_SYSTEM_TYPE_ROLE`） | `RoleCodeEnum`、`RoleServiceImpl.validateRoleForUpdate`、`PermissionServiceImpl.hasAnyPermissions` | A1 裁定 | 低 | 超管**用配置/启动参数**表达比用 DB 角色行更安全（否则等于一个可被授予的角色） |
| **B17** | **权限串加唯一约束 + 命名格式校验** | ⚠️ **yudao 缺失**（`MenuServiceImpl` 只校验父菜单、同级名唯一、`componentName` 唯一） | §2.3 | 低 | `permissions` 表加 `UNIQUE(code)` + `^[a-z_]+:[a-z_]+:[a-z_]+$` |
| **B18** | **数据范围结果放请求级、只读上下文**（Flask `g`），权限变更后主动失效 | ⚠️ yudao 存在可变的 `LoginUser.context` 缓存，有陈旧风险 | §2.4 | 低 | 不要抄它的"可变 Map + 请求内缓存" |

### Task-C / 主子表 · 配置 · 单据

| ID | 抄什么 | 出处 | 对应 V1.3 | 难度 | 必须改什么 |
|---|---|---|---|---|---|
| **C1** | **主子表 diff 三段式更新**：按主键比出新旧集合的 insert/update/delete 三组，**不全删全插** | `CrmContractServiceImpl.updateContractProductList`、`CrmBusinessStatusServiceImpl.updateBusinessStatusList` | 二期 P2「合同/订单推动客户阶段」 | 低 | 封装成通用 `sync_children(old, new, key)`，一次解决合同明细 / 阶段字典 / 协办人列表 |
| **C2** | **配置表被使用后冻结**：`count > 0` 则禁改禁删 | `CrmBusinessStatusServiceImpl` | §2.7 配置优先 + 历史一致性 | 低 | 阶段字典、释放原因字典都应加这条 |
| **C3** | **跨字段条件必填**：`enabled == true` 时超期天数字段必填 | `CrmCustomerPoolConfigSaveReqVO.isContactExpireDaysValid()` | §2.7 配置化 | 低 | 对应 Pydantic `model_validator(mode="after")` 或 WTForms `validate_<field>` |
| **C4** | **单据编号生成**：前缀 + `yyyyMMdd` + Redis INCR + 落库前二次查重 | `dal/redis/no/CrmNoRedisDAO`、`createContract` | 合同/回款编号 | 低 | 沿用我们已规划的 Redis；PG 退化方案可用 sequence |
| **C5** | **剩余可回款额校验**：统计口径**含 PROCESS（审批中）**+ 更新时排除自身 + `compareTo` 比较 + 报错回传剩余额 | `CrmReceivableServiceImpl.validateReceivablePriceExceedsLimit` | 二期合同/回款 | 低 | 四个细节都值得照搬，尤其"含审批中"防并发超收 |
| **C6** | **删除前三项引用校验**并抛出**带业务类型名的可读错误**（"存在【联系人】"） | `CrmCustomerServiceImpl.validateCustomerReference` | R1-10 逻辑删除 | 低 | 比外键报错友好得多，"能不能删"是业务规则不是 DB 规则 |

### Task-D / 操作日志

| ID | 抄什么 | 出处 | 对应 V1.3 | 难度 | 必须改什么 |
|---|---|---|---|---|---|
| **D1** | **操作日志可读化 4 层**：注解声明（`@LogRecord`）+ 模板常量集中 + `IParseFunction` 名字翻译 + `_DIFF` 字段级差异 | `framework/operatelog/core/`（16 个类）、`enums/LogRecordConstants`（12 TYPE / ~44 组） | §8.5 可维护性、审计留痕 | **中** | Python 无 AOP → **装饰器 + `contextvars`** 传 `OLD_OBJECT`；模板 `{函数名{#参数}}` 用正则 + 注册表替换 |
| **D2** | **翻译函数三条铁律**：空值短路、查不到返回 `""`、**绝不因翻译失败回滚业务** | 各 `*ParseFunction.apply` | — | 低 | 需补告警埋点（yudao 静默丢） |
| **D3** | **动态日志标题**：用三元表达式让 锁定/解锁、领取/分配、导入/更新 **共用一条定义** | `CRM_CUSTOMER_LOCK_SUB_TYPE` 等 5 处 | — | 低 | 减少文案维护量 |
| **D4** | **`executeBefore()` 控制"先翻译还是先对比"**：返回 true 时日志显示 `等级：【A(重要客户)】->【B】` 而非 `1->2` | `IParseFunction.executeBefore` | — | 低 | 16 个实现里只有 1 个返回 false（附 PR 引用），说明是踩过坑的开关 |
| **D5** | **diff 准确性的两个实战技巧**：① 旧对象必须是**同一 VO 类型**的快照；② 手工抹平"会被误报成变更"的字段 | `updateContact` / `updateBusiness` 的 `setOwnerUserId(old...)` | — | 低 | 这两条不做，日志会误报"负责人：张三 → 空" |

### Task-E / 跟进 · 联系人 · 冗余回写

| ID | 抄什么 | 出处 | 对应 V1.3 | 难度 | 必须改什么 |
|---|---|---|---|---|---|
| **E1** | **写跟进时冗余回写主表**：`follow_up_status` / `contact_last_time` / `contact_next_time` / `contact_last_content` 四件套，由写入方一次性同步 | `CrmFollowUpRecordServiceImpl.createFollowUpRecord`（五路联动）+ `updateCustomerFollowUp` | **F1-2 列表列「最新进展 / 停滞天数」** | 低 | 客户列表**免 JOIN** 即可排序筛选；注意 yudao 各主对象回写字段**不对称**（商机表无 `contact_last_content`，接收了参数却不用） |
| **E2** | **多态关联** `biz_type` + `biz_id` 表达"跟进属于谁" | `dal/dataobject/followup/CrmFollowUpRecordDO` | §14.2 核心实体 | 低 | 一张跟进表服务客户/联系人/商机/合同 |
| **E3** | **`contact_next_time` 派生 backlog 三态**（今日需联系 / 已逾期 / 已联系），**不存 status 列** | `CrmCustomerPageReqVO.CONTACT_TODAY/EXPIRED/ALREADY` + Mapper | §3.1「下次跟进」 | 低 | 状态是**时间窗口的函数**，存 status 必有"过期没人改"的脏数据。**但必须补 `contact_next_time` / `contact_last_time` 索引**（yudao 没建） |
| **E4** | **`@AssertTrue` 做"二选一必填"** | `CrmBusinessUpdateStatusReqVO.isStatusValid()` | — | 低 | 跨字段校验的干净写法 |
| **E5** | **关键字段禁止走通用更新接口**：`updateBusiness` 里 `setOwnerUserId(null).setStatusTypeId(null)` | `CrmBusinessServiceImpl.updateBusiness` | §3.1「关键字段修改二次确认并留痕」 | 低 | 阶段只能走专用接口、负责人只能走 transfer → 便于挂独立权限、独立日志、二次确认 |

### Task-F / 导入导出

| ID | 抄什么 | 出处 | 对应 V1.3 | 难度 | 必须改什么 |
|---|---|---|---|---|---|
| **F1** | **导入三桶结果**：`createNames` / `updateNames` / `failureNames(名称→原因)` + `updateSupport` 开关 | `CrmCustomerImportRespVO` + `importCustomerList` | **F-02 批量导入、R4-2 逐行查重不中断** | 低 | ⚠️ **yudao 无 `@Transactional`** → 中途异常时已插入行已提交、返回整体失败但部分成功。**我们必须整体事务 + 逐行结果** |
| **F2** | **导入模板用同一 schema 生成**（含示例行），模板与解析器永不漂移 | `CrmCustomerController.importTemplate` + `CrmCustomerImportExcelVO` | F-02 | 低 | openpyxl 更直接 |
| **F3** | **导出下拉框三件套**：字典 sheet + 命名区域 + `DataValidation(STOP)`；**前 2000 行 / 选项数升序 / 空源跳过** | `framework/excel/core/SelectSheetWriteHandler` | 导入体验 | 中 | 三条工程细节都是踩过坑的（否则 Excel 抛 `FormulaParseException`），别省 |
| **F4** | **`Long` 导出转文本**防精度丢失 | `ExcelUtils.LONG_STRING_CONVERTER` | 税号 / 18 位编号 | 低 | openpyxl `number_format="@"` |
| **F5** | **地区 id ↔ 全路径字符串双向转换**（`省/市/区`） | `framework/excel/core/AreaExcelColumnSelectFunction` + `AreaConvert` | `region_code` 字段 | 中 | 需自建地区字典；对业务用户友好得多 |

### Task-G / 统计（SQL 技巧）

| ID | 抄什么 | 出处 | 对应 V1.3 | 难度 | 必须改什么 |
|---|---|---|---|---|---|
| **G1** | **维度字典表当主表 LEFT JOIN 事实表**：过滤条件全放 `ON`（不放 `WHERE`）、用 `COUNT(fact.id)` 而非 `COUNT(*)` | `CrmStatisticsFunnelMapper.xml` → `selectBusinessSummaryListGroupByStatus` | §8.3 阶段分布 | 低 | 没有数据的阶段**自动返回 0 行**，前端不用补零 |
| **G2** | **条件聚合一趟出分子分母**：`SUM(CASE WHEN ... THEN 1 ELSE 0 END)` | `selectBusinessInversionRateSummaryByDate` | 看板转化率 | 低 | 一趟扫描同时拿分母与分子 |
| **G3** | **三分支 CASE 用 NULL 表达"未填写"**：已成交=1 / 未成交=0 / **未填写=NULL**，`SUM` 天然跳过 | `CrmStatisticsPortraitMapper.xml` | 看板统计准确性 | 低 | 未填写不污染成交率 |
| **G4** | **派生表先压一对一再 JOIN**：`LEFT JOIN (SELECT contract_id, SUM(price) ... GROUP BY contract_id)` | `CrmStatisticsPerformanceMapper.xml` → `selectContractSummary` | 二期合同/回款看板 | 低 | 规避"JOIN 明细后 SUM 被成倍放大"的经典错，并顺手算出未回款额 |
| **G5** | **归属流水同时支撑统计**：`pre/post_owner_user_id IS NULL` 直接区分「释放进池」vs「从池领取」，**不建事件类型列** | `CrmOwnerRecordMapper.xml` → `selectPoolCustomerPutCountByDate` | §8.2 回收与释放 | 低 | 一张流水表同时解决审计与看板 |

### Task-H / 前端模式（如有 Web 层改造时参考）

| ID | 借鉴点 | 出处 | 难度 |
|---|---|---|---|
| **H1** | **详情页 = Header(按钮 slot) + 多 Tab**；子列表独立成 `components/`，用 `bizType`/`bizId` 两个 prop **跨详情页复用** | `views/crm/customer/detail/index.vue`、`business/components/BusinessList.vue` | 低 |
| **H2** | **用 Tab 承载数据范围**（我负责的/我参与的/下属负责的 → `sceneType`） | `views/crm/customer/index.vue` | 低 |
| **H3** | **操作日志用时间轴**（`el-timeline` + 用户类型色 dot），组件与业务解耦 | `components/OperateLogV2/src/OperateLogV2.vue` | 低 |
| **H4** | **schema 驱动表格**：`columns` 数组 + 列设置，用户偏好**叠加而不写回源列** | `components/Table/src/Table.vue` | 低 |
| **H5** | **统计页 Tabs + `lazy` + 子组件 `defineExpose({loadData})` + 父页 switch 分发**；图与表同源一次取数 | `views/crm/statistics/customer/index.vue` | 低 |
| **H6** | **按钮级权限指令**：值必须为数组（写错抛错）、`*:*:*` 通配、可与 `v-if` AND 叠加 | `directives/permission/hasPermi.ts` | 低 |

---

## 2. 明确不要抄（否则把隐患搬进来）

| # | 是什么 | 为什么不能抄 | 我们要怎么做 |
|---|---|---|---|
| **N1** | **公海入池与领取校验不同源** | `putCustomerPool(id)` 只校验 `lockStatus`、**不校验 `dealStatus`**；而 `receiveCustomer` 校验成交状态 → **已成交客户可被放进公海，然后没人能领取（公海死单）** | 入池/出池校验条件**必须同源**，共用一个校验函数 |
| **N2** | **切面对无登录用户直接放行** | `if (getUserId() == null) return;` → 定时任务/异步/AI 工具**静默绕过数据范围** | 改**显式 `system_call=True` 白名单**，不凭 `user is None` 判断 |
| **N3** | **权限表无唯一索引 + 批量防重是三个 IN 的笛卡尔积** | 会假阳性误判"已存在"；并发领取会留下**两条 OWNER 记录** | 加 `UNIQUE(biz_type, biz_id, user_id)`，按元组精确判定 |
| **N4** | **统计模块数据范围由参数决定** | 只有功能权限点，`deptId`/`userId` 全由请求传 → **改参数即可查任意部门/员工** | 数据范围**下沉到 WHERE**，复用同一数据范围函数 |
| **N5** | **操作日志无结构化前后值** | `action` 是渲染文本、`extra` 是自由 JSON → **"阶段从 A 变到 B"只能字符串匹配、无法走索引** | 阶段流水**必须结构化**：`pre_value`/`post_value`/`reason`/`source` 独立列 + 索引 |
| **N6** | **导入无事务** | 见 F1"必须改" | 整体事务 + 逐行结果 |
| **N7** | **全库 0 外键 / 0 唯一约束** | 数据质量全靠应用层 | `tax_no` 用**部分唯一索引** `WHERE deleted = false` |
| **N8** | **CRM 表几乎无二级索引** | `crm_permission` 是每列表都 JOIN 的表却没索引 | **索引自己定** |
| **N9** | **`owner_user_id` 用 `varchar(256)` 存**（`crm_contact`） | 与 DO 的 `Long` 语义不符，是历史退化 | 用 `bigint` |
| **N10** | **`varchar` 存 ID 数组**（`user_ids`/`dept_ids` 2048、`business_ids`/`contact_ids` 255） | **无法 JOIN、无法约束、超长静默截断** | PG 用 `bigint[]` + GIN 或关联子表 |
| **N11** | **关联表"先查后插"判重** | 并发下仍会插重复行 | 唯一约束兜底 |
| **N12** | **PG 脚本无 `ON UPDATE CURRENT_TIMESTAMP`** | MySQL 48 处 → PG 0 处；照搬则 `update_time` 永不自动更新 | SQLAlchemy `onupdate=func.now()` |
| **N13** | **PG 脚本 `id int8 NOT NULL` 无默认值**（靠独立 SEQUENCE + ORM 取号） | 纯 SQL INSERT 直接失败 | `GENERATED BY DEFAULT AS IDENTITY` / `BIGSERIAL` |
| **N14** | **跟进记录无修改接口、无更正/作废**；`content` 只有 `@NotEmpty`、**无最小字数** | 写错只能删了重填 | R5-1 要求**≥10 字**；R5-5 要求**可更正不可删除**、保留原文与更正原因 |
| **N15** | **无首要联系人**（`master` 是"关键决策人"，无唯一性） | 客户"主要对接人"无法表达 | 需自研 `primary_contact_id` 并保证唯一 |
| **N16** | **阶段可任意跳转/回退，无方向校验** | 只校验"终态锁死"+"新旧不能相同" | R1-13 要求回退**须经理确认** |
| **N17** | **用 `set null` + ORM 默认策略保护字段** | 一旦给该字段加 `ALWAYS` 策略，**负责人会被清空直接掉进公海**（定时炸弹） | 用显式校验，不用 `null` 表达"不改" |
| **N18** | **操作日志查询默认不分页**（`PAGE_SIZE_NONE` 全量返回） | 老客户日志几千条会全量返回 | 必须分页 |
| **N19** | **团队成员名单接口无数据权限注解** | 任何登录用户知道 `bizType/bizId` 就能读到名单 | 加数据范围校验 |
| **N20** | **操作日志接口的数据权限是事后补的**（issue #1305） | 第一版就该有 | 我们第一版就带上 |
| **N21** | **统计 10 类里 9 类无分页**；`selectContractSummary` 返回明细级全量 | 最可能爆的接口 | 明细单独分页 |
| **N22** | **两处疑似计算 bug**：`getFollowUpSummaryByDate` 字段赋值颠倒；`getCustomerDealCycleByDate` 把已算好的**平均值再求和** | 未独立复核，供避坑 | 写对应统计时别照搬 |
| **N23** | **若干 SQL 卫生问题**：`end_status = 1` 硬编码魔法值、重复 `contract.deleted = 0`、别名风格不一致、遗留 TODO 注释 | — | 魔法值走枚举、清理死条件 |
| **N24** | **第三方"完整 dump"含真实业务数据** | 含客户名称、手机号、密码哈希 | **禁止进仓库/生产**（`AGENTS.md` §7.7） |
| **N25** | **三个授权写接口无任何提权校验**：`assign-user-role` / `assign-role-menu` / `assign-role-data-scope` 只校验权限串，`assignUserRole` 全文只做差集增删 | 拿到 `assign-role-data-scope` 的人可**直接把某角色 `dataScope` 改成 `ALL(1)` → 数据全通**。自授 `super_admin` 被 `ROLE_ADMIN_CODE_ERROR` 挡住（该 code 只能在种子数据里存在），但**改数据范围这条路是通的** | 补三条硬校验（B15）：不能改自己角色 / 不能授予自己没有的角色 / 不能授予超出自身数据范围的数据范围 + 留痕 |
| **N26** | **"登录用户为空就放行"** | ① `CrmPermissionAspect.doBefore` 第一句 `if (getUserId() == null) return;`（记录级 ACL）；② `SecurityFrameworkServiceImpl.hasAnyPermissions` 里 `if (skipPermissionCheck()) return true;`（跨租户时功能权限也一起放行） | 内部调用走**显式服务账号/内部 API**；APScheduler 任务与 AI 工具传 `system_call=True` 白名单，**不凭 `user is None` 判断** |
| **N27** | **未注册表的查询静默无过滤** | `DeptDataPermissionRule` 只对 `getTableNames()` 命中的表生效，而唯一注册方只注册了 `system_users` / `system_dept` → **任何未注册表的查询根本不会被改写** | 我们的数据范围函数由 repository 统一出口，**默认必须显式传范围**，忘传就报错而不是静默全量 |
| **N28** | **业务表冗余 `dept_id` + JSqlParser 字符串重写** | 源码 javadoc 自己承认：**"当用户修改部门时，冗余的 dept_id 若不修改，则会导致用户看不到之前的数据"**；且列名是硬编码常量（`dept_id`/`user_id`），扩展维度只能另写 `DataPermissionRule` | 改用 **SQLAlchemy 条件对象**，类型安全、可单测、不依赖列名常量；并且**显式选一种"换部门后历史可见性"策略并写进迁移** |
| **N29** | **数据翻译检测靠遍历线程栈**（`isTranslateCall()` 每次查询 `Thread.currentThread().getStackTrace()`） | 既慢又脆（依赖 easy-trans 的类名） | 用显式上下文标记，不要反射栈 |
| **N30** | **多租户机制全套餐** | `TenantBaseDO.tenant_id`、`MenuDO @TenantIgnore` + 租户套餐菜单过滤、`LoginUser.visitTenantId`、`RoleCodeEnum.TENANT_ADMIN`、`@DSTransactional`、`@KeySequence` | **单租户一律不引入**。⚠️ 若复制它的 `BaseDO` 而删了 `tenant_id` 列，自动拼 `tenant_id = ?` 会报错——**两头必须一起改**（见 §0.6） |

---

## 3. 必须自研（yudao 完全空白）

**这几块恰好是 V1.3 的核心，所以"抄不到"是必然的。**

| 缺口 | yudao 现状 | 我们的条款 |
|---|---|---|
| **客户阶段字段** | `CrmCustomerDO` 20 个字段里**没有 `stage`**，只有 `dealStatus` 布尔 | §5 红线 `stage` 六值 |
| **阶段流水** | **无任何 stage_history 表**（`dal/dataobject/business` 只有 4 个 DO） | §3.1「阶段流水记录前后值、操作人、来源、原因」；`AGENTS.md` §4 P0-1 |
| **认领审批** | `receiveCustomer` 直接写 `owner_user_id`，**无审批单、无 `claim_status`** | §5.2 F2-2/F2-3 **批准制** |
| **回收候选 + 二次复核** | **完全没有**；只有"到点自动掉公海" | §5.4 三选一复核、延长跟进最长 180 天且只可续一次 |
| **释放原因字典** | `putCustomerPool` **不记录原因** | §5.5 表 5-4 十个编码 |
| **中文名称归一查重** | 只有 `selectByName` 精确匹配，无归一、无税号、无相似度 | §7 查重五维度；B4 归一规则 |
| **协办人责任模型** | "团队成员"是 READ/WRITE 权限行，**无 0–5 上限、无"不计业绩"语义** | §3.3 表 3-2 |
| **客户关联关系** | 无 | §13 双向单条、上限 20 条 |
| **钉钉组织 / 审批接入** | 只有钉钉**登录**集成 | §10、§11 |
| **部门维度数据范围** | 靠"下属继承"（`dept.leader_user_id` 展开本部门+子部门）；**同级同事 / 公海 / 离职调岗都看不到**；且上级可过 **OWNER 级校验（可删下属客户）** | §3.1「部门经理看本部门」 |
| **下次跟进提醒** | `nextTime` 只写不推；三个常量只是**列表筛选** | §3.1「进展时间轴、下次跟进、停滞预警」 |
| **健康度模型** | 无 | §12.4 四维加权 |
| **参数版本化** | 配置为全局单例；无"按部门覆盖 + 历史评分留档" | §12.4「历史评分按当时参数留档，不回溯改写」 |

### 3.1 权限体系的"两套平行"关系（证据）

系统级（DataScope）与 CRM 记录级（`crm_permission`）**完全独立、零复用**，四条证据：

1. `yudao-module-crm/framework/` 下只有 `excel` / `operatelog` / `permission` / `web`，**没有 `datapermission` 包**
2. `DeptDataPermissionRule` 只对**注册过的表**生效，而唯一注册方是 system 模块，**没有任何 CRM 表被注册**（→ 即 N27）
3. 机制不同：系统级是 `MultiDataPermissionHandler` + JSqlParser 的**透明 WHERE 重写**；CRM 是 `@CrmPermission` + AspectJ `@Before` 的**显式抛异常** + 列表查询显式 `innerJoin(CrmPermissionDO)`
4. "下属"语义来源不同：CRM 用 `dept.leader_user_id` 展开，与 `DataScopeEnum` 五档**无交集**

### 3.2 ⭐ DataScope 表达不了"我负责的部门"（必须自己补）

`getDeptDataPermission` 取部门的方式是 `userService.getUser(userId).getDeptId()`（我**所属**的部门），
**整个方法里 `DeptDO.leaderUserId` 从未被使用**。而 `leaderUserId` 只在 `getUserListBySubordinate` 里出现，且该方法**只被 CRM 的 `@CrmPermission` 体系调用**。

→ yudao 把"部门经理"语义放在 CRM 的 ACL 里实现，而不是系统级 DataScope。后果：`DEPT_AND_CHILD` 只在"经理本人也挂在该部门"时**近似**成立；若组织形态是"经理挂总部、同时负责下级部门"（`leader_user_id` 正是这种建模），**DataScope 完全表达不了**。

**我们的做法**：抄它的分档思路（B8/B9/B10/B11/B12），但**补一档"我负责的部门及子部门"，输入用 `dept.leader_id` 而非 `user.dept_id`**。

同时注意它自己的_**下属继承**实现有漏与放大（见 `docs/archive/参考-yudao-CRM-可复用清单.md` N26 与 §3.3）：

| 场景 | yudao | 我们 V1.3 要求 |
|---|---|---|
| 本部门客户，负责人是**下属** | ✅ 可见 | ✅ |
| 本部门客户，负责人是**同级同事** | ❌ 看不到 | ✅ 应该看到 |
| 本部门客户，在**公海**（无负责人） | ❌ 看不到 | 公共池另有规则 |
| 负责人**离职/调岗到别部门** | ❌ 看不到 | ✅ 应随 `dept_id` 归属 |
| 上级对下属的 OWNER 级数据 | ✅ **可过 OWNER 校验（含删除）** | ⚠️ 需按表 3-3 显式限制 |

---

## 4. 授权点（D96）现状与施工入口

**⚠️ 更正**：`docs/archive/开发进度-V1.3.md` 记录的 **D96「`permission_grants` 零写入路径」已不成立**。2026-12-08 实读结论：

| 项 | 实测 |
|---|---|
| 服务层 | ✅ `services/permission_grant_service.py`（493 行）—— 授予/撤销/幂等/有效期/审计/超管强制 |
| 路由与界面 | ✅ `blueprints/grants.py` → `/admin/grants`、`/admin/grants/<uid>`、`/save`、`/grant`、`/revoke` |
| 读取路径 | ✅ `utils/context_factory.build_permission_context` 已读 role/dept/user 三层 subjects |
| 测试 | ✅ `tests/test_permission_grants.py` |

**真实缺口**：`permission_grant_service.SUBJECT_USER = "user"`，模块注释明确「**只下发个人授权点**……角色/部门两层保持只读」。而 V1.3 §3.2 要求「按**角色、部门、个人三层**分配」。
→ 下一阶段任务是**补 role/dept 两层 + 补"个人 > 角色 > 部门"优先级**（现状是简单 `set` 并集，**没有优先级**），不是从零建。

**与"可自定义动作"的关系**：授权点决定"**谁能发起某动作**"，工作流引擎决定"发起后怎么流转"。两者应一起设计（见 `docs/设计-审批流引擎-V1.3.md`）。

**施工入口**：`docs/archive/施工包-权限与数据范围-V1.3.md`（PK-01 负责三层补全；PK-00 已裁定超管口径）。

---

## 5. 排期建议（投入产出比排序）

**如果只抄 6 样：**

1. **A3 归属变更流水** —— 补 `reason`/`operator_id`/`source`，并**让移交也写**（yudao 不写）
2. **A2 + A4 组合** —— `owner_time` 独立计时 + 双阈值回收 + 提前提醒窗口，三件套一起做，保证回收与提醒口径统一
3. **C1 `sync_children()`** —— 一次性解决合同明细、阶段字典、协办人列表
4. **D1 操作日志装饰器** —— 但要**另建结构化流水**（N5），不要指望它替代阶段流水
5. **F1 + F2 导入三桶 + 模板同源** —— 直接对应 F-02
6. **H1 前端 `bizType`/`bizId` 复用型子列表组件** —— 客户详情的联系人/商机/合同/关联卡片全用它

**必须同步做的加固（否则埋雷）：** N1（入池领取同源）、N2（system_call 白名单）、N3（权限唯一索引）、N4（统计数据范围）、N5（流水结构化）、N6（导入事务）、**N25（授权接口防提权）**、**N27（数据范围必须显式传）**。

---

## 5.1 权限相关任务的施工顺序（P0-2 + D96）

权限这块**必须一次做对**，因为它同时是 P0-2（数据范围）、D96（授权点下发）和"可自定义动作"的共同基座。
建议顺序：

| 步 | 做什么 | 对应 Task | 为什么这个顺序 |
|---|---|---|---|
| 1 | 权限串治理：`permissions` 表加 `UNIQUE(code)` + 格式校验 | **B17** | 先有稳定的权限标识，后面才有可靠的校验 |
| 2 | 严格模式：权限串查不到 → 判无权限 | **B7** | 一行代码，防"拼错就放行" |
| 3 | 数据范围三态 + 五档 + `WHERE FALSE` + 组合语义（并集 / OR） | **B8 B9 B10 B11** | 这是 `customer_scope.py` 的骨架 |
| 4 | **补"我负责的部门及子部门"档**（`dept.leader_id`） | §3.2 | ⭐ yudao 的缺口，也是 V1.3 §3.1 的正解 |
| 5 | 子部门递归 + 缓存（缓存构建时关数据范围） | **B12** | 避免污染缓存 |
| 6 | 场景枚举 `OWNER` / `INVOLVED` / `SUBTREE` 收口取数 | **B1** | `INVOLVED` 用 `level in (读,写) and owner != 自己` 防重复计数 |
| 7 | 批量操作统一范围校验 | **B13** | 与 V1.3"失败条目单独列出"需**先定取舍**（见下） |
| 8 | **授权接口补三条防提权校验 + 留痕** | **B15**（N25） | ⭐ D96 的核心；不补就是"拿到授权接口=数据全通" |
| 9 | 数据范围放请求级只读上下文 | **B18** | 避免可变缓存陈旧 |

**⚠️ 第 7 步有一个必须先定的取舍**：

| 来源 | 主张 |
|---|---|
| yudao `validateDeptListDataScope` | 任一超范围 → **整体拒绝**（理由是插件"只删范围内的"会造成"部分成功"） |
| V1.3 §6.3 / R6-3 | 「**失败条目单独返回原因，不整体回滚**，避免一条异常导致整批不生效」 |

**两者冲突。** 建议口径：**"权限范围"类错误整体拒绝（属于调用方错误，整批都不该做）；"业务规则"类错误逐条返回（属于数据问题，不该拖累整批）**。这条建议记入 `docs/待确认需求清单-发客户.md` 待客户确认。

---

## 6. 变更记录

| 日期 | 变更 |
|---|---|
| 2026-12-08 | 初版。基于 6 分片源码级调研（客户核心 / 公海权限 / 跟进联系人商机 / 全表 DDL / 统计前端 / 线索合同回款产品）合并去重 |
| 2026-12-08 | 并入**系统级权限（RBAC + DataScope）**调研：Task-B 扩为 B1–B18（新增 B6–B18）；「不要抄」新增 N25–N30；新增 §3.1（两套权限平行的证据）、§3.2（DataScope 表达不了"我负责的部门"）、§5.1（权限任务施工顺序 + 批量校验取舍待确认） |
</content>
