/* 客户表单即时查重：输入停止 400ms → POST /api/customers/dup-check →
   表单顶部展示候选 / 相似提示；命中阻断维度时禁用提交。
   纯原生 ES6，无依赖。接口契约见 blueprints/dupcheck.py。 */
(function () {
  'use strict';

  var form = document.querySelector('form[data-dup-url]');
  if (!form) return;

  var url = form.getAttribute('data-dup-url');
  if (!url) return;

  var fields = form.querySelectorAll('[data-dup-check]');
  if (!fields.length) return;

  var box = document.getElementById('dupCheckBox');
  var titleEl = document.getElementById('dupCheckTitle');
  var hintEl = document.getElementById('dupCheckHint');
  var listEl = document.getElementById('dupCheckList');
  var submitBtn = form.querySelector('button[type="submit"], input[type="submit"]');

  var DEBOUNCE = 400;
  var timer = null;
  var seq = 0;          // 请求序号：只渲染最后一次响应（竞态收口）
  var blocked = false;  // 当前是否处于「阻断级命中」状态

  function value(name) {
    var el = form.querySelector('[name="' + name + '"]');
    if (!el || el.disabled) return '';
    return (el.value || '').trim();
  }

  function payload() {
    var data = {
      name: value('name'),
      tax_no: value('tax_no'),
      phone: value('contact_phone'),
      region: value('region'),
      address: value('address'),
      customer_type: value('type')
    };
    var exclude = (form.getAttribute('data-dup-exclude') || '').trim();
    if (exclude) data.exclude_id = exclude;
    return data;
  }

  function csrfToken() {
    var el = form.querySelector('[name="csrf_token"]');
    return el ? el.value : '';
  }

  function hasInput(data) {
    return !!(data.name || data.tax_no || data.phone || data.address);
  }

  function setBlocked(next) {
    blocked = !!next;
    if (submitBtn) submitBtn.disabled = blocked;
    if (submitBtn) submitBtn.setAttribute('aria-disabled', blocked ? 'true' : 'false');
  }

  function clearList() {
    if (!listEl) return;
    while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
  }

  function hide() {
    if (box) box.hidden = true;
    clearList();
  }

  function paint(kind) {
    if (!box) return;
    box.hidden = false;
    if (kind === 'danger') box.style.borderColor = 'var(--danger, #c0392b)';
    else if (kind === 'warn') box.style.borderColor = 'var(--warn)';
    else box.style.borderColor = 'var(--line, #d8d2c4)';
  }

  function fill(kind, title, hint, items) {
    paint(kind);
    if (titleEl) titleEl.textContent = title;
    if (hintEl) hintEl.textContent = hint || '';
    clearList();
    if (!listEl) return;
    listEl.hidden = !items.length;
    items.forEach(function (item) {
      var li = document.createElement('li');
      var name = item.name || '—';
      var no = item.customer_no || '—';
      var reason = item.reason || item.match_dimension || '命中';
      li.textContent = name + '（' + no + '）｜命中：' + reason;
      listEl.appendChild(li);
    });
  }

  function render(body) {
    var candidates = (body && body.candidates) || [];
    var warnings = (body && body.warnings) || [];
    if (candidates.length) {
      setBlocked(true);
      fill('danger', '疑似重复客户（已阻断保存）',
        '请先处理重复客户：改用已存在档案继续维护，或修改名称 / 税号后再保存。',
        candidates);
      return;
    }
    setBlocked(false);
    if (warnings.length) {
      fill('warn', '疑似重复客户（保存时需填写主体关系说明）',
        'V1.3 R4-3：命中相似特征时，需填写主体关系说明后方可保存。',
        warnings);
      return;
    }
    fill('ok', '查重通过', '未发现重复客户。', []);
  }

  function check() {
    timer = null;
    var data = payload();
    if (!hasInput(data)) {
      hide();
      setBlocked(false);
      return;
    }

    var mine = ++seq;
    var headers = {
      'Content-Type': 'application/json',
      'X-Requested-With': 'fetch'
    };
    var token = csrfToken();
    if (token) headers['X-CSRFToken'] = token;

    fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: headers,
      body: JSON.stringify(data)
    }).then(function (resp) {
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      return resp.json();
    }).then(function (body) {
      if (mine !== seq) return;   // 只渲染最后一次请求的响应
      render(body || {});
    }).catch(function () {
      if (mine !== seq) return;
      // 错误静默降级：不打断输入，也不在前端拦提交；
      // 保存时服务端仍会强制查重，重复客户跑不掉。
      hide();
      setBlocked(false);
    });
  }

  function schedule() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(check, DEBOUNCE);
  }

  Array.prototype.forEach.call(fields, function (el) {
    el.addEventListener('input', schedule);
    el.addEventListener('change', schedule);
  });
  // 客户类型决定查重维度（企业 / 个人 / 政府），切换后重算
  var typeEl = form.querySelector('[name="type"]');
  if (typeEl) typeEl.addEventListener('change', schedule);

  // 兜底：阻断态下任何提交路径（回车 / 脚本触发）都不放行
  form.addEventListener('submit', function (event) {
    if (!blocked) return;
    event.preventDefault();
    paint('danger');
    if (hintEl) hintEl.textContent = '请先处理重复客户，再保存。';
    if (box && box.scrollIntoView) {
      box.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  });
})();
