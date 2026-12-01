/* ============================================================
   页面视图 · 第二批：客户 / 供应商 / 时效
   ============================================================ */

/* ---------------- 8. 客户列表 ---------------- */
def('customers', {
  title: '客户维护', crumb: ['客户维护', '客户档案'], nav: 'customers',
  render() {
    const rows = D.customers.map(c => [
      '<div class="pri">' + c.name + '</div><div class="sub2 mono">' + c.no + '</div>',
      '<span class="mono">' + c.code + '</span>',
      tag(c.ind, 'nt'),
      c.region,
      '<span class="lv ' + c.lv + '">' + c.lv + '</span>',
      c.owner,
      '<span class="tnum">' + c.cnt + '</span>',
      '<button class="btn xs gho">' + ic('more') + '</button>'
    ]);
    return ph('客户维护', '共 <b>64</b> 家客户 · 与供应商双向关联 <b>3</b> 家',
      '<button class="btn sec">' + ic('down') + '导出</button>' +
      '<button class="btn pri" onclick="openDrawer(\'customer-new-d\',\'新建客户\')">' + ic('plus') + '新建客户</button>') +
      '<div class="card"><div class="fbar">' +
      '<input class="inp" style="width:240px" placeholder="客户名称 / 编号 / 信用代码" oninput="filterRows(this,\'#cuBody\')">' +
      '<select class="inp" style="width:110px"><option>全部行业</option><option>政府机关</option><option>制造业</option><option>信息技术</option></select>' +
      '<select class="inp" style="width:110px"><option>全部等级</option><option>A 级</option><option>B 级</option><option>C 级</option></select>' +
      '<select class="inp" style="width:110px"><option>全部负责人</option><option>马立亚</option><option>李静</option></select>' +
      '<div class="grow"></div><span class="tiny dim">资料待补全 <b style="color:var(--wn)">5</b> 家</span></div>' +
      tbl([{ t: '客户名称' }, { t: '统一社会信用代码', w: '186px' }, { t: '行业', w: '92px' }, { t: '地区', w: '180px' },
        { t: '等级', w: '60px' }, { t: '负责人', w: '90px' }, { t: '合同', w: '60px' }, { t: '', cls: 'ra', w: '44px' }],
        rows, { check: true, id: 'cuBody' }) + pager(64, 1, 20) + '</div>';
  }
});

/* ---------------- 9. 新建客户 ---------------- */
function partyForm(kind) {
  const isC = kind === 'customer';
  return '<div class="form">' +
    '<div class="fsec"><div class="sh"><span class="n">1</span>主体信息</div><div class="grid2">' +
      field((isC ? '客户' : '供应商') + '名称', '<input class="ipt" placeholder="营业执照上的全称">', { req: 1 }) +
      field('统一社会信用代码', '<input class="ipt" placeholder="18 位">', { hint: '填写后自动查重，避免重复建档' }) +
      field('行业', '<select class="ipt"><option>请选择</option><option>政府机关</option><option>制造业</option><option>建筑业</option><option>信息技术</option></select>') +
      field('地区', '<input class="ipt" placeholder="输入即搜，可选可手填">') +
    '</div></div>' +
    '<div class="fsec"><div class="sh"><span class="n">2</span>联系与归属</div><div class="grid2">' +
      field('负责人', '<select class="ipt"><option>马立亚（本人）</option></select>') +
      field('归属部门', '<select class="ipt"><option>工程咨询部</option><option>项目管理部</option></select>') +
      field('详细地址', '<input class="ipt" placeholder="省 / 市 / 区 + 街道门牌">') +
      field('等级', '<select class="ipt"><option>A 级 · 战略客户</option><option selected>B 级 · 一般客户</option><option>C 级 · 观察</option></select>') +
    '</div></div>' +
    (isC ? '<div class="fsec"><div class="sh"><span class="n">3</span>身份与联系</div>' +
      '<label class="optrow" style="padding:11px 12px;border:1px solid var(--n200);border-radius:9px"><input type="checkbox"><div><b>同时是供应商</b><div class="tiny dim">勾选后将与供应商档案建立双向关联，四个身份字段双向同步</div></div></label>' +
      '<div class="grid2 mt12">' + field('联系人', '<input class="ipt" placeholder="姓名">') + field('联系电话', '<input class="ipt" placeholder="手机或座机">') + '</div></div>' : '') +
    '<div class="fsec"><div class="sh"><span class="n">' + (isC ? '4' : '3') + '</span>备注</div>' +
      '<textarea class="ipt" placeholder="合作背景、结算方式、注意事项"></textarea></div>' +
    '<div class="fcatch"><button class="btn pri">保存</button><button class="btn sec">保存并继续</button>' +
    '<div class="grow"></div><button class="btn gho">取消</button></div></div>';
}
def('customer-new', {
  title: '新建客户', crumb: ['客户维护', '新建客户'], nav: 'customers',
  render() { return ph('新建客户', '只有名称是必填，其余可以后补 — 缺的字段会进入首页待办') + '<div class="narrow">' + partyForm('customer') + '</div>'; }
});
def('supplier-new', {
  title: '新建供应商', crumb: ['供应商维护', '新建供应商'], nav: 'suppliers',
  render() { return ph('新建供应商', '只有名称是必填，其余可以后补') + '<div class="narrow">' + partyForm('supplier') + '</div>'; }
});

/* ---------------- 10/13. 客户 / 供应商详情 ---------------- */
function partyDetail(kind) {
  const isC = kind === 'customer';
  const c = isC ? D.customers[3] : D.suppliers[0];
  const tabs = isC ? ['概览', '合同 1', '跟进 6', '联系人 2', '附件 3'] : ['概览', '合同 1', '联系人 2', '附件 1'];
  return ph(c.name, '<span class="mono">' + c.no + '</span> · ' + c.ind + ' · ' + c.region + ' · 负责人 ' + c.owner,
    '<button class="btn sec">' + ic('edit') + '编辑</button>' +
    (isC ? '<button class="btn sec" onclick="openDrawer(\'follow-d\',\'新增跟进记录\')">' + ic('plus') + '记跟进</button>' : '') +
    '<button class="btn pri" onclick="openDrawer(\'contract-new-d\',\'登记合同\')">' + ic('plus') + '登记合同</button>') +

    '<div class="card mb16"><div class="sum">' +
    '<div><em>关联合同</em><b class="big2">' + c.cnt + ' <small style="font-size:12px;font-weight:400;color:var(--n400)">份</small></b></div>' +
    '<div><em>累计合同额</em><b class="big2 mny">¥ ' + money(isC ? 42000 : 18600) + '</b></div>' +
    '<div><em>已回款</em><b class="big2" style="color:var(--ok)">¥ 0.00</b></div>' +
    '<div><em>资料完整度</em><b><span style="color:var(--wn)">62%</span><div class="bar mt8" style="width:120px"><i class="wn" style="width:62%"></i></div></b></div>' +
    '</div></div>' +

    '<div class="tabs">' + tabs.map((t, i) => '<button class="' + (i === 0 ? 'on' : '') + '">' + t + '</button>').join('') + '</div>' +

    '<div class="split"><div>' +
    card('基本信息', '<dl class="kv dl2">' +
      '<dt>名称</dt><dd>' + c.name + '</dd>' +
      '<dt>' + (isC ? '客户' : '供应商') + '编号</dt><dd class="mono">' + c.no + '</dd>' +
      '<dt>信用代码</dt><dd class="mono">' + c.code + '</dd>' +
      '<dt>行业</dt><dd>' + c.ind + '</dd>' +
      '<dt>地区</dt><dd>' + c.region + '</dd>' +
      '<dt>等级</dt><dd><span class="lv ' + c.lv + '">' + c.lv + ' 级</span></dd>' +
      '<dt>负责人</dt><dd>' + c.owner + ' · 工程咨询部</dd>' +
      '<dt>数据来源</dt><dd>' + (isC ? '合同登记自动建档' : '手工录入') + '</dd>' +
      '</dl>' +
      '<div class="warnbox mt16">' + ic('alert') + '<div><b>资料待补全</b><div class="tiny" style="margin-top:3px">缺：' +
      (isC ? '详细地址、邮政编码、开户行' : '联系人、联系电话、详细地址') + '。补齐后此提示自动消失。</div></div></div>') +
    card('最近跟进 <span class="tiny dim" style="font-weight:400;margin-left:6px">共 6 条</span>',
      '<div class="tl">' +
      [['2026-11-28', '电话沟通续签事宜，对方确认 12 月中旬走内部审批', '马立亚'],
       ['2026-11-12', '提交验收资料第三批，等待基建科签字', '马立亚'],
       ['2026-10-26', '现场踏勘，补充地质资料', '王振']]
        .map((x, i) => '<div class="it' + (i === 0 ? ' on' : '') + '"><div class="t1">' + x[1] + '</div><div class="t2">' + x[0] + ' · ' + x[2] + '</div></div>').join('') +
      '</div><button class="btn gho sm mt12">查看全部跟进</button>') +
    '</div><div>' +
    card('联系人',
      ['王科长|基建科 · 138****6621|主要', '李工|技术对接 · 139****3308|次要'].map(x => {
        const p = x.split('|');
        return '<div class="fi"><span class="av" style="width:30px;height:30px;font-size:12px">' + p[0][0] + '</span>' +
          '<div style="min-width:0"><b>' + p[0] + '</b><div class="sub2">' + p[1] + '</div></div>' + tag(p[2], p[2] === '主要' ? 'ac' : 'nt') + '</div>';
      }).join('')) +
    card('关联关系',
      (isC ? '<div class="fi" style="padding:4px 0"><span class="fic">' + ic('truck') + '</span><div><b>供应商身份未关联</b><div class="sub2">若该单位同时是供应商，可在此建立关联</div></div></div><button class="btn sec sm blk mt12">关联为供应商</button>'
        : '<div class="fi" style="padding:4px 0"><span class="fic">' + ic('cust') + '</span><div><b>客户身份未关联</b><div class="sub2">建立关联后身份字段双向同步</div></div></div><button class="btn sec sm blk mt12">关联为客户</button>')) +
    card('附件',
      ['营业执照.pdf|340 KB', '开户许可证.jpg|1.2 MB'].map(f => {
        const p = f.split('|');
        return '<div class="fi"><span class="fic">' + ic('file') + '</span><div style="min-width:0"><b class="ellip">' + p[0] + '</b><div class="sub2">' + p[1] + '</div></div><button class="btn xs gho">下载</button></div>';
      }).join('')) +
    '</div></div>';
}
def('customer-detail', { title: '客户详情', crumb: ['客户维护', '客户详情'], nav: 'customers', render() { return partyDetail('customer'); } });
def('supplier-detail', { title: '供应商详情', crumb: ['供应商维护', '供应商详情'], nav: 'suppliers', render() { return partyDetail('supplier'); } });

/* ---------------- 11. 供应商列表 ---------------- */
def('suppliers', {
  title: '供应商维护', crumb: ['供应商维护', '供应商档案'], nav: 'suppliers',
  render() {
    const rows = D.suppliers.map(c => [
      '<div class="pri">' + c.name + '</div><div class="sub2 mono">' + c.no + '</div>',
      tag(c.ind, 'nt'), c.region,
      '<span class="lv ' + c.lv + '">' + c.lv + '</span>',
      c.owner, '<span class="tnum">' + c.cnt + '</span>',
      c.cnt ? tag('合作中', 'ok') : tag('未合作', 'nt'),
      '<button class="btn xs gho">' + ic('more') + '</button>'
    ]);
    return ph('供应商维护', '共 <b>28</b> 家供应商 · 采购合同 <b>9</b> 份',
      '<button class="btn pri" onclick="openDrawer(\'supplier-new-d\',\'新建供应商\')">' + ic('plus') + '新建供应商</button>') +
      '<div class="card"><div class="fbar">' +
      '<input class="inp" style="width:240px" placeholder="供应商名称 / 编号" oninput="filterRows(this,\'#spBody\')">' +
      '<select class="inp" style="width:110px"><option>全部行业</option><option>软件服务</option><option>图文印刷</option><option>检测服务</option></select>' +
      '<div class="grow"></div><span class="tiny dim">资料待补全 <b style="color:var(--wn)">4</b> 家</span></div>' +
      tbl([{ t: '供应商名称' }, { t: '行业', w: '96px' }, { t: '地区', w: '180px' }, { t: '等级', w: '60px' },
        { t: '负责人', w: '90px' }, { t: '采购合同', w: '80px' }, { t: '状态', w: '88px' }, { t: '', cls: 'ra', w: '44px' }],
        rows, { check: true, id: 'spBody' }) + pager(28, 1, 20) + '</div>';
  }
});

/* ---------------- 14. 时效列表 ---------------- */
def('expiry', {
  title: '时效文件', crumb: ['时效文件', '证照与资质'], nav: 'expiry',
  render() {
    const stMap = { '已过期': ['dg', 'dg'], '紧急': ['dg', 'dg'], '预警': ['wn', 'wn'], '临期': ['wn', 'wn'], '正常': ['ok', 'ok'], '长期': ['nt', 'nt'] };
    const rows = D.expiry.map(e => {
      const k = stMap[e.st][0];
      const left = e.days === null ? '<span class="dim">长期有效</span>'
        : e.days < 0 ? '<b style="color:var(--dg)">过期 ' + (-e.days) + ' 天</b>'
        : '<b style="color:' + (e.days <= 3 ? 'var(--dg)' : e.days <= 30 ? 'var(--wn)' : 'var(--n600)') + '">剩 ' + e.days + ' 天</b>';
      return [
        '<div class="pri">' + e.name + '</div><div class="sub2 mono">' + e.no + '</div>',
        tag(e.cat, 'nt'), e.own,
        e.end || '—', left, e.dept, tag(e.st, k, true),
        '<button class="btn xs gho">' + ic('more') + '</button>'
      ];
    });
    return ph('时效文件', '共 <b>46</b> 份在档 · 30 天内到期 <b>6</b> 份 · 已过期 <b>2</b> 份',
      '<button class="btn sec">' + ic('down') + '导出</button>' +
      '<a class="btn sec" href="#/expiry-ocr">' + ic('spark') + 'AI 识别录入</a>' +
      '<button class="btn pri" onclick="openDrawer(\'expiry-new-d\',\'登记文件\')">' + ic('plus') + '登记文件</button>') +
      '<div class="card"><div class="fbar">' +
      '<input class="inp" style="width:250px" placeholder="名称 / 证书号 / 权利人 / 发证机构" oninput="filterRows(this,\'#exBody\')">' +
      '<select class="inp" style="width:112px"><option>全部类别</option><option>资质证书</option><option>体系认证</option><option>专利</option><option>执业资格</option><option>软著</option></select>' +
      '<select class="inp" style="width:112px"><option>全部保管部门</option><option>综合部</option><option>工程咨询部</option><option>技术部</option></select>' +
      '<select class="inp" style="width:112px"><option>全部状态</option><option>30 天内到期</option><option>已过期</option><option>长期有效</option></select>' +
      '<div class="grow"></div><span class="tiny dim">按到期日升序</span></div>' +
      tbl([{ t: '文件名称 / 证书号' }, { t: '类别', w: '92px' }, { t: '权利人', w: '180px' }, { t: '到期日', w: '110px' },
        { t: '剩余', w: '106px' }, { t: '保管部门', w: '96px' }, { t: '状态', w: '92px' }, { t: '', cls: 'ra', w: '44px' }],
        rows, { check: true, id: 'exBody' }) + pager(46, 1, 12) + '</div>';
  }
});

/* ---------------- 15. 登记时效文件 ---------------- */
def('expiry-new', {
  title: '登记文件', crumb: ['时效文件', '登记文件'], nav: 'expiry',
  render() {
    return ph('登记时效文件', '到期日决定提醒窗口：提前 30 天临期、10 天预警、3 天紧急') +
      '<div class="narrow"><div class="form">' +
      '<div class="fsec"><div class="sh"><span class="n">1</span>文件信息</div><div class="grid2">' +
      field('文件名称', '<input class="ipt" placeholder="例：工程咨询单位甲级资信证书">', { req: 1 }) +
      field('类别', '<select class="ipt"><option>资质证书</option><option>体系认证</option><option>专利</option><option>执业资格</option><option>软著</option></select>', { req: 1 }) +
      field('证书 / 专利号', '<input class="ipt">') +
      field('发证机构', '<input class="ipt" placeholder="例：中国工程咨询协会">') +
      '</div></div>' +
      '<div class="fsec"><div class="sh"><span class="n">2</span>权利人与保管</div><div class="grid2">' +
      field('权利人 / 持有人', '<input class="ipt" value="河北鑫奥工程咨询有限公司">') +
      field('保管部门', '<select class="ipt"><option>综合部</option><option>工程咨询部</option><option>技术部</option></select>') +
      field('发证日期', '<input class="ipt" type="date">') +
      field('到期日', '<input class="ipt" type="date">', { hint: '长期有效可留空' }) +
      '</div>' +
      '<label class="optrow mt12" style="padding:11px 12px;border:1px solid var(--n200);border-radius:9px"><input type="checkbox"><div><b>长期有效</b><div class="tiny dim">勾选后不进入到期提醒，适合软著、商标等无期限证书</div></div></label></div>' +
      '<div class="fsec"><div class="sh"><span class="n">3</span>扫描件</div>' +
      '<div class="drop">' + ic('up') + '<b>点击或拖入证书扫描件</b><span>支持 PDF / JPG / PNG，可多选</span></div></div>' +
      '<div class="fcatch"><button class="btn pri">保存</button><button class="btn sec">保存并继续</button></div>' +
      '</div></div>';
  }
});

/* ---------------- 16. 时效详情 ---------------- */
def('expiry-detail', {
  title: '时效详情', crumb: ['时效文件', 'ISO9001 质量管理体系认证'], nav: 'expiry',
  render() {
    return ph('ISO9001 质量管理体系认证证书', '<span class="mono">00124Q3XXXXR0M</span> · 体系认证 · 综合部保管',
      '<button class="btn sec">' + ic('edit') + '编辑</button>' +
      '<button class="btn sec">' + ic('refresh') + '登记续期</button>' +
      '<button class="btn pri">' + ic('up') + '上传扫描件</button>') +
      '<div class="card mb16"><div class="sum">' +
      '<div><em>到期日</em><b class="big2">2026-12-08</b></div>' +
      '<div><em>剩余</em><b class="big2" style="color:var(--wn)">7 <small style="font-size:12px;font-weight:400">天</small></b></div>' +
      '<div><em>状态</em><b>' + tag('预警', 'wn', true) + '</b></div>' +
      '<div><em>提醒已发</em><b>2 次 · 最近 2026-11-30</b></div>' +
      '</div></div>' +
      '<div class="split"><div>' +
      card('证书信息', '<dl class="kv dl2">' +
        '<dt>文件名称</dt><dd>ISO9001 质量管理体系认证证书</dd>' +
        '<dt>证书编号</dt><dd class="mono">00124Q3XXXXR0M</dd>' +
        '<dt>类别</dt><dd>体系认证</dd>' +
        '<dt>发证机构</dt><dd>中国质量认证中心</dd>' +
        '<dt>权利人</dt><dd>河北鑫奥工程咨询有限公司</dd>' +
        '<dt>保管部门</dt><dd>综合部</dd>' +
        '<dt>发证日期</dt><dd>2023-12-09</dd>' +
        '<dt>到期日</dt><dd>2026-12-08</dd>' +
        '</dl>') +
      card('扫描件', '<div class="flist"><div class="fi"><span class="fic">' + ic('file') + '</span><div style="min-width:0"><b class="ellip">ISO9001 证书 2023-2026.pdf</b><div class="sub2">1.1 MB · 上传于 2023-12-15</div></div><button class="btn xs gho">下载</button></div></div>') +
      '</div><div>' +
      card('提醒记录', '<div class="tl">' +
        '<div class="it on"><div class="t1">第 2 次提醒 · 邮件 + 站内</div><div class="t2">2026-11-30 09:00 · 收件 3 人</div></div>' +
        '<div class="it"><div class="t1">第 1 次提醒 · 站内</div><div class="t2">2026-11-08 09:00 · 收件 3 人</div></div>' +
        '<div class="it"><div class="t1">进入提醒窗口</div><div class="t2">2026-11-08 · 剩余 30 天</div></div>' +
        '</div>') +
      card('下一步建议', '<div class="sm2" style="line-height:1.85;color:var(--n700)">' +
        '<div class="flex gap8 mb12"><span class="tag wn">优先</span><span>联系认证中心预约年审，通常需提前 15 个工作日</span></div>' +
        '<div class="flex gap8 mb12"><span class="tag nt">其次</span><span>准备上一年度管理评审记录与内审报告</span></div>' +
        '<div class="flex gap8"><span class="tag nt">提醒</span><span>新证书取得后在此登记续期，历史记录自动保留</span></div></div>') +
      '</div></div>';
  }
});

/* ---------------- 17. 时效 OCR ---------------- */
def('expiry-ocr', {
  title: 'AI 识别录入', crumb: ['时效文件', 'AI 识别录入'], nav: 'expiry',
  render() {
    return ph('AI 识别录入证书', '上传证书照片或扫描件，自动抽取名称、编号、发证机构与到期日',
      '<a class="btn sec" href="#/expiry">返回列表</a>') +
      '<div class="two"><div>' +
      card('原件', '<div class="pv"><div class="paper" style="transform:rotate(-1.2deg)"><div class="pl w60"></div>' +
        '<div class="ph2"></div><div class="pl"></div><div class="pl w80"></div><div class="pl w90"></div>' +
        '<div class="pl w70"></div><div class="ph2"></div><div class="pl w80"></div>' +
        '<div class="bbox" style="top:24%;left:10%;width:70%;height:6%"></div></div></div>', null, true) +
      '</div><div>' +
      card('识别结果',
        ['文件名称|ISO9001 质量管理体系认证证书|hi', '证书编号|00124Q3XXXXR0M|hi', '类别|体系认证|hi',
          '发证机构|中国质量认证中心|md', '权利人|河北鑫奥工程咨询有限公司|hi', '到期日|2026-12-08|md']
          .map(x => {
            const p = x.split('|');
            return '<div class="airow"><div class="airh"><span class="mn">' + p[0] + '</span><span class="conf ' + p[2] + '">' +
              (p[2] === 'hi' ? '高' : '中') + '</span></div><input class="ipt" value="' + p[1] + '"></div>';
          }).join('') +
        '<button class="btn pri blk mt16">确认并建档</button>' +
        '<div class="tiny dim" style="text-align:center;margin-top:8px">识别结果不会直接入库，确认后才写入</div>') +
      '</div></div>';
  }
});

/* ---------------- 18. AI 批量补录 ---------------- */
def('expiry-ai', {
  title: 'AI 批量补录', crumb: ['时效文件', '批量补录'], nav: 'expiry',
  render() {
    return ph('AI 批量补录', '一次拖入多张证书照片，批量抽取后逐条确认',
      '<a class="btn sec" href="#/expiry">返回列表</a>') +
      '<div class="steps"><div class="step done"><span class="n">' + ic('check') + '</span>上传图片</div>' +
      '<div class="step on"><span class="n">2</span>逐条确认</div><div class="step"><span class="n">3</span>完成</div></div>' +
      '<div class="card"><div class="hd"><h2>已识别 5 条</h2><span class="ext tiny">3 条待确认 · 1 条已确认 · 1 条失败</span></div>' +
      tbl([{ t: '', w: '52px' }, { t: '文件名称' }, { t: '证书号' }, { t: '到期日', w: '110px' }, { t: '置信度', w: '80px' }, { t: '状态', w: '100px' }, { t: '', cls: 'ra', w: '80px' }],
        [
          ['<div class="thumb"></div>', '安全生产许可证', '<span class="mono">(冀)JZ安许证字[2024]00xx</span>', '2026-12-25', tag('高', 'ok'), tag('待确认', 'wn'), '<button class="btn xs sec">核对</button>'],
          ['<div class="thumb"></div>', '工程勘察资质证书 乙级', '<span class="mono">B2130xxxxx</span>', '2027-08-11', tag('高', 'ok'), tag('待确认', 'wn'), '<button class="btn xs sec">核对</button>'],
          ['<div class="thumb"></div>', '高新技术企业证书', '<span class="mono">GR20241300xxxx</span>', '2027-11-30', tag('中', 'wn'), tag('待确认', 'wn'), '<button class="btn xs sec">核对</button>'],
          ['<div class="thumb"></div>', '建筑业企业资质 市政公用 三级', '<span class="mono">D3130xxxxx</span>', '2027-01-09', tag('高', 'ok'), tag('已建档', 'ok'), '<button class="btn xs gho">查看</button>'],
          ['<div class="thumb" style="opacity:.4"></div>', '<span class="dim">—</span>', '<span class="dim">—</span>', '—', tag('低', 'dg'), tag('识别失败', 'dg'), '<button class="btn xs sec">重传</button>']
        ], {}) +
      '<div class="pager"><span>剩余 3 条待确认</span><div class="grow"></div><button class="btn sec sm">全部确认</button><button class="btn pri sm">确认并建档 3 条</button></div>' +
      '</div>';
  }
});
