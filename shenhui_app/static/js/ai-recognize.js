/* AI 识别合同：上传 / 已有附件 → 轮询进度 → 左预览右字段核对。 */
(function () {
  'use strict';

  var root = document.getElementById('aiRecog');
  if (!root) return;

  var startUrl = root.getAttribute('data-start-url');
  var discardPattern = root.getAttribute('data-discard-url');
  var cid = root.getAttribute('data-cid') || '';

  var pick = document.getElementById('aiPick');
  var progress = document.getElementById('aiProgress');
  var review = document.getElementById('aiReview');
  var fileInput = document.getElementById('aiFile');
  var startBtn = document.getElementById('aiStartBtn');
  var startRow = document.getElementById('aiStartRow');
  var filenameEl = document.getElementById('aiFilename');
  var elapsedEl = document.getElementById('aiElapsed');
  var pctEl = document.getElementById('aiPct');
  var bar = document.getElementById('aiBar');
  var statusEl = document.getElementById('aiStatus');
  var errorEl = document.getElementById('aiError');
  var actionsEl = document.getElementById('aiProgressActions');
  var stepEls = document.querySelectorAll('#aiSteps li');
  var form = document.getElementById('aiApplyForm');
  var previewBody = document.getElementById('previewBody');
  var previewName = document.getElementById('previewName');
  var previewDownload = document.getElementById('previewDownload');
  var csrf = form ? form.querySelector('[name="csrf_token"]') : null;

  var typeEl = document.getElementById('cType');
  var fC = document.getElementById('fCustomer');
  var fS = document.getElementById('fSupplier');
  var selC = document.getElementById('cCustomer');
  var selS = document.getElementById('cSupplier');
  var cpEl = document.getElementById('cCounterparty');
  var hintEl = document.getElementById('partyHint');

  var STEPS = ['upload', 'ocr', 'extract', 'done'];
  var pollTimer = null;
  var animTimer = null;
  var currentJob = null;
  var currentPct = 4;
  var capPct = 10;
  var startedAt = 0;

  function setStep(active) {
    var at = STEPS.indexOf(active);
    Array.prototype.forEach.call(stepEls, function (li, i) {
      li.className = '';
      if (at < 0) return;
      if (active === 'done' || i < at) li.className = 'done';
      else if (i === at) li.className = 'on';
    });
  }

  function setBar(pct) {
    currentPct = Math.max(0, Math.min(100, pct));
    if (bar) bar.style.width = currentPct + '%';
    if (pctEl) pctEl.textContent = Math.round(currentPct) + '%';
  }

  function animateTo(cap) {
    capPct = cap;
    if (animTimer) return;
    animTimer = setInterval(function () {
      if (currentPct >= capPct) return;
      setBar(currentPct + Math.max(0.6, (capPct - currentPct) * 0.08));
    }, 300);
  }

  function stopAnim() {
    if (animTimer) { clearInterval(animTimer); animTimer = null; }
  }

  function stopPoll() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  function resetProgress() {
    stopAnim();
    stopPoll();
    currentJob = null;
    startedAt = 0;
    currentPct = 4;
    capPct = 10;
    setBar(4);
    setStep('upload');
    if (statusEl) statusEl.textContent = '正在上传…';
    if (elapsedEl) elapsedEl.textContent = '';
    if (errorEl) { errorEl.hidden = true; errorEl.textContent = ''; }
    if (actionsEl) actionsEl.hidden = true;
    if (progress) progress.hidden = true;
  }

  function fail(message) {
    stopAnim();
    stopPoll();
    if (errorEl) {
      errorEl.hidden = false;
      errorEl.textContent = message || '识别失败，请重试。';
    }
    if (statusEl) statusEl.textContent = '识别失败';
    if (actionsEl) actionsEl.hidden = false;
  }

  function begin(file, aid) {
    resetProgress();
    startedAt = Date.now();
    if (pick) pick.hidden = true;
    if (progress) progress.hidden = false;
    if (review) review.hidden = true;
    if (filenameEl) filenameEl.textContent = file ? file.name : '正在读取附件…';
    setStep('upload');
    animateTo(12);

    var fd = new FormData();
    if (file) fd.append('file', file);
    if (aid) fd.append('aid', aid);
    if (cid) fd.append('cid', cid);
    if (csrf) fd.append('csrf_token', csrf.value);

    fetch(startUrl, { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (r) {
        return r.json().catch(function () {
          return { ok: false, error: '服务返回异常（HTTP ' + r.status + '）' };
        });
      })
      .then(function (res) {
        if (!res.ok) { fail(res.error); return; }
        currentJob = res.job_id;
        if (filenameEl && res.filename) filenameEl.textContent = res.filename;
        poll(res.status_url);
      })
      .catch(function (err) {
        fail('上传失败：' + (err && err.message ? err.message : '网络异常'));
      });
  }

  function poll(url) {
    if (!url) return;
    function tick() {
      fetch(url, { credentials: 'same-origin' })
        .then(function (r) {
          return r.json().catch(function () {
            return { ok: false, error: '进度读取失败（HTTP ' + r.status + '）' };
          });
        })
        .then(function (d) {
          if (!d.ok) { fail(d.error || '识别作业已失效，请重新识别。'); return; }
          if (elapsedEl && startedAt) {
            elapsedEl.textContent = '已用 ' + Math.round((Date.now() - startedAt) / 1000) + ' 秒';
          }
          if (d.stage === 'error') { fail(d.error || d.message); return; }
          if (d.stage === 'done') { finish(d); return; }
          render(d);
        })
        .catch(function () { /* 网络抖动时继续轮询 */ });
    }
    tick();
    pollTimer = setInterval(tick, 800);
  }

  function render(d) {
    setStep(d.stage || 'ocr');
    if (statusEl) statusEl.textContent = d.message || '';
    if (d.stage === 'extract') animateTo(92);
    else animateTo(50);
  }

  function setField(name, value) {
    if (!form) return;
    var el = form.querySelector('[name="' + name + '"]');
    if (!el || value === undefined || value === null || value === '') return;
    var v = String(value);
    if (name === 'amount') {
      v = (v === '0' || v === '0.0') ? '' : v;
      if (!v) return;
    }
    if (el.tagName === 'SELECT') {
      var hit = null;
      Array.prototype.forEach.call(el.options, function (o) {
        if (o.value === v) hit = o;
      });
      if (!hit) {
        Array.prototype.forEach.call(el.options, function (o) {
          if (hit || !o.value) return;
          if (v.indexOf(o.value) >= 0 || o.value.indexOf(v) >= 0) hit = o;
        });
      }
      if (hit) el.value = hit.value;
      return;
    }
    if (el.type === 'date' && !/^\d{4}-\d{2}-\d{2}$/.test(v)) return;
    el.value = v;
  }

  /* 对方单位 → 客户/供应商档案：按合同类型切换下拉，名称归一后自动匹配 */
  function partyKey(text) {
    return String(text || '').replace(/\s+/g, '')
      .replace(/（/g, '(').replace(/）/g, ')').replace(/[，,。.;；、]+$/, '');
  }

  function roleForType() {
    var v = typeEl ? typeEl.value : '';
    if (v === '销售合同') return 'customer';
    if (v === '采购合同') return 'supplier';
    return '';
  }

  function partyNames() {
    if (!cpEl || !cpEl.value) return [];
    return cpEl.value.split(/[，,、;；]+/).map(function (s) { return s.trim(); }).filter(Boolean);
  }

  function matchOption(select, names) {
    for (var i = 0; i < names.length; i += 1) {
      for (var j = 0; j < select.options.length; j += 1) {
        var opt = select.options[j];
        if (opt.value && partyKey(opt.textContent) === partyKey(names[i])) return opt.value;
      }
    }
    return '';
  }

  function syncParty() {
    var role = roleForType();
    if (fC) fC.hidden = (role === 'supplier');
    if (fS) fS.hidden = (role === 'customer');
    if (selC) selC.disabled = (role === 'supplier');
    if (selS) selS.disabled = (role === 'customer');
    if (!role) {
      if (hintEl) hintEl.textContent = '请先确认合同类型：销售合同的对方是客户，采购合同的对方是供应商。';
      return;
    }
    var select = role === 'supplier' ? selS : selC;
    var names = partyNames();
    if (!select) return;
    if (!select.value && names.length) {
      var hit = matchOption(select, names);
      if (hit) select.value = hit;
    }
    if (!hintEl) return;
    var label = role === 'supplier' ? '供应商' : '客户';
    if (select.value) {
      var chosen = select.options[select.selectedIndex];
      hintEl.textContent = '已关联' + label + '档案：' + (chosen ? chosen.textContent.trim() : '');
    } else if (names.length) {
      hintEl.textContent = '未匹配到' + label + '档案，保存时将自动建档：' + names[0]
        + '（信息不全的会在首页待办里提醒补全）';
    } else {
      hintEl.textContent = '未识别到对方单位，请手动选择' + label + '档案。';
    }
  }

  function showPreview(d) {
    if (!previewBody) return;
    if (previewName) previewName.textContent = d.filename || '';
    if (previewDownload) previewDownload.href = d.download_url || '#';
    previewBody.innerHTML = '';

    if (d.preview_kind === 'pdf' && d.preview_url) {
      var frame = document.createElement('iframe');
      frame.src = d.preview_url;
      frame.title = '合同预览';
      previewBody.appendChild(frame);
    } else if (d.preview_kind === 'image' && d.preview_url) {
      var img = document.createElement('img');
      img.src = d.preview_url;
      img.alt = d.filename || '合同预览';
      previewBody.appendChild(img);
    } else {
      var box = document.createElement('div');
      box.className = 'ai-no-preview';
      box.textContent = '该格式不支持在线预览，请下载原件查看。';
      previewBody.appendChild(box);
    }
  }

  function finish(d) {
    stopAnim();
    stopPoll();
    setBar(100);
    setStep('done');
    if (statusEl) statusEl.textContent = '识别完成';
    if (elapsedEl) elapsedEl.textContent = '用时 ' + (d.elapsed || 0) + ' 秒';
    if (actionsEl) actionsEl.hidden = true;

    var f = d.fields || {};
    ['contract_no', 'name', 'counterparty', 'type', 'amount', 'sign_date',
      'start_date', 'end_date', 'region', 'remark'].forEach(function (k) {
      setField(k, f[k]);
    });
    if (d.extra) setField('extra_info', d.extra);

    syncParty();
    if (d.apply_url && form) form.action = d.apply_url;

    showPreview(d);

    if (progress) progress.hidden = true;
    if (review) {
      review.hidden = false;
      review.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }

  function retry() {
    if (currentJob && discardPattern) {
      fetch(discardPattern.replace('__JOB__', currentJob), {
        method: 'POST', credentials: 'same-origin'
      }).catch(function () { /* 忽略清理失败 */ });
    }
    resetProgress();
    if (review) review.hidden = true;
    if (pick) pick.hidden = false;
    if (fileInput) fileInput.value = '';
    if (startRow) startRow.hidden = true;
    if (startBtn) { startBtn.hidden = true; startBtn.disabled = true; }
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  if (fileInput && startBtn) {
    fileInput.addEventListener('change', function () {
      var has = !!(fileInput.files && fileInput.files.length);
      if (startRow) startRow.hidden = !has;
      if (startBtn) { startBtn.hidden = !has; startBtn.disabled = !has; }
    });
    startBtn.addEventListener('click', function () {
      var file = fileInput.files && fileInput.files[0];
      if (file) begin(file, null);
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll('.ai-file-item'), function (btn) {
    btn.addEventListener('click', function () {
      begin(null, btn.getAttribute('data-aid'));
    });
  });

  var retryBtn = document.getElementById('aiRetryBtn');
  var againBtn = document.getElementById('aiAgainBtn');
  if (retryBtn) retryBtn.addEventListener('click', retry);
  if (againBtn) againBtn.addEventListener('click', retry);

  if (typeEl) typeEl.addEventListener('change', syncParty);
  if (cpEl) cpEl.addEventListener('input', syncParty);
  syncParty();

  var applyError = document.getElementById('aiApplyError');
  if (form) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var submitBtn = form.querySelector('button[type="submit"]');
      var label = submitBtn ? submitBtn.textContent : '';
      if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = '保存中…'; }
      if (applyError) { applyError.hidden = true; applyError.textContent = ''; }

      fetch(form.action, {
        method: 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'fetch' }
      })
        .then(function (r) {
          return r.json().catch(function () {
            return { ok: false, error: '保存失败（HTTP ' + r.status + '）' };
          });
        })
        .then(function (res) {
          if (!res.ok) {
            if (applyError) {
              applyError.hidden = false;
              applyError.textContent = res.error || '保存失败，请检查后重试。';
            }
            if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = label; }
            applyError && applyError.scrollIntoView({ behavior: 'smooth', block: 'center' });
            return;
          }
          window.location.href = res.redirect || window.location.href;
        })
        .catch(function (err) {
          if (applyError) {
            applyError.hidden = false;
            applyError.textContent = '保存失败：' + (err && err.message ? err.message : '网络异常');
          }
          if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = label; }
        });
    });
  }
})();
