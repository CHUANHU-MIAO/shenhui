/* ============================================================
   页面视图 · 第一批：工作台 / 合同
   ============================================================ */
const PAGES = {};
function def(id, o) { PAGES[id] = o; }

/* ---------------- 1. 工作台 ---------------- */
def('dash', {
  title: '工作台', crumb: ['工作台', '今日概览'], nav: 'dash',
  render() {
    const tk = { dg: 'var(--dg)', wn: 'var(--wn)', ac: 'var(--accent)' };
    const todoRows = D.todos.map(t => {
      const c = tk[t.k] || 'var(--n350)';
      const right = t.d === null
        ? '<div class="tdd"><b style="font-size:12.5px;color:' + c + '">' + (t.act || '待处理') + '</b></div>'
        : '<div class="tdd"><b style="color:' + c + '">' + (t.d < 0 ? Math.abs(t.d) : t.d) + '</b><em>' + (t.d < 0 ? '天前' : '天') + '</em></div>';
      return '<a class="td" href="#/expiry-detail"><i class="tdk" style="background:' + c + '"></i>' +
        '<div class="tdb"><b>' + t.t + '</b><div class="tdm">' + t.m + '</div></div>' + right + '</a>';
    }).join('');

    return ph('今日概览', '2026 年 12 月 1 日 星期二 · 共 <b>9</b> 条事项进入提醒窗口',
      '<button class="btn sec">' + ic('down') + '导出经营报告</button>' +
      '<button class="btn pri" onclick="openDrawer(\'contract-new-d\',\'登记合同\')">' + ic('plus') + '登记合同</button>') +

      '<div class="stats">' +
      stat({ label: '在档合同', val: '128', unit: '份', foot: '本月新登记 <b>7</b> 份 · 累计 <b>386.4</b> 万', icon: 'doc' }) +
      stat({ label: '30 天内待办', val: '9', unit: '条', foot: '其中已过期 <b class="up">3</b> 条', icon: 'clock', tone: 'd' }) +
      stat({ label: '时效文件有效', val: '46', unit: '份', foot: '紧急 <b>1</b> · 预警 <b>2</b>', icon: 'shield', tone: 'w' }) +
      stat({ label: '客户档案', val: '64', unit: '家', foot: '本月新增 <b>2</b> 家', icon: 'cust' }) +
      '</div>' +

      '<div class="two">' +
      card('待办卷宗', todoRows, '<a class="ext" href="#/contracts">查看全部 ' + ic('chevR') + '</a>') +
      '<div>' +
      card('提醒窗口分布', 
        barRow('已过期', 3, 'dg') + barRow('3 天内', 4, 'dg') + barRow('10 天内', 6, 'wn') + barRow('30 天内', 11, 'ac') +
        '<div class="tiny dim mt12" style="padding-top:11px;border-top:1px dashed var(--n200)">分级口径：临期 30 天 / 预警 10 天 / 紧急 3 天，可在系统设置调整。</div>') +
      card('近 6 个月合同额',
        '<div class="mini">' + [['7月', 28], ['8月', 46], ['9月', 38], ['10月', 62], ['11月', 51], ['12月', 73]]
          .map((m, i) => '<div><i class="' + (i === 5 ? 'on' : '') + '" style="height:' + m[1] + '%"></i><span>' + m[0] + '</span></div>').join('') + '</div>' +
        '<div class="flex jcb mt12" style="padding-top:11px;border-top:1px dashed var(--n200)"><span class="tiny dim">本月累计</span><b class="tnum" style="font-size:15px">¥ 736,000.00</b></div>') +
      '</div></div>' +

      '<div class="card mt12"><div class="hd"><h2>快捷入口</h2></div><div class="bd" style="padding:12px">' +
      '<div class="quick">' +
      ['登记合同|contract-new', '登记文件|expiry-new', '新建客户|customer-new', '新建供应商|supplier-new', '合同看板|contract-board', '应收账龄|receivables']
        .map(q => { const p = q.split('|'); return '<a class="qk" href="#/' + p[1] + '">' + ic('plus') + p[0] + '</a>'; }).join('') +
      '</div></div></div>';
  }
});
function barRow(label, v, kind) {
  const mx = 11;
  return '<div style="margin-bottom:12px"><div class="flex jcb" style="font-size:12.5px;margin-bottom:5px"><span class="muted">' + label +
    '</span><b class="tnum" style="color:var(--' + (kind === 'dg' ? 'dg' : kind === 'wn' ? 'wn' : 'accent') + ')">' + v + '</b></div>' +
    '<div class="bar"><i class="' + kind + '" style="width:' + (v / mx * 100) + '%"></i></div></div>';
}

/* ---------------- 2. 合同列表 ---------------- */
def('contracts', {
  title: '合同管理', crumb: ['合同管理', '合同台账'], nav: 'contracts',
  render() {
    const rows = D.contracts.map(c => [
      '<div class="mono">' + c.no + '</div>',
      '<div class="pri ellip" style="max-width:330px">' + c.name + '</div><div class="sub2">' + c.party + '</div>',
      tag(c.type, c.type === '销售' ? 'ac' : 'nt'),
      money(c.amount),
      '<div>' + c.end + '</div><div class="sub2" style="color:' + (c.days < 0 ? 'var(--dg)' : c.days <= 30 ? 'var(--wn)' : 'var(--n400)') + '">' +
        (c.days < 0 ? '已过期 ' + (-c.days) + ' 天' : '剩 ' + c.days + ' 天') + '</div>',
      statusTag(c.st),
      c.owner + '<div class="sub2">' + c.dept + '</div>',
      '<button class="btn xs gho" onclick="event.stopPropagation();toast(\'打开操作菜单\')">' + ic('more') + '</button>'
    ]);
    return ph('合同管理', '共 <b>128</b> 份在档 · 本年累计金额 <b>¥ 3,846,000.00</b>',
      '<a class="btn sec" href="#/contract-import">' + ic('up') + '批量导入</a>' +
      '<a class="btn sec" href="#/contract-board">' + ic('grid') + '看板</a>' +
      '<button class="btn pri" onclick="openDrawer(\'contract-new-d\',\'登记合同\')">' + ic('plus') + '登记合同</button>') +

      '<div class="card">' +
      '<div class="fbar">' +
      '<input class="inp" id="ctSearch" style="width:250px" placeholder="合同编号 / 名称 / 对方单位" oninput="filterRows(this,\'#ctBody\')">' +
      '<select class="inp" style="width:112px"><option>全部类型</option><option>销售合同</option><option>采购合同</option></select>' +
      '<select class="inp" style="width:112px"><option>全部状态</option><option>履行中</option><option>待续签</option><option>已到期</option><option>已完成</option></select>' +
      '<select class="inp" style="width:112px"><option>全部负责人</option><option>马立亚</option><option>李静</option><option>王振</option></select>' +
      '<select class="inp" style="width:120px"><option>全部部门</option><option>工程咨询部</option><option>项目管理部</option></select>' +
      '<div class="grow"></div><span class="tiny dim">已按到期日升序</span>' +
      '</div>' +
      '<div class="bulk" id="bulk" hidden><b>已选 2 项</b><div class="grow"></div><button class="btn sm sec">转交负责人</button><button class="btn sm sec">批量导出</button><button class="btn sm dgr">批量作废</button></div>' +
      tbl([
        { t: '合同编号', w: '128px' }, { t: '合同名称 / 对方单位' }, { t: '类型', w: '70px' },
        { t: '金额（元）', cls: 'num', w: '120px' }, { t: '到期日', w: '120px' }, { t: '状态', w: '92px' },
        { t: '负责人', w: '110px' }, { t: '', cls: 'ra', w: '44px' }
      ], rows, { check: true, id: 'ctBody' }) +
      pager(128, 1, 20) +
      '</div>';
  }
});

/* ---------------- 3. 合同登记（整页） ---------------- */
function contractForm(compact) {
  const f = '<div class="form">' +
    '<div class="fsec"><div class="sh"><span class="n">1</span>基本信息</div><div class="grid2">' +
      field('合同编号', '<input class="ipt" value="自动生成" disabled style="color:var(--n400)">', { hint: '保存时按「HT-年份-序号」生成' }) +
      field('合同类型', '<select class="ipt"><option>销售合同</option><option>采购合同</option></select>', { req: 1 }) +
      field('合同名称', '<input class="ipt" placeholder="例：XX 项目 可行性研究报告编制">', { req: 1 }) +
      field('签订日期', '<input class="ipt" type="date" value="2026-12-01">', { req: 1 }) +
    '</div></div>' +

    '<div class="fsec"><div class="sh"><span class="n">2</span>签约主体<span class="hint">销售合同关联客户，采购合同关联供应商</span></div><div class="grid2">' +
      field('客户档案', '<select class="inp ipt" style="padding-right:26px"><option>— 不选，按下方对方单位自动建档 —</option><option>邯郸市肥乡区人民法院</option><option>邯郸市肥乡区住房和城乡建设局</option></select>', { opt: '可不选' }) +
      field('对方单位', '<input class="ipt" placeholder="合同上写的签约主体全称">', { req: 1, hint: '与所选档案不一致时，按合同上的写法保存' }) +
      field('地区', '<input class="ipt" placeholder="输入即搜，可选可手填">', { hint: '全国 3393 条省 / 市 / 区县' }) +
      field('负责人', '<select class="ipt"><option>马立亚（本人）</option><option>李静</option></select>') +
    '</div>' +
    '<div class="note">' + ic('spark') + '<span>留空不选档案时，保存会按「对方单位」自动建一条客户档案，已有同名档案则直接关联；缺的字段自动进入首页待办，不会阻塞登记。</span></div>' +
    '</div>' +

    '<div class="fsec"><div class="sh"><span class="n">3</span>金额与期限</div><div class="grid3">' +
      field('合同金额（元）', '<input class="ipt money" value="128000.00">', { req: 1, hint: '支持 128,000 与 12.8 万两种写法' }) +
      field('履约起始日', '<input class="ipt" type="date" value="2026-09-12">') +
      field('履约到期日', '<input class="ipt" type="date" value="2027-03-31">', { hint: '提前 30 天进入提醒窗口' }) +
    '</div></div>' +

    '<div class="fsec"><div class="sh"><span class="n">4</span>附件与备注</div>' +
      '<div class="drop">' + ic('up') + '<b>点击或拖入文件</b><span>支持 PDF / Word / 图片，单个不超过 50 MB</span></div>' +
      field('备注', '<textarea class="ipt" placeholder="履约要点、付款节点、对接人"></textarea>') +
    '</div>' +
    (compact ? '' : '<div class="fcatch"><button class="btn pri">保存合同</button><button class="btn sec">保存并继续登记</button><div class="grow"></div><span class="tiny dim">保存后可在详情页补充附件与发票</span></div>') +
    '</div>';
  return f;
}
def('contract-new', {
  title: '登记合同', crumb: ['合同管理', '登记合同'], nav: 'contracts',
  render() {
    return ph('登记合同', '带 <span style="color:var(--dg)">*</span> 为必填。客户档案可以留空，系统按对方单位自动建档。',
      '<button class="btn sec" onclick="history.back()">取消</button>') +
      '<div class="narrow">' + contractForm(false) + '</div>';
  }
});

/* ---------------- 4. 合同详情 ---------------- */
def('contract-detail', {
  title: '合同详情', crumb: ['合同管理', 'HT-2026-0041'], nav: 'contracts',
  render() {
    const c = D.contracts[0];
    return ph(c.name, '<span class="mono">' + c.no + '</span> · ' + c.type + '合同 · 登记于 ' + c.sign + ' · 登记人 马立亚',
      '<button class="btn sec">' + ic('copy') + '复制链接</button>' +
      '<button class="btn sec">' + ic('edit') + '编辑</button>' +
      '<button class="btn pri">' + ic('up') + '上传附件</button>') +

      '<div class="card mb16"><div class="sum">' +
      '<div><em>合同金额</em><b class="big2 mny">¥ ' + money(c.amount) + '</b></div>' +
      '<div><em>履约期</em><b>' + c.sign + ' → ' + c.end + '</b></div>' +
      '<div><em>负责人 / 部门</em><b>' + c.owner + ' · ' + c.dept + '</b></div>' +
      '<div><em>状态</em><b>' + statusTag(c.st) + '</b></div>' +
      '</div></div>' +

      '<div class="split"><div>' +

      card('基本信息', '<dl class="kv dl2">' +
        '<dt>合同编号</dt><dd class="mono">' + c.no + '</dd>' +
        '<dt>合同类型</dt><dd>' + c.type + '合同</dd>' +
        '<dt>关联客户</dt><dd><a href="#/customer-detail" style="color:var(--accent)">邯郸市肥乡区人民法院</a></dd>' +
        '<dt>对方单位</dt><dd>' + c.party + '</dd>' +
        '<dt>地区</dt><dd>河北省 邯郸市 肥乡区</dd>' +
        '<dt>签订日期</dt><dd>' + c.sign + '</dd>' +
        '<dt>履约期</dt><dd>' + c.sign + ' 至 ' + c.end + '</dd>' +
        '<dt>剩余</dt><dd><b style="color:var(--ok)">121 天</b></dd>' +
        '</dl>' +
        '<div style="margin-top:14px;padding-top:14px;border-top:1px dashed var(--n200)"><div class="tiny dim mb12">备注</div>' +
        '<div class="sm2" style="color:var(--n700);line-height:1.75">按合同约定分两期付款：提交初稿后 30 日内支付 50%，通过专家评审后 30 日内支付余款。对接人：区法院基建科 王科长。</div></div>') +

      card('附件（3）',
        '<div class="flist">' +
        ['合同正本（签字盖章版）.pdf|2.4 MB|PDF', '可研报告初稿-第三版.docx|1.1 MB|DOCX', '专家评审意见扫描件.pdf|860 KB|PDF']
          .map(f => { const p = f.split('|'); return '<div class="fi"><span class="fic">' + ic('file') + '</span><div style="min-width:0"><b class="ellip">' + p[0] + '</b><div class="sub2">' + p[1] + ' · ' + p[2] + '</div></div><button class="btn xs gho">下载</button></div>'; }).join('') +
        '</div>') +

      card('发票与收款',
        '<div class="flist">' +
        '<div class="fi"><span class="fic" style="color:var(--accent);background:var(--accent-bg)">' + ic('doc') + '</span><div style="min-width:0"><b>增值税专用发票 · 第 1 期</b><div class="sub2">2026-10-08 开具 · 64,000.00 元 · 已收款</div></div>' + tag('已回款', 'ok') + '</div>' +
        '<div class="fi"><span class="fic" style="color:var(--n400)">' + ic('doc') + '</span><div style="min-width:0"><b>增值税专用发票 · 第 2 期</b><div class="sub2">待开具 · 64,000.00 元</div></div>' + tag('待开票', 'nt') + '</div>' +
        '</div><div class="flex jcb mt16" style="padding-top:14px;border-top:1px dashed var(--n200)"><span class="sm2 muted">已收 / 应收</span><b class="tnum">¥ 64,000.00 <span class="dim" style="font-weight:400">/ 128,000.00</span></b></div>') +

      '</div><div>' +

      card('签约快照', '<div class="tiny dim mb12">签订时冻结的主体信息，主数据改名不会回写这里</div>' +
        '<dl class="kv" style="grid-template-columns:72px 1fr">' +
        '<dt>名称</dt><dd>邯郸市肥乡区人民法院</dd><dt>信用代码</dt><dd class="mono">1213040640256178XK</dd>' +
        '<dt>地区</dt><dd>河北省 邯郸市 肥乡区</dd><dt>冻结于</dt><dd>2026-09-12 14:22</dd></dl>' +
        '<div class="mt12" style="padding:9px 10px;background:var(--ok-bg);border-radius:8px;font-size:12px;color:var(--ok)">' + '核对一致，无需处理</div>') +

      card('状态流转', '<div class="tl">' +
        '<div class="it on"><div class="t1">履行中</div><div class="t2">2026-09-15 · 马立亚</div></div>' +
        '<div class="it"><div class="t1">已签订</div><div class="t2">2026-09-12 · 马立亚</div></div>' +
        '<div class="it"><div class="t1">待签订</div><div class="t2">2026-09-08 · 马立亚</div></div>' +
        '<div class="it"><div class="t1">建档</div><div class="t2">2026-09-08 · 马立亚</div></div>' +
        '</div>') +

      '</div></div>';
  }
});

/* ---------------- 5. 合同看板 ---------------- */
def('contract-board', {
  title: '合同看板', crumb: ['合同管理', '看板'], nav: 'contracts',
  render() {
    const cols = [
      { n: '待签订', c: 4, k: 'nt' }, { n: '履行中', c: 86, k: 'ac' },
      { n: '待续签', c: 12, k: 'wn' }, { n: '已到期', c: 9, k: 'dg' }, { n: '已完成', c: 17, k: 'ok' }
    ];
    const picks = {
      '履行中': [0, 1, 4, 5], '待续签': [2], '已到期': [3, 7], '已完成': [8], '待签订': [12]
    };
    return ph('合同看板', '按状态分列，拖拽卡片即可推进状态（后期开放）',
      '<div class="seg"><button class="on">看板</button><button onclick="location.hash=\'#/contracts\'">列表</button></div>' +
      '<button class="btn pri" onclick="openDrawer(\'contract-new-d\',\'登记合同\')">' + ic('plus') + '登记合同</button>') +
      '<div class="board">' + cols.map(col => {
        const idx = picks[col.n] || [];
        const cards = idx.map(i => {
          const c = D.contracts[i];
          return '<div class="bk" onclick="location.hash=\'#/contract-detail\'"><div class="mono tiny">' + c.no + '</div>' +
            '<b class="bkt">' + c.name + '</b>' +
            '<div class="sub2 ellip">' + c.party + '</div>' +
            '<div class="flex jcb" style="margin-top:9px;align-items:center"><span class="tnum" style="font-size:12.5px;font-weight:600">¥ ' + money(c.amount) + '</span>' +
            '<span class="tiny ' + (c.days < 0 ? '' : '') + '" style="color:' + (c.days < 0 ? 'var(--dg)' : c.days <= 30 ? 'var(--wn)' : 'var(--n400)') + '">' +
            (c.days < 0 ? '过期 ' + (-c.days) + ' 天' : '剩 ' + c.days + ' 天') + '</span></div></div>';
        }).join('');
        return '<div class="bcol"><div class="bh"><span>' + col.n + '</span><span class="tnum">' + col.c + '</span></div>' +
          cards + (idx.length < col.c ? '<button class="bmore">+' + (col.c - idx.length) + ' 份</button>' : '') + '</div>';
      }).join('') + '</div>';
  }
});

/* ---------------- 6. 批量导入 ---------------- */
def('contract-import', {
  title: '批量导入', crumb: ['合同管理', '批量导入'], nav: 'contracts',
  render() {
    const mapping = [
      ['合同编号', 'A 列 · 合同编号', 'ok', '完全匹配'],
      ['合同名称', 'B 列 · 项目名称', 'ok', '完全匹配'],
      ['对方单位', 'C 列 · 甲方名称', 'wn', '自动建档 / 匹配'],
      ['合同金额', 'D 列 · 合同价（元）', 'ok', '去除千分位'],
      ['签订日期', 'E 列 · 签订时间', 'wn', '识别为 Excel 日期序列'],
      ['到期日', '—', 'lo', '未找到，需手工指定']
    ];
    return ph('批量导入合同', '从 Excel 导入存量台账，逐行校验后再入库，错行可单条修正',
      '<a class="btn sec" href="#/contracts">返回列表</a>') +
      '<div class="steps"><div class="step done"><span class="n">' + ic('check') + '</span>上传文件</div>' +
      '<div class="step on"><span class="n">2</span>字段映射</div>' +
      '<div class="step"><span class="n">3</span>校验预览</div>' +
      '<div class="step"><span class="n">4</span>确认导入</div></div>' +

      '<div class="two"><div>' +
      card('字段映射 <span class="tiny dim" style="font-weight:400;margin-left:8px">合同台账 2026.xlsx · 共 214 行</span>',
        '<div class="maplist">' + mapping.map(m =>
          '<div class="maprow"><span class="mn">' + m[0] + '</span><span class="arrow">' + ic('chevR') + '</span>' +
          '<span class="ms"><select class="inp"><option>' + m[1] + '</option><option>（不导入）</option></select></span>' +
          '<span class="tag ' + m[2] + '">' + m[3] + '</span></div>').join('') + '</div>' +
        '<div class="flex gap8 mt16"><button class="btn sec sm">' + ic('refresh') + '重新识别表头</button><button class="btn sec sm">下载模板</button></div>') +

      card('前 3 行预览',
        tbl([{ t: '行' }, { t: '合同编号' }, { t: '合同名称' }, { t: '对方单位' }, { t: '金额', cls: 'num' }, { t: '校验' }],
          [
            ['2', '<span class="mono">HT-2025-0187</span>', '<div class="ellip" style="max-width:220px">邱县第二水厂扩建工程可研</div>', '邱县水利局', '142,000.00', tag('通过', 'ok')],
            ['3', '<span class="mono">HT-2025-0188</span>', '<div class="ellip" style="max-width:220px">馆陶县城区道路提升改造</div>', '馆陶县住建局', '96,500.00', tag('建档', 'wn')],
            ['4', '<span class="mono">HT-2025-0189</span>', '<div class="ellip" style="max-width:220px">未知项目</div>', '', '', tag('缺必填', 'dg')]
          ], {}) +
        '<div class="tiny dim mt12">校验规则：编号重复、金额非数字、到期日早于签订日、对方单位为空，都会被标出并可单条跳过。</div>') +
      '</div><div>' +
      card('导入选项',
        '<div class="optlist">' +
        optRow('自动建档', '对方单位在系统中不存在时，自动创建客户/供应商档案', true) +
        optRow('编号重复则更新', '同一合同编号已存在时，用新数据覆盖', false) +
        optRow('导入后进入草稿', '不直接置为履行中，需人工确认', true) +
        '</div>') +
      card('将要导入', '<div class="bigstat"><b>208</b><span>行可导入</span></div>' +
        '<div class="flex jcb sm2 mt12"><span class="muted">自动建档</span><b>3 条</b></div>' +
        '<div class="flex jcb sm2 mt8"><span class="muted">需人工修正</span><b style="color:var(--dg)">6 条</b></div>' +
        '<div class="flex jcb sm2 mt8"><span class="muted">重复跳过</span><b>0 条</b></div>' +
        '<button class="btn pri blk mt16">开始导入 208 行</button>' +
        '<div class="tiny dim" style="text-align:center;margin-top:9px">导入过程可中断，已成功的行不会回滚</div>') +
      '</div></div>';
  }
});
function optRow(t, d, on) {
  return '<label class="optrow"><input type="checkbox"' + (on ? ' checked' : '') + '><div><b>' + t + '</b><div class="tiny dim">' + d + '</div></div></label>';
}

/* ---------------- 7. AI 识别核对 ---------------- */
def('contract-ai', {
  title: 'AI 识别核对', crumb: ['合同管理', 'AI 识别核对'], nav: 'contracts',
  render() {
    const rows = [
      ['合同名称', '肥乡区法院综合审判楼建设项目可行性研究报告编制合同', 'hi', '已核对'],
      ['对方单位', '邯郸市肥乡区人民法院', 'hi', '已匹配客户'],
      ['合同金额', '128,000.00', 'hi', '已核对'],
      ['签订日期', '2026-09-12', 'md', '原文为 2026.9.12，已规范'],
      ['履约期', '2026-09-12 → 2027-03-31', 'md', '到期日按正文第 4 条推断'],
      ['合同类型', '销售合同', 'hi', '按对方单位性质判定'],
      ['地区', '', 'lo', '未识别，需手填']
    ];
    return ph('AI 识别核对', 'OCR 只负责抽取，写入数据库前必须人工确认 — <span class="mono">第 1 / 3 页</span>',
      '<button class="btn sec">' + ic('refresh') + '重新识别</button>' +
      '<button class="btn pri">确认并保存</button>') +
      '<div class="two"><div>' +
      card('原件预览', '<div class="pv"><div class="paper"><div class="pl"></div><div class="pl w80"></div><div class="pl w60"></div>' +
        '<div class="ph2"></div><div class="pl"></div><div class="pl w80"></div><div class="pl w90"></div><div class="pl w70"></div>' +
        '<div class="bbox" style="top:38%;left:12%;width:62%;height:5.5%"></div></div>' +
        '<div class="pvbar"><button class="btn xs sec">上一页</button><span class="tiny">1 / 3</span><button class="btn xs sec">下一页</button>' +
        '<div class="grow"></div><span class="tiny dim">识别耗时 4.2 秒</span></div></div>', null, true) +
      '</div><div>' +
      card('识别的字段', rows.map(r =>
        '<div class="airow"><div class="airh"><span class="mn">' + r[0] + '</span><span class="conf ' + r[2] + '">' +
        (r[2] === 'hi' ? '高' : r[2] === 'md' ? '中' : '低') + '</span></div>' +
        '<input class="ipt' + (r[2] === 'lo' ? ' err' : '') + '" value="' + r[1] + '" placeholder="需手工填写">' +
        '<div class="tiny dim">' + r[3] + '</div></div>').join('') +
        '<div class="note mt12">' + ic('alert') + '<span>低置信度字段必须人工填写后才能保存。AI 不会直接写入业务库。</span></div>') +
      card('识别到的附件', '<div class="flist"><div class="fi"><span class="fic">' + ic('file') + '</span><div><b>合同扫描件 3 页.pdf</b><div class="sub2">2.4 MB · 将挂到本合同</div></div></div></div>') +
      '</div></div>';
  }
});
