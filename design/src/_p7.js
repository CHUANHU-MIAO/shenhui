/* ============================================================
   导航、路由、抽屉、命令面板与交互
   ============================================================ */
const NAV = [
  { g: '业务模块' },
  { id: 'dash', t: '工作台', i: 'dash' },
  { id: 'contracts', t: '合同管理', i: 'doc', c: '128' },
  { id: 'expiry', t: '时效文件', i: 'clock', c: '6', hot: true },
  { id: 'customers', t: '客户维护', i: 'cust' },
  { id: 'suppliers', t: '供应商维护', i: 'truck' },
  { g: '经营分析' },
  { id: 'receivables', t: '应收账龄', i: 'chart' },
  { id: 'files', t: '统一文件库', i: 'folder' },
  { g: '智能工具' },
  { id: 'assistant', t: 'AI 助手', i: 'bot' },
  { id: 'lab', t: '扩展功能', i: 'grid' },
  { g: '组织' },
  { id: 'employees', t: '员工档案', i: 'users' },
  { id: 'seals', t: '印章登记', i: 'seal' },
  { id: 'handover', t: '交接中心', i: 'exchange' },
  { g: '系统' },
  { id: 'admin', t: '部门与权限', i: 'shield' },
  { id: 'oplogs', t: '操作日志', i: 'log' },
  { id: 'settings', t: '系统设置', i: 'gear' },
  { g: '账户' },
  { id: 'pwd', t: '修改密码', i: 'lock' },
  { id: 'ds', t: '界面规范', i: 'book' }
];

function renderNav(active) {
  const cur = (PAGES[active] || {}).nav || active;
  $('#nv').innerHTML = NAV.map(n => {
    if (n.g) return '<div class="ng">' + n.g + '</div>';
    return '<a class="item ' + (n.id === cur ? 'on' : '') + '" href="#/' + n.id + '" title="' + n.t + '">' +
      ic(n.i) + '<span class="tx">' + n.t + '</span>' +
      (n.c ? '<span class="cnt' + (n.hot ? ' hot' : '') + '">' + n.c + '</span>' : '') + '</a>';
  }).join('');
}

function route() {
  const raw = (location.hash || '#/dash').replace(/^#\/?/, '') || 'dash';
  const id = raw.split('?')[0];
  const qs = raw.indexOf('?') >= 0 ? raw.slice(raw.indexOf('?')) : '';
  const p = PAGES[id] || PAGES['error'];
  const app = $('#app');
  app.classList.toggle('bare', !!p.bare);
  renderNav(id);
  $('#crumb').innerHTML = p.bare ? '' :
    (p.crumb || [p.title]).map((x, i, a) => i === a.length - 1 ? '<b>' + x + '</b>' : '<span>' + x + '</span><i>/</i>').join('');
  $('#pg').innerHTML = p.render();
  const pb = $('#pback');
  if (pb) pb.style.display = p.bare ? 'inline-flex' : 'none';
  document.title = (p.title || '') + ' · 申辉精化综合业务管理平台';
  window.scrollTo(0, 0);
  closeDrawer();
  const dm = qs.match(/drawer=([\w-]+)/);
  if (dm) setTimeout(function () { openDrawer(dm[1], ''); }, 60);
}

/* ---------------- 抽屉 ---------------- */
function dsHead(t) { return '<div class="tiny dim" style="margin-bottom:10px">' + t + '</div>'; }
const DRAWERS = {
  'contract-new-d': {
    title: '登记合同',
    body: '<div class="form" style="gap:14px">' +
      '<div class="grid2">' +
      field('合同类型', '<select class="ipt"><option>销售合同</option><option>采购合同</option></select>', { req: 1 }) +
      field('签订日期', '<input class="ipt" type="date" value="2026-12-01">', { req: 1 }) +
      '</div>' +
      field('合同名称', '<input class="ipt" placeholder="例：XX 项目 可行性研究报告编制">', { req: 1 }) +
      '<div class="grid2">' +
      field('客户档案', '<select class="inp ipt" style="padding-right:26px"><option>— 不选，自动建档 —</option><option>邯郸市肥乡区人民法院</option></select>') +
      field('对方单位', '<input class="ipt" placeholder="合同上的全称">', { req: 1 }) +
      '</div>' +
      '<div class="grid2">' +
      field('合同金额（元）', '<input class="ipt money" value="128000.00">', { req: 1 }) +
      field('到期日', '<input class="ipt" type="date" value="2027-03-31">') +
      '</div>' +
      '<div class="note">' + ic('spark') + '<span>客户档案留空时，按对方单位自动建一条档案，缺的字段进入首页待办。</span></div>' +
      '</div>'
  },
  'customer-new-d': {
    title: '新建客户',
    body: '<div class="form" style="gap:14px">' +
      field('客户名称', '<input class="ipt" placeholder="营业执照全称">', { req: 1 }) +
      '<div class="grid2">' +
      field('统一社会信用代码', '<input class="ipt">') +
      field('地区', '<input class="ipt" placeholder="输入即搜">') +
      '</div>' +
      '<div class="grid2">' +
      field('行业', '<select class="ipt"><option>政府机关</option><option>制造业</option><option>建筑业</option></select>') +
      field('等级', '<select class="ipt"><option>A 级</option><option selected>B 级</option><option>C 级</option></select>') +
      '</div>' +
      '<label class="optrow" style="padding:10px 11px;border:1px solid var(--n200);border-radius:8px"><input type="checkbox"><div><b>同时是供应商</b><div class="tiny dim">与供应商档案建立双向关联</div></div></label>' +
      '</div>'
  },
  'supplier-new-d': {
    title: '新建供应商',
    body: '<div class="form" style="gap:14px">' +
      field('供应商名称', '<input class="ipt" placeholder="营业执照全称">', { req: 1 }) +
      '<div class="grid2">' + field('统一社会信用代码', '<input class="ipt">') + field('地区', '<input class="ipt" placeholder="输入即搜">') + '</div>' +
      '<div class="grid2">' + field('行业', '<select class="ipt"><option>软件服务</option><option>图文印刷</option><option>检测服务</option></select>') +
      field('联系人', '<input class="ipt">') + '</div>' + '</div>'
  },
  'expiry-new-d': {
    title: '登记时效文件',
    body: '<div class="form" style="gap:14px">' +
      field('文件名称', '<input class="ipt" placeholder="例：工程咨询单位甲级资信证书">', { req: 1 }) +
      '<div class="grid2">' +
      field('类别', '<select class="ipt"><option>资质证书</option><option>体系认证</option><option>专利</option><option>执业资格</option></select>') +
      field('证书 / 专利号', '<input class="ipt">') +
      '</div>' +
      '<div class="grid2">' +
      field('发证机构', '<input class="ipt">') +
      field('到期日', '<input class="ipt" type="date">') +
      '</div>' +
      field('保管部门', '<select class="ipt"><option>综合部</option><option>工程咨询部</option><option>技术部</option></select>') +
      '</div>'
  },
  'payment-d': {
    title: '登记收款',
    body: '<div class="form" style="gap:14px">' +
      '<div class="grid2">' + field('收款日期', '<input class="ipt" type="date" value="2026-12-01">', { req: 1 }) +
      field('收款金额（元）', '<input class="ipt money" value="64000.00">', { req: 1 }) + '</div>' +
      field('指定合同', '<select class="ipt"><option>HT-2026-0041 肥乡区法院可研 · 未收 64,000.00</option><option>HT-2026-0040 京津新材料园区管网 · 未收 356,000.00</option></select>') +
      field('收款方式', '<select class="ipt"><option>银行转账</option><option>支票</option><option>承兑汇票</option></select>') +
      '<div class="drop">' + ic('up') + '<b>上传银行回单</b><span>可选</span></div>' + '</div>'
  },
  'follow-d': {
    title: '新增跟进记录',
    body: '<div class="form" style="gap:14px">' +
      field('关联客户', '<select class="ipt"><option>河北美临多维粮油贸易有限公司</option></select>') +
      '<div class="grid2">' + field('跟进日期', '<input class="ipt" type="date" value="2026-12-01">') +
      field('跟进方式', '<select class="ipt"><option>电话</option><option>拜访</option><option>微信</option><option>邮件</option></select>') + '</div>' +
      field('跟进内容', '<textarea class="ipt" placeholder="沟通了什么、对方什么态度、下一步动作"></textarea>', { req: 1 }) +
      field('下次跟进', '<input class="ipt" type="date">', { hint: '填写后进入首页待办' }) +
      '<div class="drop">' + ic('up') + '<b>添加附件</b><span>会议纪要、现场照片</span></div>' + '</div>'
  },
  'employee-d': {
    title: '新建员工',
    body: '<div class="form" style="gap:14px">' +
      '<div class="grid2">' + field('姓名', '<input class="ipt">', { req: 1 }) + field('手机号', '<input class="ipt">', { req: 1 }) + '</div>' +
      field('身份证号', '<input class="ipt" placeholder="18 位">') +
      '<div class="grid2">' + field('部门', '<select class="ipt"><option>工程咨询部</option><option>项目管理部</option><option>综合部</option></select>') +
      field('角色', '<select class="ipt"><option>普通员工</option><option>部门管理员</option></select>') + '</div>' +
      '<label class="optrow" style="padding:10px 11px;border:1px solid var(--n200);border-radius:8px"><input type="checkbox" checked><div><b>同时创建登录账号</b><div class="tiny dim">初始密码 123456，首登强制修改</div></div></label>' +
      '</div>'
  },
  'seal-d': {
    title: '新增印章',
    body: '<div class="form" style="gap:14px">' +
      field('印章名称', '<input class="ipt" placeholder="例：合同专用章">', { req: 1 }) +
      '<div class="grid2">' + field('规格', '<input class="ipt" placeholder="圆形 40mm">') +
      field('保管人', '<select class="ipt"><option>赵敏（综合部）</option><option>马立亚</option></select>') + '</div>' +
      field('启用日期', '<input class="ipt" type="date">') +
      '<div class="drop">' + ic('up') + '<b>上传印模</b><span>用于用印时比对</span></div>' + '</div>'
  }
};
function openDrawer(key, title) {
  const d = DRAWERS[key];
  if (!d) { toast('该操作在原型中未展开'); return; }
  $('#dTitle').textContent = title || d.title;
  $('#dBody').innerHTML = d.body;
  $('#dmask').classList.add('on');
  $('#drawer').classList.add('on');
}
function closeDrawer() {
  $('#dmask').classList.remove('on');
  $('#drawer').classList.remove('on');
}

/* ---------------- 命令面板 ---------------- */
let cmdRows = [], cmdSel = 0;
function cmdSource() {
  const pages = Object.keys(PAGES).filter(k => !(PAGES[k] || {}).bare)
    .map(k => ({ t: PAGES[k].title, s: (PAGES[k].crumb || []).join(' / '), go: '#/' + k, i: 'doc', k: '页面' }));
  const cons = D.contracts.slice(0, 6).map(c => ({ t: c.no + ' ' + c.name, s: c.party, go: '#/contract-detail', i: 'doc', k: '合同' }));
  const cuss = D.customers.slice(0, 4).map(c => ({ t: c.name, s: c.no + ' · ' + c.region, go: '#/customer-detail', i: 'cust', k: '客户' }));
  return pages.concat(cons, cuss);
}
function openCmd() {
  $('#cmask').classList.add('on');
  $('#cInput').value = '';
  renderCmd('');
  setTimeout(() => $('#cInput').focus(), 30);
}
function closeCmd() { $('#cmask').classList.remove('on'); }
function renderCmd(q) {
  const all = cmdSource();
  const terms = q.trim().toLowerCase().split(/\s+/).filter(Boolean);
  cmdRows = all.filter(r => {
    const hay = (r.t + ' ' + r.s + ' ' + r.k).toLowerCase();
    return terms.every(t => hay.indexOf(t) >= 0);
  }).slice(0, 9);
  if (!cmdRows.length) {
    $('#cList').innerHTML = '<li style="cursor:default;color:var(--n400)">没有匹配结果</li>';
    return;
  }
  cmdSel = 0;
  $('#cList').innerHTML = cmdRows.map((r, i) =>
    '<li class="' + (i === 0 ? 'sel' : '') + '" data-i="' + i + '" onclick="goCmd(' + i + ')">' +
    '<span class="ci">' + ic(r.i) + '</span><span class="ellip">' + r.t + '</span><span class="cn">' + r.k + '</span></li>').join('');
}
function goCmd(i) {
  const r = cmdRows[i];
  if (!r) return;
  location.hash = r.go;
  closeCmd();
  toast('已打开：' + r.t.slice(0, 22));
}
function moveCmd(d) {
  if (!cmdRows.length) return;
  cmdSel = (cmdSel + d + cmdRows.length) % cmdRows.length;
  $$('#cList li').forEach((li, i) => li.classList.toggle('sel', i === cmdSel));
}

/* ---------------- 通用交互 ---------------- */
function filterRows(inp, sel) {
  const q = inp.value.trim().toLowerCase();
  const tb = document.querySelector(sel);
  if (!tb || !tb.rows) return;
  Array.prototype.forEach.call(tb.rows, r => {
    r.style.display = (!q || r.textContent.toLowerCase().indexOf(q) >= 0) ? '' : 'none';
  });
}
let toastTimer = null;
function toast(msg) {
  $('#toastTx').textContent = msg;
  $('#toast').classList.add('on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $('#toast').classList.remove('on'), 2100);
}

/* ---------------- 主题切换 ---------------- */
function setTheme(name) {
  const root = document.documentElement;
  if (name === 'navy') root.setAttribute('data-theme', 'navy');
  else root.removeAttribute('data-theme');
  document.querySelectorAll('#thsw button').forEach(b => {
    b.classList.toggle('on', b.dataset.th === name);
  });
  try { localStorage.setItem('v3-theme', name); } catch (e) {}
}

/* ---------------- 启动 ---------------- */
window.addEventListener('hashchange', route);
document.addEventListener('DOMContentLoaded', function () {
  let saved = 'navy';
  const qm = (location.search || '').match(/[?&]theme=(\w+)/);
  if (qm) saved = qm[1];
  else { try { saved = localStorage.getItem('v3-theme') || 'navy'; } catch (e) {} }
  setTheme(saved);

  document.querySelectorAll('#thsw button').forEach(b => {
    b.onclick = () => setTheme(b.dataset.th);
  });

  route();

  $('#foldBtn').onclick = () => { $('#app').classList.toggle('fold'); };
  $('#sbox').onclick = openCmd;
  $('#quickNew').onclick = () => openDrawer('contract-new-d', '登记合同');
  $('#dmask').onclick = closeDrawer;
  $('#dClose').onclick = closeDrawer;
  $('#dCancel').onclick = closeDrawer;
  $('#dOk').onclick = () => { closeDrawer(); toast('已保存（原型演示）'); };
  $('#cmask').onclick = e => { if (e.target.id === 'cmask') closeCmd(); };
  $('#cInput').oninput = e => renderCmd(e.target.value);

  document.addEventListener('keydown', function (e) {
    const meta = e.ctrlKey || e.metaKey;
    if (meta && (e.key === 'k' || e.key === 'K')) { e.preventDefault(); openCmd(); return; }
    if (e.key === 'Escape') { closeCmd(); closeDrawer(); return; }
    if ($('#cmask').classList.contains('on')) {
      if (e.key === 'ArrowDown') { e.preventDefault(); moveCmd(1); }
      if (e.key === 'ArrowUp') { e.preventDefault(); moveCmd(-1); }
      if (e.key === 'Enter') { e.preventDefault(); goCmd(cmdSel); }
    }
  });

  /* 表格行点击进入详情（演示：合同 → 合同详情） */
  document.addEventListener('click', function (e) {
    const tr = e.target.closest && e.target.closest('table.t tbody tr');
    if (!tr || location.hash.indexOf('contract-detail') >= 0) return;
    const tag = tr.closest('table');
    if (!tag) return;
    const hasContract = /HT-\d{4}-\d{4}/.test(tr.textContent);
    if (hasContract) location.hash = '#/contract-detail';
  });
});
