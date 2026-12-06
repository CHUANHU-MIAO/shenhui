/* ============================================================
   页面视图 · 第四批：文件 / 助手 / 系统 / 认证 / 规范
   ============================================================ */

/* ---------------- 28. 统一文件库 ---------------- */
def('files', {
  title: '统一文件库', crumb: ['经营分析', '统一文件库'], nav: 'files',
  render() {
    const tree = [
      ['全部文件', 1284, 0, true], ['合同文件', 612, 1], ['资质证照', 148, 1],
      ['客户资料', 236, 1], ['客户跟进', 174, 1], ['贡献文件', 34, 1]
    ];
    const files = [
      ['合同正本_肥乡法院可研_20260912.pdf', 'PDF', '2.4 MB', '2026-09-12', '马立亚', '合同文件'],
      ['可研报告初稿-第三版.docx', 'DOCX', '1.1 MB', '2026-11-20', '马立亚', '合同文件'],
      ['ISO9001 证书 2023-2026.pdf', 'PDF', '1.1 MB', '2023-12-15', '赵敏', '资质证照'],
      ['营业执照.pdf', 'PDF', '340 KB', '2024-03-02', '赵敏', '客户资料'],
      ['专家评审意见扫描件.pdf', 'PDF', '860 KB', '2026-11-26', '李静', '合同文件'],
      ['永年高标准农田-现场照片.zip', 'ZIP', '18.2 MB', '2026-10-11', '王振', '合同文件']
    ];
    return ph('统一文件库', '共 <b>1,284</b> 个文件 · 占用 <b>3.4 GB</b> · 按「部门 / 年度 / 分类」归档',
      '<button class="btn sec">' + ic('link') + '生成分享链接</button>' +
      '<button class="btn pri">' + ic('up') + '上传文件</button>') +
      '<div class="files">' +
      '<aside class="ftree">' + tree.map(t =>
        '<a class="fnode ' + (t[3] ? 'on' : '') + '" style="padding-left:' + (8 + t[2] * 14) + 'px">' +
        ic(t[2] ? 'folder' : 'inbox') + '<span>' + t[0] + '</span><em>' + t[1] + '</em></a>').join('') +
      '<div class="ftree-sep"></div><div class="tiny dim" style="padding:8px 10px;line-height:1.7">落盘文件名是随机串，原名与业务归属记在数据库里，作废文件进入回收站不物理删除。</div></aside>' +
      '<div class="fmain"><div class="fbar">' +
      '<input class="inp" style="width:230px" placeholder="文件名 / 上传人" oninput="filterRows(this,\'#flBody\')">' +
      '<select class="inp" style="width:120px"><option>全部年度</option><option>2026 年度</option><option>2025 年度</option></select>' +
      '<div class="grow"></div><div class="seg"><button class="on">列表</button><button>网格</button></div></div>' +
      tbl([{ t: '文件名' }, { t: '分类', w: '100px' }, { t: '大小', cls: 'num', w: '90px' }, { t: '上传时间', w: '110px' }, { t: '上传人', w: '90px' }, { t: '', cls: 'ra', w: '100px' }],
        files.map(f => [
          '<div class="flex aic gap8"><span class="fic sm">' + ic('file') + '</span><div style="min-width:0"><b class="ellip" style="max-width:300px;display:block">' + f[0] + '</b><span class="tiny dim">' + f[1] + '</span></div></div>',
          tag(f[5], 'nt'), f[2], f[3], f[4],
          '<button class="btn xs gho">' + ic('down') + '</button><button class="btn xs gho" style="margin-left:4px">' + ic('link') + '</button>'
        ]), { id: 'flBody' }) + pager(1284, 1, 20) + '</div></div>';
  }
});

/* ---------------- 29. 分享访问页 ---------------- */
def('share', {
  title: '文件分享', bare: true,
  render() {
    return '<div class="shpage"><div class="shcard"><div class="shh">' + ic('folder') + '</div>' +
      '<h1>肥乡区法院可研合同 相关文件</h1>' +
      '<p class="muted sm2">由 马立亚 分享 · 有效期至 2026-12-08 · 共 3 个文件</p>' +
      '<div class="flist mt16" style="text-align:left">' +
      [['合同正本（签字盖章版）.pdf', '2.4 MB'], ['可研报告初稿-第三版.docx', '1.1 MB'], ['专家评审意见扫描件.pdf', '860 KB']]
        .map(f => '<div class="fi"><span class="fic">' + ic('file') + '</span><div style="min-width:0"><b class="ellip">' + f[0] + '</b><div class="sub2">' + f[1] + '</div></div><button class="btn xs sec">下载</button></div>').join('') +
      '</div>' +
      '<a class="btn sec blk mt16">全部下载（3.6 MB）</a>' +
      '<div class="tiny dim" style="margin-top:16px;text-align:center;line-height:1.7">本链接为公开分享，任何获得链接的人均可访问<br>请勿转发给无关人员</div>' +
      '</div></div>';
  }
});

/* ---------------- 30. AI 助手 ---------------- */
def('assistant', {
  title: 'AI 助手', crumb: ['智能工具', 'AI 助手'], nav: 'assistant',
  render() {
    return '<div class="chat">' +
      '<aside class="chs"><button class="btn pri blk sm" style="margin-bottom:10px">' + ic('plus') + '新对话</button>' +
      ['本月到期合同有哪些', '肥乡法院项目收了多少款', '哪些客户资料没补全', '上周新增合同'].map((t, i) =>
        '<a class="chitem ' + (i === 0 ? 'on' : '') + '">' + t + '</a>').join('') +
      '<div class="tiny dim" style="padding:10px 4px">AI 只做只读查询，不会修改任何数据。</div></aside>' +
      '<div class="chm"><div class="chbody">' +
      '<div class="msg u"><div class="bub">本月哪些合同要到期了？把金额和客户一起列出来</div></div>' +
      '<div class="msg a"><span class="av" style="width:26px;height:26px;font-size:11px">AI</span><div class="bub">' +
      '<div style="margin-bottom:8px">截至 12 月 1 日，30 天内到期的合同有 <b>4 份</b>，合计 <b>¥ 484,000.00</b>：</div>' +
      '<table class="t" style="font-size:12.5px"><thead><tr><th>合同</th><th class="num">金额</th><th>到期</th></tr></thead><tbody>' +
      '<tr><td>HT-2026-0039 东部静脉循环产业园 PPP 绩效评价</td><td class="num">96,000.00</td><td><span class="tag wn">12-20</span></td></tr>' +
      '<tr><td>HT-2026-0033 永年区高标准农田建设实施方案</td><td class="num">184,000.00</td><td><span class="tag wn">12-27</span></td></tr>' +
      '<tr><td>HT-2026-0038 美临粮油设备升级验收咨询</td><td class="num">42,000.00</td><td><span class="tag dg">已到期</span></td></tr>' +
      '<tr><td>HT-2026-0029 丛台区老旧小区改造可研</td><td class="num">162,000.00</td><td><span class="tag dg">已到期</span></td></tr>' +
      '</tbody></table>' +
      '<div class="tiny dim mt8">数据来源：合同台账（只读查询，未做任何修改）</div>' +
      '</div></div>' +
      '<div class="msg u"><div class="bub">那第一个客户的联系人是谁</div></div>' +
      '<div class="msg a"><span class="av" style="width:26px;height:26px;font-size:11px">AI</span><div class="bub">' +
      '邯郸市城市管理综合行政执法局的联系人是 <b>张科长</b>（138****2245），主要负责 PPP 项目绩效评价对接。' +
      '<div class="tiny dim mt8">我按客户档案里的联系人字段查询，如需修改请到客户详情页操作。</div></div></div>' +
      '</div>' +
      '<div class="chinput"><input placeholder="问点什么，例如：今年合同总额是多少"><button class="btn pri sm">' + ic('chevR') + '</button></div>' +
      '<div class="tiny dim" style="text-align:center;padding:6px 0 10px">AI 可能出错，重要数字请以台账为准</div>' +
      '</div></div>';
  }
});

/* ---------------- 31. 部门与权限 ---------------- */
def('admin', {
  title: '部门与权限', crumb: ['系统', '部门与权限'], nav: 'admin',
  render() {
    const mods = ['合同', '时效', '客户', '供应商', '员工', '印章', '部门'];
    const depts = [['总经理室', 1], ['工程咨询部', 6], ['项目管理部', 4], ['综合部', 3], ['技术部', 4]];
    const head = '<tr><th rowspan="2" class="deptcol">部门</th>' +
      mods.map(m => '<th colspan="2" class="modh">' + m + '</th>').join('') + '</tr>' +
      '<tr>' + mods.map(() => '<th class="subh">查看</th><th class="subh">编辑</th>').join('') + '</tr>';
    const body = depts.map((d, di) => '<tr><td class="deptcol"><b>' + d[0] + '</b><span class="tiny dim">' + d[1] + ' 人</span></td>' +
      mods.map((m, mi) => {
        const locked = (di === 4 && mi >= 5);
        const viewOn = !locked;
        const editOn = !locked && !(di === 2 && mi === 6);
        return '<td class="cb"><label class="sw"><input type="checkbox"' + (viewOn ? ' checked' : '') + '></label></td>' +
          '<td class="cb"><label class="sw' + (locked ? ' lock' : '') + '"><input type="checkbox"' + (editOn ? ' checked' : '') + (locked ? ' disabled' : '') + '></label></td>';
      }).join('') + '</tr>').join('');
    return ph('部门与权限', '共 <b>5</b> 个部门 · <b>7</b> 个模块。编辑权从属于查看权：取消查看时编辑自动关闭并锁定。',
      '<button class="btn sec">' + ic('plus') + '新增部门</button>' +
      '<button class="btn pri">保存权限</button>') +
      '<div class="split"><div>' +
      card('权限矩阵', '<div class="mtxwrap"><table class="mtx"><thead>' + head + '</thead><tbody>' + body + '</tbody></table></div>' +
        '<div class="note mt12">' + ic('alert') + '<span>技术部未开通印章与部门管理，「查看」关闭时「编辑」自动禁用。已保存的脏数据会在下次启动时被清洗。</span></div>', null, true) +
      '</div><div>' +
      card('部门结构', depts.map(d =>
        '<div class="fi" style="padding:9px 0"><span class="fic">' + ic('users') + '</span><div style="min-width:0"><b>' + d[0] + '</b><div class="sub2">' + d[1] + ' 人</div></div>' +
        '<button class="btn xs gho">' + ic('more') + '</button></div>').join('')) +
      card('账号',
        '<div class="flex jcb sm2 mb12"><span class="muted">账号总数</span><b>18</b></div>' +
        '<div class="flex jcb sm2 mb12"><span class="muted">本月新增</span><b>1</b></div>' +
        '<div class="flex jcb sm2"><span class="muted">待交接的离职账号</span><b style="color:var(--wn)">1</b></div>' +
        '<a class="btn sec blk mt16" href="#/handover">前往交接中心</a>') +
      '</div></div>';
  }
});

/* ---------------- 32. 操作日志 ---------------- */
def('oplogs', {
  title: '操作日志', crumb: ['系统', '操作日志'], nav: 'oplogs',
  render() {
    const rows = [
      ['12-01 09:42', '马立亚', '新增', '合同', 'HT-2026-0041 肥乡区法院可研', '10.2.3.18'],
      ['12-01 09:15', '李静', '修改', '时效文件', 'ISO9001 证书 · 更新到期日', '10.2.3.22'],
      ['11-30 17:03', '王振', '删除', '合同', 'HT-2025-0091（作废）', '10.2.3.31'],
      ['11-30 15:48', '马立亚', '修改', '权限', '技术部 · 关闭印章模块查看权', '10.2.3.18'],
      ['11-30 14:22', '赵敏', '新增', '客户', 'KH-2026-0031 邯郸市肥乡区人民法院', '10.2.3.09'],
      ['11-30 11:05', '系统', '备份', '系统', '自动备份成功 · 412 MB', '—']
    ];
    return ph('操作日志', '保留最近 180 天 · 共 <b>8,462</b> 条记录',
      '<button class="btn sec">' + ic('down') + '导出</button>') +
      '<div class="card"><div class="fbar">' +
      '<input class="inp" style="width:240px" placeholder="操作人 / 对象 / 关键词" oninput="filterRows(this,\'#olBody\')">' +
      '<select class="inp" style="width:110px"><option>全部动作</option><option>新增</option><option>修改</option><option>删除</option></select>' +
      '<select class="inp" style="width:110px"><option>全部模块</option><option>合同</option><option>客户</option><option>权限</option></select>' +
      '<input class="inp" type="date" style="width:140px"><div class="grow"></div></div>' +
      tbl([{ t: '时间', w: '120px' }, { t: '操作人', w: '100px' }, { t: '动作', w: '80px' }, { t: '模块', w: '100px' }, { t: '对象' }, { t: 'IP', w: '110px' }],
        rows.map(r => ['<span class="mono">' + r[0] + '</span>', r[1],
          r[2] === '删除' ? tag('删除', 'dg') : r[2] === '修改' ? tag('修改', 'wn') : r[2] === '新增' ? tag('新增', 'ok') : tag(r[2], 'nt'),
          r[3], r[4], '<span class="mono dim">' + r[5] + '</span>']), { id: 'olBody' }) + pager(8462, 1, 50) + '</div>';
  }
});

/* ---------------- 33. 交接中心 ---------------- */
def('handover', {
  title: '交接中心', crumb: ['组织', '交接中心'], nav: 'handover',
  render() {
    return ph('人员交接中心', '离职或转岗时，把在办事项一次性转给接收人，负责人与部门同步变更',
      '<button class="btn sec">' + ic('down') + '导出交接单</button>') +
      '<div class="two"><div>' +
      card('交接设置', '<div class="grid2">' +
        field('交出人', '<select class="ipt"><option>刘伟（工程咨询部 · 已离职）</option></select>') +
        field('接收人', '<select class="ipt"><option>张宁（工程咨询部）</option></select>') +
        '</div>' +
        '<div class="mt16"><div class="tiny dim mb12">选择要转交的内容</div>' +
        [['在办合同', 3, true], ['客户档案', 5, true], ['时效文件', 2, false], ['客户跟进记录', 11, true]]
          .map(x => '<label class="optrow" style="padding:9px 10px;border:1px solid var(--n100);border-radius:8px;margin-bottom:6px"><input type="checkbox"' + (x[2] ? ' checked' : '') + '><div class="flex jcb" style="flex:1"><b>' + x[0] + '</b><span class="tnum muted">' + x[1] + ' 条</span></div></label>').join('') +
        '</div>' +
        '<button class="btn pri blk mt16">执行转交</button>' +
        '<div class="tiny dim mt8" style="text-align:center">转交不可撤销，建议先导出交接单留档</div>') +
      '</div><div>' +
      card('待交接清单（刘伟）',
        '<div class="tiny dim mb12">共 21 条 · 涉及金额 ¥ 76,000.00</div>' +
        '<div class="flist">' +
        [['合同', 'HT-2026-0025 峰峰矿区矿山生态修复', '76,000.00'],
         ['客户', '邯郸市峰峰矿区自然资源和规划局', '—'],
         ['跟进', '2026-11-20 电话回访', '—']]
          .map(x => '<div class="fi"><span class="tag ' + (x[0] === '合同' ? 'ac' : 'nt') + '">' + x[0] + '</span><div style="min-width:0"><b class="ellip">' + x[1] + '</b></div><span class="tnum tiny dim">' + x[2] + '</span></div>').join('') +
        '</div><button class="btn gho sm mt12">查看全部 21 条</button>') +
      card('交接记录',
        '<div class="tl"><div class="it on"><div class="t1">王振 → 李静 · 合同 4 份、客户 2 家</div><div class="t2">2026-10-12 · 马立亚 操作</div></div>' +
        '<div class="it"><div class="t1">张宁 → 马立亚 · 跟进记录 8 条</div><div class="t2">2026-08-03 · 马立亚 操作</div></div></div>') +
      '</div></div>';
  }
});

/* ---------------- 34. 系统设置 ---------------- */
def('settings', {
  title: '系统设置', crumb: ['系统', '系统设置'], nav: 'settings',
  render() {
    const nav = ['基本设置', '提醒规则', '邮件服务', '备份与恢复', 'AI 识别', '数据接口', '安全'];
    return ph('系统设置', '设置立即生效，部分项需重启服务') +
      '<div class="settings"><aside class="snav">' +
      nav.map((n, i) => '<a class="snavi ' + (i === 0 ? 'on' : '') + '">' + n + '</a>').join('') + '</aside>' +
      '<div class="sbody">' +
      card('基本设置',
        '<div class="form" style="gap:14px"><div class="grid2">' +
        field('单位名称', '<input class="ipt" value="河北鑫奥工程咨询有限公司">') +
        field('系统名称', '<input class="ipt" value="申辉精化综合业务管理平台">') +
        field('附件大小上限（MB）', '<input class="ipt" value="50">') +
        field('默认数据范围', '<select class="ipt"><option>本部门 + 本人</option><option>全公司</option></select>') +
        '</div></div>') +
      card('提醒规则',
        '<div class="grid3">' +
        field('临期提前（天）', '<input class="ipt" value="30">') +
        field('预警提前（天）', '<input class="ipt" value="10">') +
        field('紧急提前（天）', '<input class="ipt" value="3">') +
        '</div><div class="tiny dim mt12">修改后对新进入窗口的事项生效，已在窗口内的事项沿用原分级。</div>') +
      card('数据接口',
        '<div class="flex jcb aic mb16"><div><b class="sm2">启用只读接口</b><div class="tiny dim">供外部系统按令牌读取合同、客户、供应商、时效</div></div>' +
        '<label class="sw big"><input type="checkbox" checked></label></div>' +
        '<div class="grid2">' + field('数据范围', '<select class="ipt"><option>绑定部门 · 工程咨询部</option><option>全公司</option></select>') +
        field('限流', '<input class="ipt" value="120 次 / 分钟" disabled style="color:var(--n400)">') + '</div>' +
        '<div class="mt16" style="padding:12px 13px;background:var(--n25);border-radius:9px;border:1px solid var(--n100)">' +
        '<div class="tiny dim mb12">当前令牌</div>' +
        '<div class="flex aic gap8"><code class="mono" style="font-size:12.5px">shk_live_ab12••••••••••••3f9c</code>' +
        '<button class="btn xs sec">复制</button><button class="btn xs sec">轮换</button><button class="btn xs dgr">停用</button></div>' +
        '<div class="tiny dim mt8">生成于 2026-11-28 · 最近调用 2026-12-01 08:41</div></div>') +
      '</div></div>';
  }
});

/* ---------------- 35. 登录 ---------------- */
def('login', {
  title: '登录', bare: true,
  render() {
    return '<div class="lwrap"><div class="lbrand"><div class="lbin">' +
      '<div class="flex aic gap8" style="margin-bottom:40px"><span class="mk" style="width:34px;height:34px;border-radius:9px;background:rgba(255,255,255,.14);display:grid;place-items:center;font-weight:700">金</span>' +
      '<div><b style="font-size:15px">申辉精化</b><div class="tiny" style="color:rgba(255,255,255,.5)">综合业务管理平台</div></div></div>' +
      '<h1 style="color:#fff;font-size:26px;line-height:1.45;font-weight:600;letter-spacing:-.01em">合同、客户、时效<br>一处登记，处处一致</h1>' +
      '<p style="color:rgba(255,255,255,.6);font-size:13.5px;margin-top:14px;line-height:1.8">主数据同源 · 到期自动提醒 · 金额精确到分<br>数据留存本地，内网专机部署</p>' +
      '<div style="margin-top:44px;display:flex;gap:24px">' +
      [['128', '在档合同'], ['46', '时效文件'], ['64', '客户档案']].map(x =>
        '<div><div style="color:#fff;font-size:20px;font-weight:650">' + x[0] + '</div><div class="tiny" style="color:rgba(255,255,255,.45)">' + x[1] + '</div></div>').join('') +
      '</div></div></div>' +
      '<div class="lform"><div class="lfin">' +
      '<h2 style="font-size:22px;font-weight:650;letter-spacing:-.01em">登录</h2>' +
      '<p class="muted sm2" style="margin-top:5px;margin-bottom:26px">请使用管理员分配的账号登录</p>' +
      field('用户名', '<input class="ipt" style="height:42px" placeholder="请输入用户名" value="admin">') +
      '<div style="height:14px"></div>' +
      field('密码', '<input class="ipt" style="height:42px" type="password" placeholder="请输入密码" value="••••••">') +
      '<div class="flex jcb aic mt12"><label class="tiny muted" style="display:flex;align-items:center;gap:6px"><input type="checkbox"> 记住用户名</label>' +
      '<a class="tiny" style="color:var(--accent)">忘记密码</a></div>' +
      '<button class="btn pri blk mt16" style="height:42px">登 录</button>' +
      '<div class="tiny dim" style="text-align:center;margin-top:20px">首次登录需修改初始密码</div>' +
      '</div></div></div>';
  }
});

/* ---------------- 36. 修改密码 ---------------- */
def('pwd', {
  title: '修改密码', crumb: ['账户', '修改密码'], nav: 'pwd',
  render() {
    return ph('修改密码') + '<div class="narrow" style="max-width:520px">' +
      card(null, '<div class="form" style="gap:14px">' +
        field('当前密码', '<input class="ipt" type="password">', { req: 1 }) +
        field('新密码', '<input class="ipt" type="password">', { req: 1, hint: '至少 8 位，需包含字母与数字' }) +
        field('确认新密码', '<input class="ipt" type="password">', { req: 1 }) +
        '<div class="warnbox">' + ic('alert') + '<div><b>修改后需要重新登录</b><div class="tiny" style="margin-top:3px">其他设备上的登录状态会一并失效。</div></div></div>' +
        '<button class="btn pri">确认修改</button></div>') + '</div>';
  }
});

/* ---------------- 37. 扩展功能 ---------------- */
def('lab', {
  title: '扩展功能', crumb: ['智能工具', '扩展功能'], nav: 'lab',
  render() {
    const items = [
      ['01', '报价计算器', '按咨询服务类型与工作量快速估算报价', 'quote', true],
      ['02', '知识库', '沉淀政策文件、案例与写作模板', 'knowledge', false],
      ['03', '质检报告', '可研文本自检：格式、编号、引用完整性', 'qc', false],
      ['04', '销售健康度', '客户跟进活跃度与转化漏斗', 'chart', false]
    ];
    return ph('扩展功能', '二期规划 · 4 项能力，当前 1 项可用',
      '<button class="btn sec">' + ic('book') + '功能说明</button>') +
      '<div class="labgrid">' + items.map(x =>
        '<a class="labc ' + (x[4] ? '' : 'soon') + '" href="#/lab-item"><span class="labn">' + x[0] + '</span>' +
        '<span class="labi">' + ic(x[3]) + '</span><b>' + x[1] + '</b><p>' + x[2] + '</p>' +
        (x[4] ? '<span class="tag ac" style="margin-top:auto">可用</span>' : '<span class="tag nt" style="margin-top:auto">规划中</span>') + '</a>').join('') + '</div>';
  }
});

/* ---------------- 38. 扩展功能详情 ---------------- */
def('lab-item', {
  title: '报价计算器', crumb: ['智能工具', '报价计算器'], nav: 'lab',
  render() {
    return ph('报价计算器', '按服务类型与工作量估算咨询服务费，仅供内部参考') +
      '<div class="two"><div>' +
      card('测算条件', '<div class="grid2">' +
        field('服务类型', '<select class="ipt"><option>可行性研究报告编制</option><option>项目申请报告</option><option>绩效评价</option><option>实施方案</option></select>') +
        field('项目投资额（万元）', '<input class="ipt money" value="8600">') +
        field('建设周期（月）', '<input class="ipt" value="18">') +
        field('复杂程度', '<select class="ipt"><option>一般</option><option>较复杂</option><option>复杂</option></select>') +
        '</div>' +
        '<div class="mt16">' + field('附加工作', '<div class="flex gap8" style="flex-wrap:wrap">' +
        ['现场踏勘', '专家评审', '社会稳定风险评估', '节能评估'].map((x, i) =>
          '<label class="chip"><input type="checkbox"' + (i < 2 ? ' checked' : '') + '>' + x + '</label>').join('') + '</div>') + '</div>' +
        '<button class="btn pri blk mt16">计算</button>') +
      '</div><div>' +
      card('测算结果',
        '<div class="resu"><em>参考服务费</em><b>¥ 186,400.00</b><span class="tiny dim">不含差旅与评审组织费</span></div>' +
        '<div class="mt16 flist">' +
        [['基准价（内插法）', '142,000.00'], ['复杂程度系数 1.15', '+21,300.00'], ['附加工作', '+23,100.00'], ['下浮率 0%', '—']]
          .map(x => '<div class="fi" style="padding:8px 0"><span class="sm2 muted">' + x[0] + '</span><b class="tnum" style="margin-left:auto;font-size:13px">' + x[1] + '</b></div>').join('') +
        '</div>' +
        '<div class="note mt12">' + ic('alert') + '<span>测算结果不构成报价承诺，最终价格需按公司定价制度审批。</span></div>') +
      '</div></div>';
  }
});

/* ---------------- 39. 错误页 ---------------- */
def('error', {
  title: '页面不存在', crumb: ['错误'], nav: '',
  render() {
    return '<div class="errpg"><div class="errc">' + ic('alert') + '</div>' +
      '<h1>404</h1><p class="muted">你访问的页面不存在，或已被移除</p>' +
      '<div class="flex gap8" style="justify-content:center;margin-top:22px">' +
      '<a class="btn sec" href="#/dash">返回工作台</a>' +
      '<a class="btn pri" href="#/contracts">去合同列表</a></div>' +
      '<div class="tiny dim" style="margin-top:26px">如果是从旧链接进入，可能是模块已被关闭</div></div>';
  }
});

/* ---------------- 40. 设计规范 ---------------- */
def('ds', {
  title: '设计规范', crumb: ['设计规范'], nav: '',
  render() {
    const sw = [
      ['n900 主文字', '--n900'], ['n700 次文字', '--n700'], ['n500 辅助', '--n500'],
      ['n400 占位', '--n400'], ['n200 边框', '--n200'], ['n100 分割', '--n100'],
      ['n50 画布', '--n50'], ['accent 强调', '--accent'], ['ok 成功', '--ok'],
      ['wn 警告', '--wn'], ['dg 危险', '--dg'], ['white 卡片', '--n0']
    ];
    const thName = document.documentElement.getAttribute('data-theme') === 'navy'
      ? '藏青 + 米白纸面 · 金色仅用于金额与深色区域' : '中性深灰蓝 + 单一强调色';
    return ph('界面规范 V3', thName + ' · 全站 40 个视图共用同一套 token',
      '<button class="btn pri" onclick="toast(\'规范已导出\')">' + ic('down') + '导出规范</button>') +

      card('色彩',
        '<div class="swgrid">' + sw.map(c =>
          '<div class="swc"><i style="background:var(' + c[1] + ')"></i><b>' + c[0] + '</b><span class="mono tiny">' + cv(c[1]) + '</span></div>').join('') + '</div>' +
        '<div class="tiny dim mt16">强调色全站只有一种，用于主操作、当前导航、链接、聚焦环与选中态。状态色只做小面积标记，不做大面积填充。</div>') +

      card('配色双轨：界面与对外单据分工',
        '<div class="grid2" style="gap:12px;align-items:stretch">' +
          '<div style="border:1px solid var(--n200);border-radius:8px;padding:10px;background:#FAF7F0">' +
            '<div style="font-size:11.5px;color:#6F6A60;margin-bottom:7px">系统界面 · 藏青，金只给金额与深色区</div>' +
            '<div style="display:flex;border-radius:6px;overflow:hidden;border:1px solid #E7DFD1;background:#fff">' +
              '<div style="width:24px;background:#101B3A;flex:0 0 24px;padding:6px 0;display:flex;flex-direction:column;align-items:center;gap:5px">' +
                '<div style="width:12px;height:12px;border:1px solid rgba(216,188,134,.55);border-radius:2px"></div>' +
                '<div style="width:10px;height:2px;background:rgba(216,188,134,.85);border-radius:1px"></div>' +
                '<div style="width:10px;height:2px;background:rgba(255,255,255,.2);border-radius:1px"></div>' +
                '<div style="width:10px;height:2px;background:rgba(255,255,255,.2);border-radius:1px"></div>' +
              '</div>' +
              '<div style="flex:1;min-width:0;padding:9px 10px">' +
                '<div style="font-size:12px;font-weight:600;color:#1B2130">合同台账</div>' +
                '<div style="font-size:10.5px;color:#6F6A60;margin-top:1px">HT-2026-0041 · 128,000.00</div>' +
                '<div style="display:flex;gap:5px;margin-top:7px">' +
                  '<span style="font-size:10.5px;padding:1px 6px;border-radius:4px;background:#EAF2EC;color:#256B4A">履行中</span>' +
                  '<span style="font-size:10.5px;padding:1px 6px;border-radius:4px;background:#FAEBE8;color:#A62B22">已到期</span>' +
                '</div>' +
                '<div style="margin-top:9px;display:inline-block;font-size:10.5px;padding:3px 9px;border-radius:4px;background:#1C3358;color:#fff">+ 登记合同</div>' +
              '</div>' +
            '</div>' +
          '</div>' +
          '<div style="border:1px solid var(--n200);border-radius:8px;padding:10px;background:var(--n25)">' +
            '<div style="font-size:11.5px;color:var(--n500);margin-bottom:7px">对外单据 · 保留金，打印与 PDF 专用</div>' +
            '<div style="background:#fff;border:1px solid #E2D8C6;border-radius:3px;padding:9px 10px">' +
              '<div style="display:flex;align-items:center;gap:5px">' +
                '<div style="width:12px;height:12px;border-radius:2px;background:#A9823F"></div>' +
                '<div style="font-size:11px;font-weight:600;color:#1B2130">产品报价单</div>' +
                '<div style="margin-left:auto;font-size:10.5px;color:#9A9081">BJ-20261201-01</div>' +
              '</div>' +
              '<div style="height:1px;background:rgba(169,130,63,.45);margin:6px 0"></div>' +
              '<div style="display:flex;justify-content:space-between;font-size:10.5px;color:#544F46;line-height:1.7"><span>原料成本</span><span>46,200.00</span></div>' +
              '<div style="display:flex;justify-content:space-between;font-size:10.5px;color:#544F46;line-height:1.7"><span>加工与损耗</span><span>5,964.00</span></div>' +
              '<div style="display:flex;justify-content:space-between;align-items:baseline;margin-top:5px;padding-top:5px;border-top:1px solid #E2D8C6">' +
                '<span style="font-size:10.5px;color:#6F6A60">含税合计</span>' +
                '<span style="font-size:15px;font-weight:600;color:#A9823F">62,841.79</span>' +
              '</div>' +
            '</div>' +
          '</div>' +
        '</div>' +
        '<div class="tiny dim mt12">两套色值各自最优，不必统一：界面按 8 小时盯屏设计，金色只落在金额与深色区域；<b>报价单、经营报告、验收文档等对外单据沿用原方案的金色</b>，打印与 PDF 版式独立于界面主题。</div>') +

      card('字阶与间距',
        '<div class="dsrow"><div class="dsl">字号</div><div class="dsv">' +
        [['27/650', '27px', '统计数字'], ['20/650', '20px', '页面标题'], ['15/600', '15px', '区块标题'],
        ['14/400', '14px', '正文基准'], ['13/400', '13px', '表格与表单'], ['11.5/500', '11.5px', '标签与注释']]
          .map(x => '<div style="font-size:' + x[1] + ';font-weight:' + (x[1] === '11.5px' ? 500 : 600) + ';line-height:1.7">' + x[2] + '<span class="tiny dim" style="margin-left:10px;font-weight:400">' + x[0] + '</span></div>').join('') +
        '</div></div>' +
        '<div class="dsrow"><div class="dsl">间距</div><div class="dsv flex gap8" style="align-items:flex-end">' +
        [4, 8, 12, 16, 24, 32].map(n => '<div style="text-align:center"><div style="width:' + n + 'px;height:' + n + 'px;background:var(--accent-bg);border:1px solid var(--accent-ln);border-radius:3px"></div><span class="tiny dim">' + n + '</span></div>').join('') +
        '</div></div>' +
        '<div class="dsrow"><div class="dsl">圆角</div><div class="dsv flex gap8">' +
        [['6', '标签 / 小按钮'], ['8', '按钮 / 输入框'], ['12', '卡片'], ['16', '弹层']].map(r =>
          '<div style="text-align:center"><div style="width:52px;height:34px;border:1px solid var(--n200);border-radius:' + r[0] + 'px;background:var(--n25)"></div><span class="tiny dim">' + r[0] + 'px</span></div>').join('') +
        '</div></div>') +

      card('按钮与标签',
        '<div class="dsrow"><div class="dsl">按钮</div><div class="dsv flex gap8" style="flex-wrap:wrap">' +
        '<button class="btn pri">主操作</button><button class="btn sec">次操作</button><button class="btn gho">文字按钮</button>' +
        '<button class="btn dgr">危险操作</button><button class="btn pri" disabled>禁用</button>' +
        '<button class="btn sm pri">小号</button><button class="btn xs sec">行内</button></div></div>' +
        '<div class="dsrow"><div class="dsl">标签</div><div class="dsv flex gap8" style="flex-wrap:wrap">' +
        tag('履行中', 'ac', true) + tag('待续签', 'wn', true) + tag('已到期', 'dg', true) + tag('已完成', 'ok', true) + tag('草稿', 'nt', true) + tag('长期', 'out') + '</div></div>' +
        '<div class="dsrow"><div class="dsl">表单</div><div class="dsv" style="max-width:420px">' +
        field('普通输入', '<input class="ipt" placeholder="占位文字">') +
        '<div style="height:12px"></div>' +
        field('带说明', '<input class="ipt" value="128,000.00">', { hint: '支持千分位与「万」单位' }) +
        '<div style="height:12px"></div>' +
        field('校验失败', '<input class="ipt err" value="abc">', { hint: '金额必须是数字', warn: true }) +
        '</div></div>') +

      card('表格',
        tbl([{ t: '合同编号', w: '140px' }, { t: '名称' }, { t: '金额', cls: 'num', w: '120px' }, { t: '状态', w: '100px' }],
          [['<span class="mono">HT-2026-0041</span>', '肥乡区法院综合审判楼可研', '128,000.00', tag('履行中', 'ac', true)],
          ['<span class="mono">HT-2026-0039</span>', '东部静脉循环产业园绩效评价', '96,000.00', tag('待续签', 'wn', true)]], {}) +
        '<div class="tiny dim mt12">表头 11.5px 大写字距、行高 47px、金额右对齐并启用等宽数字。行悬停整行变色，点击进入详情。</div>' +
        '<div class="mt16">' + empty('这里还没有数据', '试试调整筛选条件，或先登记一条', '<button class="btn sec sm">清除筛选</button>') + '</div>') +

      card('设计原则',
        '<div class="prin">' +
        [['一', '一屏一重点', '每个页面只有一个主操作（主色实心按钮），其余降级为次按钮或文字按钮。'],
        ['二', '数字要能比较', '所有金额右对齐、等宽数字、两位小数；同列单位一致，不混用「万元」和「元」。'],
        ['三', '状态只看一个维度', '四级色尺：已过期红、预警橙、临期蓝、正常绿。同一屏内不引入第二套状态配色。'],
        ['四', '不用弹窗做主要流程', '登记改在右侧抽屉，保留列表上下文；只有确认类操作才用模态框。'],
        ['五', '空状态给下一步', '每个空列表都提供「去登记」或「清除筛选」，不留死路。'],
        ['六', '键盘可达', 'Ctrl+K 全局搜索，Esc 关闭浮层，表单 Tab 顺序与视觉顺序一致。']]
          .map(p => '<div class="prit"><span class="prn">' + p[0] + '</span><div><b>' + p[1] + '</b><p>' + p[2] + '</p></div></div>').join('') +
        '</div>') +

      card('与现有界面的差异',
        '<div class="difflist">' +
        [['色彩', '墨蓝 + 铜金双主色', '中性深灰蓝 + 单一靛蓝强调色，状态色降饱和'],
        ['侧栏', '236px 固定，深色标题层级靠字号', '同宽但可折叠为 64px 图标模式，选中态用浅底 + 左侧 3px 色条'],
        ['顶栏', '仅面包屑与用户', '增加全局搜索（Ctrl+K）、快速新建、通知'],
        ['工作台', '待办带 01/02 编号，四张统计卡平铺', '待办用左侧状态色条 + 右侧大号剩余天数；右栏补趋势与分布'],
        ['表格', '行高固定、无批量操作', '粘性表头、批量选择条、可搜索筛选、分页显示总数'],
        ['表单', '整页跳转，保存按钮在底部随页面滚动', '分节编号 + 吸底保存栏 + 行内校验 + 自动建档提示'],
        ['抽屉', 'iframe 加载整页', '同机制，但宽度按内容分档，加焦点管理与 Esc 关闭']]
          .map(d => '<div class="diffrow"><span class="da">' + d[0] + '</span><span class="db2 dim">' + d[1] + '</span><span class="dc">' + d[2] + '</span></div>').join('') +
        '</div>') + pageIndex();
  }
});

/* 全部页面索引：评审入口 */
function pageIndex() {
  const G = [
    ['工作台', ['dash']],
    ['合同', ['contracts', 'contract-new', 'contract-detail', 'contract-board', 'contract-import', 'contract-ai']],
    ['主数据', ['customers', 'customer-new', 'customer-detail', 'suppliers', 'supplier-new', 'supplier-detail']],
    ['时效', ['expiry', 'expiry-new', 'expiry-detail', 'expiry-ocr', 'expiry-ai']],
    ['财务', ['receivables', 'invoice-new', 'invoice-ocr', 'payment-new']],
    ['组织', ['employees', 'employee-new', 'seals', 'seal-new', 'seal-use', 'handover']],
    ['系统', ['admin', 'oplogs', 'settings', 'files', 'assistant']],
    ['其他', ['login', 'share', 'error', 'lab', 'lab-item', 'ds']]
  ];
  const all = Object.keys(PAGES);
  return card('全部页面索引 <span class="tiny dim" style="font-weight:400;margin-left:8px">共 ' + all.length + ' 个视图 · 点击直达</span>',
    G.map(g => '<div class="pgrow"><span class="pgk">' + g[0] + '</span><div class="pgl">' +
      g[1].map(id => {
        const p = PAGES[id]; if (!p) return '';
        const n = all.indexOf(id) + 1;
        return '<a href="#/' + id + '"><b>' + (n < 10 ? '0' + n : n) + '</b>' + p.title + '</a>';
      }).join('') + '</div></div>').join(''));
}
