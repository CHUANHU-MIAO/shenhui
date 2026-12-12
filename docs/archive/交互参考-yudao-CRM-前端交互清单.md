# 交互参考：yudao CRM 前端页面交互清单

> 用途：把 `yudaocode/yudao-ui-admin-vue3` 中 CRM 前端的**交互行为**逐页扒下来，作为我们补齐交互的备用参考。
>
> 与已有文档的分工：
>
> - `docs/archive/参考-yudao-CRM-可复用清单.md`：后端规则、权限、表结构、统计 SQL 的可复用清单（含 Task-A~H、N1~N30）。
> - **本文档**：只讲前端**用户操作路径、按钮出现条件、状态联动、反馈与刷新方式、筛选口径**。
> - 用户已确认：**我们现有配色和布局还好，薄弱的是交互**。因此本文不评价视觉，只提取可补充的交互模式。
>
> 来源：`https://github.com/yudaocode/yudao-ui-admin-vue3`，路径前缀 `src/views/crm/`，快照日期 2026-12-08（默认分支）。
> 前端仓库协议：MIT（Copyright (c) 2021-present Archer），借鉴交互设计无碍；复制代码需保留版权与许可声明。
>
> ⚠️ 本文档定位：**参考资料，不改变 V1.3 基线**。冲突优先级仍为 V1.3 PDF > `AGENTS.md` > 现有架构文档 > 本文档。
> ⚠️ 他们的页面是 Vue3 + Element Plus SPA；我们是 Jinja2 服务端渲染 + 原生 ES6/CSS。**抄交互，不抄代码文件**。
> ⚠️ 前端 `v-hasPermi` / `validateOwnerUser` 只控制按钮显隐，**不构成权限控制**；服务端校验仍是唯一依据。

---

## 0. 通用交互模式（跨页面复用）

### 0.1 列表页统一范式

| 模式 | 具体行为 | 出处 |
|---|---|---|
| 搜索栏 | `inline` 表单；输入框 `clearable`；回车键触发查询（`@keyup.enter="handleQuery"`）；搜索/重置为常规按钮，新增/导入/导出带图标和 `v-hasPermi` | `customer/index.vue` |
| 首列进详情 | 客户名称固定左列（`fixed="left"`），渲染为链接，点击 `push({name:'CrmCustomerDetail', params:{id}})` | `customer/index.vue`、`customer/pool/index.vue` |
| 字典值渲染 | `dict-tag` 统一渲染来源/级别/行业/锁定/成交状态；日期统一 `dateFormatter` | 同上 |
| 清空型重置 | 重置调用 `resetFields()`，并将 `pageNo` 回 1 后重新查询；公海页重置后手工恢复 `pool: true` 常量参数 | `customer/index.vue`、`customer/pool/index.vue` |
| 分页 | `<Pagination v-model:page v-model:limit :total @pagination>`；查询操作一律重置页码 | 所有列表页 |
| 路由变化刷新 | `watch(currentRoute, () => getList())`：从详情返回列表时自动刷新，不依赖手动刷新 | `customer/index.vue`、`customer/pool/index.vue` |
| 加载态 | `v-loading="loading"` 包住表格；导出按钮单独 `exportLoading` 防重复点击 | 所有列表页 |
| 导出二次确认 | `await message.exportConfirm()` → 置 loading → 下载 → finally 复位 | `customer/index.vue`、`customer/pool/index.vue` |
| 删除二次确认 | `message.delConfirm()` → 调接口 → 成功 toast → 刷新列表；用户取消时 `catch {}` 静默 | `customer/index.vue`、`followup/index.vue` |

### 0.2 弹窗统一范式

1. 父组件持有 `ref="formRef"`，点击按钮调用 `formRef.value.open(type, id)`；子组件 `defineExpose({ open })`。
2. 打开时：先 `dialogVisible = true` → `resetForm()` → 编辑态异步拉取详情（`formLoading = true` 期间禁提交）→ 加载下拉选项。
3. 提交时：先 `formRef.value.validate()` → `formLoading = true` → 调接口 → 成功 toast → 关闭弹窗 → `emit('success')` → 父组件刷新列表/详情。
4. 失败路径：`finally` 复位 loading；导入弹窗额外重置上传状态。
5. 标题由 `t('action.' + type)` 生成（新增/修改），避免每个弹窗维护一套文案。

### 0.3 二次确认与反馈文案

| 场景 | 确认文案 | 成功提示 |
|---|---|---|
| 更新成交状态 | `确定更新成交状态为【已成交/未成交】吗？` | `更新成交状态成功` |
| 锁定 / 解锁 | `确定锁定客户【{name}】吗？` / `确定解锁客户【{name}】吗？` | `锁定客户【{name}】成功` |
| 领取 | `确定领取客户【{name}】吗？` | `领取客户【{name}】成功` |
| 放入公海 | `确定将客户【{name}】放入公海吗？` | `客户【{name}】放入公海成功` |
| 删除 / 移除 | `message.delConfirm()` 通用确认 | `删除成功` / `移除团队成员成功！` |
| 导出 | `message.exportConfirm()` 通用确认 | 直接下载文件 |

**要点**：涉及状态变更的确认文案把「对象名称 + 目标状态」写进句子，用户能确认自己操作的是谁；成功提示同样回显名称。

### 0.4 权限驱动的按钮显隐（仅作交互参考）

- 功能按钮：`v-hasPermi="['crm:customer:update']"`，值是**权限串数组**。
- 记录级按钮：详情头部的编辑/转移/锁定等由 `permissionListRef.validateWrite` / `validateOwnerUser` 控制；这两个值从团队成员列表中当前用户的 `level` 推导（OWNER → 两者皆 true，WRITE → 仅 write）。
- 公海数据（`list` 中无 OWNER 行）时 `isPool = true`，详情页团队成员区隐藏管理按钮。
- **我们必须改**：服务端强制校验不能省；V1.3 的授权点、部门经理/总经理范围不适用他们这套"只看自己 + 下属"的推导。

### 0.5 筛选口径不是状态字段

- `contactStatus`（今日需联系 / 已逾期 / 已联系）、`followUpStatus`（待跟进 / 已跟进）都是**由时间字段派生**的查询条件，不落库。
- `sceneType` 三值：`1 我负责的 / 2 我参与的 / 3 下属负责的`，既用于客户列表 tab，也用于待办列表归属筛选。
- 常量集中定义在 `backlog/components/common.ts`，避免在页面里散落魔法值。

---

## 1. 页面级交互清单

### 1.1 客户列表 `customer/index.vue`

**入口**：导航「客户管理」；路由名 `CrmCustomer`。

| 区域 | 交互 |
|---|---|
| 顶部筛选 | 客户名称（回车查）、手机（回车查）、所属行业 / 客户级别 / 客户来源（下拉字典）、搜索、重置、新增、导入、导出 |
| 视图切换 | 三个 tab：`我负责的` / `我参与的` / `下属负责的`；切换 tab 改 `sceneType` 并立即查询 |
| 表格列 | 客户名称（链接）、来源、手机、电话、邮箱、级别、行业、下次联系时间、备注、锁定状态、成交状态、最后跟进时间、最后跟进记录、地址、**距离进入公海天数**、负责人、所属部门、更新时间、创建时间、创建人、操作（编辑/删除） |
| 公海倒计时 | `poolDay` 直接显示 `N 天`；锁定/已成交/公海数据不显示（后端控制） |
| 行操作 | 编辑打开 `CustomerForm`；删除二次确认后刷新 |

**可补到我们系统**：tab 承载数据范围、名称链接进详情、公海倒计时列、回车查询、路由变化自动刷新、导出二次确认。

### 1.2 新增/编辑客户弹窗 `customer/CustomerForm.vue`

| 交互 | 行为 |
|---|---|
| 字段布局 | 两列栅格：名称 / 来源、手机 / 负责人、电话 / 邮箱、微信 / QQ、行业 / 级别、地址（省市区级联，可搜索）/ 详细地址、下次联系时间（datetime）/ 备注（textarea） |
| 必填 | 客户名称、负责人；`trigger: blur` |
| 负责人 | **新建默认选中当前用户**；编辑态下拉 `disabled`，负责人变更只能走专用「转移」入口 |
| 新增 / 编辑切换 | `open(type, id)`；编辑时先拉详情，loading 期间禁提交 |
| 提交 | 校验 → 创建/更新 → toast → 关闭 → `emit('success')` 父级刷新 |

**必须改**：我们这是关键字段；按 V1.3，税号、阶段、归属变更要二次确认并留痕，不能走通用编辑弹窗。

### 1.3 导入弹窗 `customer/CustomerImportForm.vue`

| 步骤 | 交互 |
|---|---|
| 打开 | 负责人下拉默认当前用户；重置上传状态 |
| 上传 | 拖拽或点击上传，**限 1 个文件**，仅 `.xls/.xlsx`；超出 1 个提示"最多只能上传一个文件！" |
| 选项 | 复选框「是否更新已经存在的客户数据（"客户名称"重复）」默认不勾；「下载模板」链接直接下载示例模板 |
| 提交 | 未选文件提示"请上传文件"；`FormData` 带 `file/updateSupport/ownerUserId` |
| 结果反馈 | 用 `message.alert` 拼接长文本：`上传成功数量：N; <名称>... 更新成功数量：N; ... 更新失败数量：N; <名称: 原因>...`，然后关闭弹窗并刷新列表 |
| 失败 | `message.error('上传失败，请您重新上传！')` 并清空文件 |

**可补**：模板下载入口、逐行失败原因回显。
**必须改**：我们是**名称 + 税号**双维度查重；结果建议改成结构化表格（新增/更新/失败三栏）而不是一段长文本；导入需整体事务。

### 1.4 客户详情 `customer/detail/index.vue`

**结构**：顶部 `CustomerDetailsHeader`（名称 + 摘要 + 操作按钮 slot）+ 下方多 Tab。

**头部操作按钮的出现条件**（关键交互资产）：

| 按钮 | 出现条件 |
|---|---|
| 编辑 | `validateWrite` 且有 `crm:customer:update` 权限 |
| 转移 | `validateOwnerUser`（当前用户是负责人） |
| 更改成交状态 | `validateWrite` |
| 解锁 / 锁定 | 分别是 `lockStatus && validateOwnerUser` / `!lockStatus && validateOwnerUser` |
| 领取 / 分配 | `!customer.ownerUserId`（公海数据，无负责人） |
| 放入公海 | `customer.ownerUserId && validateOwnerUser` |

**操作后行为**：

- 编辑 / 领取 / 分配：原地刷新详情（`getCustomer()`）。
- 转移 / 放入公海：关闭当前详情标签页（`delView`）并跳回客户列表。
- 锁定 / 解锁 / 成交状态：二次确认 → 刷新详情。
- 全部操作都带成功 toast 回显客户名称。

**Tab 列表**（`lazy` 表示切到时才加载）：

1. 跟进记录（复用 `followup/index.vue`，传 `bizType`/`bizId`）
2. 基本信息（`CustomerDetailsInfo.vue`，两个默认展开的折叠面板：基本信息 / 系统信息）
3. 联系人（`lazy`，传 `bizType`/`bizId`/`customerId`）
4. 团队成员（`PermissionList`，`showAction = !isPool`）
5. 商机（`lazy`）
6. 合同（`lazy`）
7. 回款（`lazy`，回款计划 + 回款列表，计划可一键创建回款）
8. 操作日志（`OperateLogV2` 时间轴）

**可补**：Header 按钮按记录级权限动态显隐、危险操作确认后回列表、Tab 懒加载、子列表组件用 `bizType`/`bizId` 两个 prop 跨详情页复用。
**必须改**：V1.3 的认领审批（申请→经理/总经理审批）他们完全没有，需要新增独立交互；合同/回款/商机 Tab 一期不引入。

### 1.5 公海列表 `customer/pool/index.vue`

- 与客户列表共用字段和搜索项，但固定 `pool: true`，**没有三 tab**，**没有行操作按钮**，只有导出。
- 客户名称仍可点进详情；领取/分配在详情页头部完成。
- 重置时手工恢复 `pool: true`（否则会退回私有客户列表）——这类"隐藏常量参数"要特别注意。
- 导出文件名区分：`客户公海.xls`。

### 1.6 分配弹窗 `customer/pool/CustomerDistributeForm.vue`

- 单个负责人下拉，必填；打开时加载用户列表并 `resetForm()`。
- 提交调 `distributeCustomer([id], ownerUserId)` → toast → 关闭 → `emit('success')`。
- 与「领取」的区别：领取直接确认自己，分配要选人。

### 1.7 团队成员 `permission/components/PermissionList.vue` + `PermissionForm.vue`

| 交互 | 行为 |
|---|---|
| 列表 | 勾选框 + 姓名 / 部门 / 岗位 / 权限级别（字典标签）/ 加入时间 |
| **负责人保护** | `selection-change` 时若选中的行含 OWNER → `message.warning('不能选择负责人！')` 并 `clearSelection()` |
| 编辑 | 必须恰好选中 1 人；0 人提示"请先选择团队成员后操作！"，多人提示"编辑团队成员时只能选择一个！" |
| 移除 | 可多选，二次确认后批量删；不可移除负责人 |
| 新增成员弹窗 | 选择人员（必填）、权限级别单选（**选项中排除 OWNER**）、「同时添加至」复选框（联系人/商机/合同，仅新建客户团队时出现） |
| 编辑成员弹窗 | 隐藏"选择人员"，只改级别，同样排除 OWNER |
| 退出团队 | 非负责人且团队中有自己时显示；负责人点退出提示"负责人不能退出团队！" |
| 状态推导 | 列表变化即重算 `validateOwnerUser` / `validateWrite` / `isPool`，驱动详情页按钮显隐 |

**必须改**：他们团队人数无上限；V1.3 明确 **0~5 名协办人**，且协办不计业绩、卡片可见性与详情权限分离，输入框/提交处都要做上限校验和提示。

### 1.8 转移弹窗 `permission/components/TransferForm.vue`

| 控件 | 交互 |
|---|---|
| 选择新负责人 | 下拉必填 |
| 老负责人处理 | 单选：**移除** / **加入团队**，默认移除 |
| 老负责人权限级别 | 仅"加入团队"时出现，必填，单选排除 OWNER |
| 联动 | 切回"移除"时清空 `oldOwnerPermissionLevel`，提交参数不带该字段 |
| 同时转移 | 客户场景下三个复选框：联系人 / 商机 / 合同 |
| 提交 | 按 `bizType` 分发到不同转移接口；成功 toast 用弹窗标题（`客户转移成功`）|

**可补**：老负责人"移除 or 降级为协办"的二选一、切换时清字段、影响范围可勾选。
**必须改**：一期只保留我们自己的归属/协办转移语义；「同时转移」子对象一期不引入。

### 1.9 跟进记录与写跟进 `followup/index.vue` + `FollowUpRecordForm.vue`

**列表**：操作栏「写跟进」；表格列：创建时间 / 跟进人 / 跟进类型（字典）/ 跟进内容 / 图片缩略图（点开预览组）/ 附件链接（下载）/ 下次联系时间 / 关联联系人 / 关联商机 / 删除（二次确认）。客户场景下才显示关联列，关联项渲染成链接可跳详情。

**写跟进弹窗**：

- 必填：跟进类型（下拉）、跟进内容（textarea，3 行）、下次联系时间（date）。
- 图片：`UploadImgs` 多图；附件：`UploadFile` 多文件。
- 关联联系人 / 关联商机：点「添加联系人」「添加商机」打开**选择弹窗**，选中后回填到表单内的子列表；按 `id` 去重，重复选择不追加。
- 提交时把子对象数组映射为 `contactIds` / `businessIds`。
- 成功后关闭并刷新跟进列表。

**必须改**：V1.3 要求跟进内容 ≥10 字、可更正不可删除（保留原文与更正原因）；他们只有删除，需换交互。列表建议改成时间轴呈现（操作日志已有时间轴组件范式）。

### 1.10 待办工作台 `backlog/index.vue`

- 左侧 8 个菜单项，右侧按 `leftMenu` 切换对应列表组件；每项右侧 `el-badge` 显示数量，`max=99`，**数量为 0 时不显示徽标**。
- 菜单项：今日需联系客户 / 分配给我的线索 / 分配给我的客户 / 待进入公海的客户 / 待审核合同 / 待审核回款 / 待回款提醒 / 即将到期的合同。
- 数量通过 8 个独立 count 接口并行获取；`onMounted` 和 `onActivated`（keep-alive 再次进入）都刷新。
- 默认选中「今日需联系客户」。

**与客户相关的三个子列表**（其余 5 项一期不引入）：

| 子页 | 固定筛选 | 可切换筛选 |
|---|---|---|
| `CustomerTodayContactList` | `contactStatus = 1`（今日需联系） | 状态下拉（今日需联系/已逾期/已联系）、归属下拉（三个 sceneType）|
| `CustomerFollowList` | `sceneType = 1`、`followUpStatus = false`（待跟进） | 状态下拉（待跟进/已跟进）|
| `CustomerPutPoolRemindList` | `sceneType = 1`、`pool = true`，走**专门的提醒接口** | 归属下拉 |

- 三者均以客户名称链接进详情；`onActivated` 时重新取数。

**可补**：侧栏 + 计数徽标 + 切页即刷新；筛选条件"派生状态"的做法。
**必须改**：我们的回收候选要支持三选一复核、延长跟进（最长 180 天且仅一次），待办里需要增加"复核/延长"操作，yudao 没有。

### 1.11 统计页 `statistics/customer/index.vue` + `components/CustomerSummary.vue`

**筛选区**：

- 时间范围：`daterange` + 快捷选项，默认最近 7 天（开始日 00:00:00、结束日 23:59:59）。
- 时间间隔：字典下拉，默认 `2`（周）；时间范围或间隔变化**立即重新查询**。
- 归属部门：`el-tree-select`，`check-strictly`，默认当前用户所在部门；部门变化时**清空员工选择**。
- 员工：下拉选项由部门过滤得到。
- 查询 / 重置两个按钮。

**结果区**：8 个 lazy tab（客户总量分析 / 跟进次数分析 / 跟进方式分析 / 转化率分析 / 公海客户分析 / 成交周期-按员工 / 按地区 / 按产品）。切 tab 时 `watch(activeTab)` 只刷新当前激活 tab 的 `loadData()`（子组件 `defineExpose({loadData})`）。

**单 tab 内部结构**：上方 ECharts 卡片（骨架屏 loading）+ 下方明细表格卡片，同一份 `queryParams` 走两个接口：**图按日期维度、表按用户维度**。图表带 `toolbox`：区域缩放（仅 X 轴）、brush（lineX/clear）、保存为图片；双 Y 轴（`minInterval: 1`、右轴虚线网格）；`tooltip: axis + shadow`。表格里成交率、回款完成率用统一百分比函数格式化。

**可补**：筛选联动、tab 懒加载并只刷新激活项、图+表双视图同一筛选条件、比例统一格式化。
**必须改**：他们统计参数里的 `deptId/userId` 由前端传，服务端不收敛数据范围（已有清单 N4）；我们必须下沉到服务端数据范围。产品维度一期不引入。

### 1.12 公海规则配置 `customer/poolConfig/index.vue`

- 卡片式表单，右上角「保存」带权限点。
- 启用开关：不启用 / 启用单选。
- **联动**：关闭启用 → 自动清空 `contactExpireDays`、`dealExpireDays`，关闭提前提醒并清空天数。
- 启用后才显示：`N 天不跟进` 或 `N 天未成交`（两个数字输入框，`min=0`、`precision=0`）。
- 提前提醒开关：不提醒 / 提醒；关闭时清空 `notifyDays`，开启时显示"提前 N 天提醒"。
- 保存前校验天数必须是非负整数，失败 `message.warning('请填写非负整数天数')`；成功 toast 后重新拉配置。

**可补**：开关 → 条件字段显隐 + 关闭时清理依赖字段；前端即时校验。
**必须改**：V1.3 要求配置分级（全局 + 部门覆盖）和历史参数留档；他们只是全局单例，需扩展。

### 1.13 客户数限制配置 `customer/limitConfig/index.vue`

- 两个 tab：拥有客户数限制 / 锁定客户数限制，共用同一个 `CustomerLimitConfigList` 组件，只传 `confType` 不同。
- 属于配置管理页面，列表 + 表单弹窗的常规范式。

**可补**：一个列表组件靠 `confType` 参数复用到两类配置。

---

## 2. 状态联动速查表

| 触发 | 显示/隐藏 | 联动清理 |
|---|---|---|
| `enabled = false`（公海规则） | 隐藏两个超期天数、提前提醒 | 清空超期天数、`notifyEnabled=false`、清空 `notifyDays` |
| `notifyEnabled = false` | 隐藏提前天数 | 清空 `notifyDays` |
| `formType = update`（客户表单） | 负责人下拉 disabled | — |
| `formType = create`（团队表单） | 显示"选择人员"和"同时添加至" | — |
| `formType = update`（团队表单） | 隐藏"选择人员"，只显示级别 | — |
| 选择人员级别 | 单选排除 OWNER | — |
| 勾选行含 OWNER（团队列表） | — | 清空勾选并告警 |
| `oldOwnerHandler = true`（转移） | 显示老负责人权限级别 | — |
| `oldOwnerHandler = false` | 隐藏级别 | 清空 `oldOwnerPermissionLevel` |
| `bizType = CRM_CUSTOMER`（跟进表单） | 显示关联联系人/商机 | 非客户对象不显示 |
| 部门变化（统计） | 员工下拉选项重算 | 清空 `userId` |
| 切 tab（统计） | 只加载激活 tab | — |
| 进入公海（无负责人） | 详情显示「领取/分配」，隐藏放入公海 | 团队成员区隐藏管理按钮 |

---

## 3. 我们当前交互薄弱点 → 建议补齐顺序

> 用户已确认配色和布局可用，以下只涉及交互行为。

### 第一批（P0，直接对应核心业务闭环）

1. **列表通用交互**：首列链接进详情、回车查询、重置回默认值、分页、路由返回自动刷新、导出二次确认、loading 防重复提交。
2. **弹窗统一范式**：统一 `open()` / `success` 回调、编辑态异步加载、loading 禁提交、成功 toast 后刷新来源页面。
3. **客户表单**：新建负责人默认自己、编辑负责人禁用、必填校验 + 字段分组。
4. **详情 Header**：按记录权限动态显隐编辑/转移/锁定/成交状态/领取/分配/放入公海；危险操作二次确认并回显名称。
5. **团队成员**：负责人不可勾选/不可移除、人数上限 5、权限级别排除负责人、退出团队。
6. **转移 / 分配**：老负责人二选一处理、条件字段清理、影响范围勾选。
7. **公海规则配置**：开关联动 + 关闭清理依赖字段 + 非负整数校验。

### 第二批（P1）

8. 待办工作台：侧栏 + 计数徽标 + 切换即刷新 + 派生状态筛选。
9. 导入：模板下载、单文件限制、三态结果回显（建议结构化表格）。
10. 跟进记录：写跟进弹窗、图片/附件、关联对象去重、时间轴呈现。
11. 统计页：筛选联动、tab 懒加载、图+表同源。

### 必须同步做的改造（否则把隐患搬进来）

- 前端按钮显隐只做体验，**权限一律服务端强制校验**。
- 删除改逻辑删除 + 管理员限制 + 二次确认留痕。
- 协办人 0~5 上限；卡片可见性与详情权限分离。
- 跟进内容 ≥10 字、可更正不可删除（保留原文与更正原因）。
- 认领审批、回收候选复核、阶段流水、健康度——yudao **没有对应交互**，需按 V1.3 自研。
- 统计的部门/员工筛选必须服务端收敛数据范围，不能只靠前端传参。

---

## 4. 来源文件索引

仓库：`yudaocode/yudao-ui-admin-vue3`，路径前缀 `src/views/crm/`。

| 页面 | 文件 |
|---|---|
| 客户列表 | `customer/index.vue` |
| 客户表单 | `customer/CustomerForm.vue` |
| 客户导入 | `customer/CustomerImportForm.vue` |
| 客户详情 | `customer/detail/index.vue` |
| 详情头部 / 基本信息 | `customer/detail/CustomerDetailsHeader.vue`、`customer/detail/CustomerDetailsInfo.vue` |
| 公海列表 / 分配 | `customer/pool/index.vue`、`customer/pool/CustomerDistributeForm.vue` |
| 公海规则配置 | `customer/poolConfig/index.vue` |
| 客户数限制配置 | `customer/limitConfig/index.vue`、`customer/limitConfig/CustomerLimitConfigList.vue` |
| 团队成员 | `permission/components/PermissionList.vue`、`PermissionForm.vue`、`TransferForm.vue` |
| 跟进记录 | `followup/index.vue`、`followup/FollowUpRecordForm.vue`、`followup/components/*` |
| 待办工作台 | `backlog/index.vue`、`backlog/components/CustomerTodayContactList.vue`、`CustomerFollowList.vue`、`CustomerPutPoolRemindList.vue`、`common.ts` |
| 统计 | `statistics/customer/index.vue`、`statistics/customer/components/CustomerSummary.vue` 等 8 个组件 |

---

## 5. 变更记录

| 日期 | 变更 |
|---|---|
| 2026-12-08 | 初版。逐页读取 CRM 前端源码，提取通用交互模式、13 组页面交互、状态联动表与落地建议；与后端复用清单分工。 |
