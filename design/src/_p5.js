/* ============================================================
   页面视图 · 第三批：应收 / 发票 / 收款 / 人事 / 印章
   ============================================================ */

/* ---------------- 19. 应收账龄 ---------------- */
def('receivables', {
  title: '应收账龄', crumb: ['经营分析', '应收账龄'], nav: 'receivables',
  render() {
    const buckets = [
      { n: '未到期', v: 486000, c: 'ok', p: 42 },
      { n: '1–30 天', v: 212000, c: 'wn', p: 18 },
      { n: '31–90 天', v: 168000, c: 'wn', p: 15 },
      { n: '91–180 天', v: 142000, c: 'dg', p: 12 },
      { n: '180 天以上', v: 150000, c: 'dg', p: 13 }
    ];
    const rows = [
      ['HT-2026-0039', '邯郸市城市管理综合行政执法局', 96000, 48000, 48000, '31–90 天', 52, '2026-10-09'],
      ['HT-2026-0038', '河北美临多维粮油贸易有限公司', 42000, 0, 42000, '91–180 天', 96, '—'],
      ['HT-2026-0029', '邯郸市丛台区住房和城乡建设局', 208000, 104000, 104000, '180 天以上', 187, '2026-05-28'],
      ['HT-2026-0033', '邯郸市永年区农业农村局', 184000, 184000, 0, '已结清', 0, '2026-11-20'],
      ['HT-2026-0041', '邯郸市肥乡区人民法院', 128000, 64000, 64000, '未到期', 0, '2026-10-08'],
      ['HT-2026-0036', '涉县经济开发区管理委员会', 520000, 156000, 364000, '未到期', 0, '2026-09-02']
    ];
    return ph('应收账龄', '未收合计 <b>¥ 1,158,000.00</b> · 逾期 <b>¥ 392,000.00</b>（占 33.9%）',
      '<button class="btn sec">' + ic('down') + '导出对账单</button>' +
      '<button class="btn pri" onclick="openDrawer(\'payment-d\',\'登记收款\')">' + ic('plus') + '登记收款</button>') +

      '<div class="aging">' + buckets.map(b =>
        '<div class="agc"><div class="agl">' + b.n + '</div><div class="agv ' + b.c + '">¥ ' + wan(b.v) + '<small>万</small></div>' +
        '<div class="bar mt8"><i class="' + b.c + '" style="width:' + b.p + '%"></i></div></div>').join('') + '</div>' +

      '<div class="card"><div class="fbar">' +
      '<input class="inp" style="width:240px" placeholder="合同编号 / 客户" oninput="filterRows(this,\'#arBody\')">' +
      '<select class="inp" style="width:120px"><option>全部账龄</option><option>未到期</option><option>已逾期</option><option>已结清</option></select>' +
      '<div class="grow"></div><span class="tiny dim">账龄按「合同到期日」与「最后一笔收款」孰早计算</span></div>' +
      tbl([{ t: '合同编号', w: '130px' }, { t: '客户' }, { t: '合同额', cls: 'num', w: '120px' },
        { t: '已收', cls: 'num', w: '120px' }, { t: '未收', cls: 'num', w: '120px' },
        { t: '账龄', w: '110px' }, { t: '最近收款', w: '110px' }],
        rows.map(r => [
          '<span class="mono">' + r[0] + '</span>',
          '<div class="ellip" style="max-width:280px">' + r[1] + '</div>',
          money(r[2]), '<span style="color:var(--ok)">' + money(r[3]) + '</span>',
          '<b style="color:' + (r[4] <= 0 ? 'var(--n400)' : r[6] > 90 ? 'var(--dg)' : r[6] > 0 ? 'var(--wn)' : 'var(--n800)') + '">' + money(r[4]) + '</b>',
          r[5] === '已结清' ? tag('已结清', 'ok') : r[5] === '未到期' ? tag('未到期', 'nt') : tag(r[5], r[6] > 90 ? 'dg' : 'wn'),
          r[7]
        ]), { check: true, id: 'arBody' }) + pager(31, 1, 20) + '</div>';
  }
});

/* ---------------- 20. 发票登记 ---------------- */
def('invoice-new', {
  title: '发票登记', crumb: ['经营分析', '发票登记'], nav: 'receivables',
  render() {
    return ph('登记发票', '一张发票可分摊到多份合同，分摊额合计必须等于发票金额') +
      '<div class="narrow"><div class="form">' +
      '<div class="fsec"><div class="sh"><span class="n">1</span>发票信息</div><div class="grid3">' +
      field('发票号码', '<input class="ipt" placeholder="8 位或 20 位">', { req: 1 }) +
      field('开票日期', '<input class="ipt" type="date" value="2026-12-01">', { req: 1 }) +
      field('发票类型', '<select class="ipt"><option>增值税专用发票</option><option>增值税普通发票</option></select>') +
      field('价税合计（元）', '<input class="ipt money" value="64000.00">', { req: 1 }) +
      field('税率', '<select class="ipt"><option>6%</option><option>3%</option><option>9%</option><option>13%</option></select>') +
      field('税额（元）', '<input class="ipt money" value="3622.64" disabled style="color:var(--n400)">', { hint: '按税率自动算' }) +
      '</div></div>' +
      '<div class="fsec"><div class="sh"><span class="n">2</span>分摊到合同<span class="hint">合计需等于 64,000.00</span></div>' +
      '<div class="alloc"><div class="alrow"><select class="inp ipt"><option>HT-2026-0041 肥乡区法院综合审判楼</option></select>' +
      '<input class="ipt money" value="64000.00" style="width:150px"><button class="btn gho sm">' + ic('x') + '</button></div>' +
      '<button class="btn sec sm mt12">' + ic('plus') + '再加一份合同</button></div>' +
      '<div class="flex jcb mt12" style="padding-top:11px;border-top:1px dashed var(--n200)"><span class="sm2 muted">分摊合计</span><b class="tnum" style="color:var(--ok)">¥ 64,000.00 ✓</b></div></div>' +
      '<div class="fsec"><div class="sh"><span class="n">3</span>发票影像</div>' +
      '<div class="drop">' + ic('up') + '<b>上传发票 PDF 或照片</b><span>也可先用 AI 识别自动填表</span></div></div>' +
      '<div class="fcatch"><button class="btn pri">保存</button><a class="btn sec" href="#/invoice-ocr">' + ic('spark') + '改用 AI 识别</a></div>' +
      '</div></div>';
  }
});

/* ---------------- 21. 发票 OCR ---------------- */
def('invoice-ocr', {
  title: 'AI 识别发票', crumb: ['经营分析', 'AI 识别发票'], nav: 'receivables',
  render() {
    return ph('AI 识别发票', '上传发票后自动填入号码、金额、税额与开票日期，核对后保存',
      '<a class="btn sec" href="#/invoice-new">手动登记</a>') +
      '<div class="two"><div>' +
      card('发票影像', '<div class="pv"><div class="paper" style="background:#FDFBF6;border-color:#E6DFCF"><div class="pl w40"></div>' +
        '<div class="ph2"></div><div class="pl"></div><div class="pl w60"></div><div class="pl w80"></div>' +
        '<div class="bbox" style="top:30%;left:50%;width:34%;height:6%"></div></div></div>', null, true) +
      '</div><div>' +
      card('识别结果',
        field('发票号码', '<input class="ipt" value="24322000000123456789">') +
        field('开票日期', '<input class="ipt" type="date" value="2026-10-08">') +
        field('价税合计（元）', '<input class="ipt money" value="64000.00">') +
        field('税额（元）', '<input class="ipt money" value="3622.64">', { hint: '识别置信度 96%' }) +
        field('销售方', '<input class="ipt" value="河北鑫奥工程咨询有限公司">') +
        field('购买方', '<input class="ipt" value="邯郸市肥乡区人民法院">') +
        '<div class="note">' + ic('alert') + '<span>识别后仍需选择分摊合同，系统不会自动关联。</span></div>' +
        '<button class="btn pri blk mt12">填入登记表</button>') +
      '</div></div>';
  }
});

/* ---------------- 22. 收款登记 ---------------- */
def('payment-new', {
  title: '登记收款', crumb: ['经营分析', '登记收款'], nav: 'receivables',
  render() {
    return ph('登记收款', '收款会自动冲抵对应合同的未收金额') +
      '<div class="narrow"><div class="form">' +
      '<div class="fsec"><div class="sh"><span class="n">1</span>收款信息</div><div class="grid2">' +
      field('收款日期', '<input class="ipt" type="date" value="2026-12-01">', { req: 1 }) +
      field('收款金额（元）', '<input class="ipt money" value="64000.00">', { req: 1 }) +
      field('收款方式', '<select class="ipt"><option>银行转账</option><option>支票</option><option>承兑汇票</option></select>') +
      field('收款账户', '<select class="ipt"><option>基本户 · 建行邯郸分行</option><option>一般户 · 工行丛台支行</option></select>') +
      '</div></div>' +
      '<div class="fsec"><div class="sh"><span class="n">2</span>指定合同</div>' +
      '<select class="inp ipt"><option>HT-2026-0041 肥乡区法院综合审判楼 · 未收 64,000.00</option><option>HT-2026-0040 京津新材料园区管网 · 未收 356,000.00</option></select>' +
      '<div class="mt12" style="padding:11px 13px;background:var(--n25);border-radius:8px">' +
      '<div class="flex jcb sm2"><span class="muted">合同金额</span><b class="tnum">¥ 128,000.00</b></div>' +
      '<div class="flex jcb sm2 mt8"><span class="muted">本次收款后未收</span><b class="tnum" style="color:var(--ok)">¥ 0.00</b></div></div></div>' +
      '<div class="fsec"><div class="sh"><span class="n">3</span>凭证</div>' +
      '<div class="drop">' + ic('up') + '<b>上传银行回单</b><span>可选，便于日后对账</span></div></div>' +
      '<div class="fcatch"><button class="btn pri">保存收款</button><button class="btn sec">保存并继续</button></div>' +
      '</div></div>';
  }
});

/* ---------------- 23. 员工列表 ---------------- */
def('employees', {
  title: '员工档案', crumb: ['组织', '员工档案'], nav: 'employees',
  render() {
    const rows = [
      ['马立亚', '总经理 / 超级管理员', '工程咨询部', '138****6621', '2019-03-01', '在职'],
      ['李静', '咨询工程师', '工程咨询部', '139****3308', '2021-07-15', '在职'],
      ['王振', '项目经理', '项目管理部', '137****8872', '2020-11-02', '在职'],
      ['张宁', '咨询师', '工程咨询部', '135****4491', '2022-04-18', '在职'],
      ['赵敏', '综合专员', '综合部', '136****2203', '2023-09-11', '在职'],
      ['刘伟', '实习咨询师', '工程咨询部', '133****7712', '2025-07-01', '已离职']
    ];
    return ph('员工档案', '共 <b>18</b> 名员工 · 在职 <b>17</b> 名 · 本月离职 <b>1</b> 名',
      '<a class="btn sec" href="#/handover">' + ic('exchange') + '交接中心</a>' +
      '<button class="btn pri" onclick="openDrawer(\'employee-d\',\'新建员工\')">' + ic('plus') + '新建员工</button>') +
      '<div class="card"><div class="fbar">' +
      '<input class="inp" style="width:220px" placeholder="姓名 / 手机号" oninput="filterRows(this,\'#epBody\')">' +
      '<select class="inp" style="width:120px"><option>全部部门</option><option>工程咨询部</option><option>项目管理部</option><option>综合部</option></select>' +
      '<select class="inp" style="width:110px"><option>全部状态</option><option>在职</option><option>已离职</option></select>' +
      '<div class="grow"></div></div>' +
      tbl([{ t: '姓名', w: '150px' }, { t: '岗位', w: '150px' }, { t: '部门', w: '120px' }, { t: '手机', w: '130px' },
        { t: '入职日期', w: '110px' }, { t: '状态', w: '90px' }, { t: '', cls: 'ra', w: '80px' }],
        rows.map(r => [
          '<div class="flex aic gap8"><span class="av" style="width:26px;height:26px;font-size:11.5px">' + r[0][0] + '</span><b>' + r[0] + '</b></div>',
          r[1], r[2], '<span class="mono">' + r[3] + '</span>', r[4],
          r[5] === '在职' ? tag('在职', 'ok', true) : tag('已离职', 'nt', true),
          r[5] === '在职' ? '<button class="btn xs gho">' + ic('more') + '</button>' : '<a class="btn xs sec" href="#/handover">去交接</a>'
        ]), {}) + pager(18, 1, 20) + '</div>';
  }
});

/* ---------------- 24. 员工表单 ---------------- */
def('employee-new', {
  title: '新建员工', crumb: ['组织', '员工档案'], nav: 'employees',
  render() {
    return ph('新建员工', '身份证号等敏感信息仅超级管理员与部门管理员可见') +
      '<div class="narrow"><div class="form">' +
      '<div class="fsec"><div class="sh"><span class="n">1</span>基本信息</div><div class="grid2">' +
      field('姓名', '<input class="ipt">', { req: 1 }) +
      field('手机号', '<input class="ipt">', { req: 1 }) +
      field('身份证号', '<input class="ipt" placeholder="18 位">', { hint: '用于执业资格与社保登记' }) +
      field('岗位', '<input class="ipt" placeholder="例：咨询工程师">') +
      '</div></div>' +
      '<div class="fsec"><div class="sh"><span class="n">2</span>归属</div><div class="grid2">' +
      field('部门', '<select class="ipt"><option>工程咨询部</option><option>项目管理部</option><option>综合部</option></select>', { req: 1 }) +
      field('角色', '<select class="ipt"><option>普通员工</option><option>部门管理员</option><option>超级管理员</option></select>') +
      field('入职日期', '<input class="ipt" type="date">') +
      field('在职状态', '<select class="ipt"><option>在职</option><option>试用</option><option>已离职</option></select>') +
      '</div></div>' +
      '<div class="fsec"><div class="sh"><span class="n">3</span>账号</div>' +
      '<label class="optrow" style="padding:11px 12px;border:1px solid var(--n200);border-radius:9px"><input type="checkbox" checked><div><b>同时创建登录账号</b><div class="tiny dim">用户名取手机号，初始密码 123456，首次登录强制修改</div></div></label></div>' +
      '<div class="fcatch"><button class="btn pri">保存</button><button class="btn sec">保存并继续</button></div>' +
      '</div></div>';
  }
});

/* ---------------- 25. 印章列表 ---------------- */
def('seals', {
  title: '印章登记', crumb: ['组织', '印章登记'], nav: 'seals',
  render() {
    const rows = [
      ['公司公章', '圆形 · 42mm', '综合部 · 赵敏', '在用', '本月 12 次'],
      ['合同专用章', '圆形 · 40mm', '综合部 · 赵敏', '在用', '本月 8 次'],
      ['财务专用章', '圆形 · 38mm', '财务 · 马立亚', '在用', '本月 3 次'],
      ['法人名章', '方形 · 20mm', '综合部 · 赵敏', '在用', '本月 1 次'],
      ['已作废公章（2021 版）', '圆形 · 42mm', '综合部 · 封存', '已封存', '—']
    ];
    return ph('印章登记', '共 <b>5</b> 枚印章 · 在用 <b>4</b> 枚 · 本月用印 <b>24</b> 次',
      '<a class="btn sec" href="#/seal-use">' + ic('plus') + '用印登记</a>' +
      '<button class="btn pri" onclick="openDrawer(\'seal-d\',\'新增印章\')">' + ic('plus') + '新增印章</button>') +
      '<div class="card">' +
      tbl([{ t: '印章名称' }, { t: '规格', w: '140px' }, { t: '保管人', w: '170px' }, { t: '状态', w: '90px' }, { t: '本月使用', w: '110px' }, { t: '', cls: 'ra', w: '80px' }],
        rows.map(r => ['<b>' + r[0] + '</b>', r[1], r[2],
          r[3] === '在用' ? tag('在用', 'ok', true) : tag('已封存', 'nt', true), r[4],
          '<button class="btn xs gho">' + ic('more') + '</button>']), {}) + '</div>' +
      card('最近用印记录',
        tbl([{ t: '日期', w: '110px' }, { t: '印章' }, { t: '用途' }, { t: '关联合同', w: '140px' }, { t: '借用人', w: '100px' }, { t: '归还', w: '80px' }],
          [
            ['2026-12-01', '合同专用章', '肥乡区法院可研合同用印', '<span class="mono">HT-2026-0041</span>', '马立亚', tag('已还', 'ok')],
            ['2026-11-29', '公司公章', '投标文件封面用印', '—', '李静', tag('已还', 'ok')],
            ['2026-11-28', '财务专用章', '银行开户资料', '—', '赵敏', tag('已还', 'ok')],
            ['2026-11-27', '合同专用章', '京津新材料园区管网合同用印', '<span class="mono">HT-2026-0040</span>', '马立亚', tag('未还', 'wn')]
          ], {})) ;
  }
});

/* ---------------- 26. 印章表单 ---------------- */
def('seal-new', {
  title: '新增印章', crumb: ['组织', '印章登记'], nav: 'seals',
  render() {
    return ph('新增印章') + '<div class="narrow"><div class="form">' +
      '<div class="fsec"><div class="sh"><span class="n">1</span>印章信息</div><div class="grid2">' +
      field('印章名称', '<input class="ipt" placeholder="例：合同专用章">', { req: 1 }) +
      field('规格', '<input class="ipt" placeholder="例：圆形 40mm">') +
      field('保管人', '<select class="ipt"><option>赵敏（综合部）</option><option>马立亚（总经理）</option></select>', { req: 1 }) +
      field('启用日期', '<input class="ipt" type="date">') +
      '</div>' + field('印模', '<div class="drop">' + ic('up') + '<b>上传印模照片</b><span>用于用印时比对</span></div>') + '</div>' +
      '<div class="fcatch"><button class="btn pri">保存</button><button class="btn sec">取消</button></div></div></div>';
  }
});

/* ---------------- 27. 用印登记 ---------------- */
def('seal-use', {
  title: '用印登记', crumb: ['组织', '印章登记'], nav: 'seals',
  render() {
    return ph('用印登记', '每次用印留痕，可追溯到合同与经办人') +
      '<div class="narrow"><div class="form">' +
      '<div class="fsec"><div class="sh"><span class="n">1</span>用印信息</div><div class="grid2">' +
      field('印章', '<select class="ipt"><option>合同专用章</option><option>公司公章</option><option>财务专用章</option><option>法人名章</option></select>', { req: 1 }) +
      field('用印日期', '<input class="ipt" type="date" value="2026-12-01">', { req: 1 }) +
      field('借用人', '<select class="ipt"><option>马立亚</option><option>李静</option><option>王振</option></select>', { req: 1 }) +
      field('关联合同', '<select class="ipt"><option>HT-2026-0041 肥乡区法院综合审判楼</option><option>（不关联）</option></select>') +
      '</div>' + field('用印事由', '<textarea class="ipt" placeholder="例：合同正本一式肆份用印"></textarea>', { req: 1 }) +
      '</div>' +
      '<div class="fsec"><div class="sh"><span class="n">2</span>归还</div>' +
      '<div class="grid2">' + field('是否已归还', '<select class="ipt"><option>已归还</option><option>未归还</option></select>') +
      field('归还时间', '<input class="ipt" type="datetime-local">') + '</div></div>' +
      '<div class="fcatch"><button class="btn pri">保存记录</button></div></div></div>';
  }
});
