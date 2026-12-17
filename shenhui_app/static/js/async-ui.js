/* 异步交互层：站内链接和表单改为 fetch + 局部替换，消除整页白屏刷新。
 *
 * 设计原则：
 *   1. 不改后端、不改现有模板的提交语义 —— 服务端照常 return redirect + flash，
 *      本层只是把「整页重定向」在浏览器里翻译成「替换主内容区 + 改地址栏」；
 *   2. 下载、外链、新窗口、命令面板的抽屉、JS 自己 preventDefault 的交互一律放行；
 *   3. 换页后重跑页面脚本并派发 sh:page，让各组件对新 DOM 重新初始化；
 *   4. 抽屉 iframe 内提交成功后通知父窗口刷新列表，不再整页跳。
 */
(function () {
  'use strict';

  var seq = 0;                 // 只接受最后一次请求的结果，避免快速连点串页
  var inFrame = window.self !== window.top;

  function sameOrigin(url) {
    try {
      return new URL(url, location.href).origin === location.origin;
    } catch (e) {
      return false;
    }
  }

  function isDownload(url) {
    var path = new URL(url, location.href).pathname;
    return /\/(export|download)(\/|$)/.test(path) ||
           /\.(xlsx|xls|csv|zip|docx?|pdf)$/i.test(path);
  }

  function progress(on) {
    var bar = document.getElementById('shProgress');
    if (!bar) {
      bar = document.createElement('div');
      bar.id = 'shProgress';
      bar.className = 'sh-progress';
      document.body.appendChild(bar);
    }
    bar.classList.toggle('on', !!on);
  }

  function toast(message, kind) {
    var box = document.createElement('div');
    box.className = 'sh-toast ' + (kind || 'info');
    box.textContent = message || '';
    document.body.appendChild(box);
    window.setTimeout(function () { box.classList.add('on'); }, 10);
    window.setTimeout(function () {
      box.classList.remove('on');
      window.setTimeout(function () { box.remove(); }, 240);
    }, 3000);
  }

  /* ---- 预取：鼠标移到导航/列表链接上时先取回页面 ----
   * 局域网里单页 10-50ms 感觉不出差别，但外网/隧道下一个来回就是几百毫秒，
   * 悬停 80ms 后开始取，点下去时通常已经在缓存里，观感上就是「秒开」。
   * 缓存只留 GET 的 HTML，8 秒过期，最多 10 条；有写操作就整体清空。 */
  var PREFETCH_TTL = 8000;
  var PREFETCH_MAX = 10;
  var PREFETCH_DELAY = 80;
  var prefetchCache = new Map();
  var prefetching = Object.create(null);
  var prefetchTimer = null;

  function prefetch(url) {
    var key;
    try { key = new URL(url, location.href).href; } catch (e) { return; }
    if (prefetchCache.has(key) || prefetching[key]) return;
    prefetching[key] = true;
    fetch(key, {
      credentials: 'same-origin',
      headers: { 'X-Shenhui-Ajax': '1' }
    }).then(function (response) {
      if (!response.ok) return null;
      var type = response.headers.get('content-type') || '';
      if (type.indexOf('text/html') < 0) return null;
      return response.text().then(function (html) {
        if (prefetchCache.size >= PREFETCH_MAX) {
          var oldest = prefetchCache.keys().next();
          if (!oldest.done) prefetchCache.delete(oldest.value);
        }
        prefetchCache.set(key, { html: html, url: response.url || key, at: Date.now() });
      });
    }).catch(function () {
      /* 预取失败就退化成正常点击，不提示 */
    }).then(function () {
      delete prefetching[key];
    });
  }

  function linkTarget(node) {
    var a = node && node.closest && node.closest('a[href]');
    if (!a || a.target || a.hasAttribute('download') || a.hasAttribute('data-no-ajax')) return null;
    if (a.hasAttribute('data-no-prefetch')) return null;
    var href = a.getAttribute('href');
    if (!href || href.charAt(0) === '#' || /^(javascript|mailto|tel):/i.test(href)) return null;
    if (!sameOrigin(href) || isDownload(href)) return null;
    // 预取会真的发 GET：/logout 这类有副作用的链接绝不能预取，否则鼠标扫过就退出登录。
    var path = new URL(href, location.href).pathname;
    if (path === '/logout' || path.indexOf('/logout/') === 0) return null;
    return href;
  }

  function schedulePrefetch(href) {
    if (prefetchTimer) window.clearTimeout(prefetchTimer);
    prefetchTimer = window.setTimeout(function () { prefetch(href); }, PREFETCH_DELAY);
  }

  document.addEventListener('mouseover', function (e) {
    if (e.buttons) return;  // 拖拽选文字时不要预取
    var href = linkTarget(e.target);
    if (href) schedulePrefetch(href);
  });

  document.addEventListener('focusin', function (e) {
    var href = linkTarget(e.target);
    if (href) prefetch(href);  // 键盘 Tab 切换，直接取
  });

  function saveBlob(blob, response) {    var cd = response.headers.get('content-disposition') || '';
    var match = /filename\*?=(?:UTF-8'')?([^;]+)/i.exec(cd);
    var name = match ? decodeURIComponent(match[1].replace(/^"|"$/g, '').trim()) : 'download';
    var href = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = href;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(function () { URL.revokeObjectURL(href); }, 2000);
    toast('文件已开始下载', 'ok');
  }

  /* 文档级脚本只在首次加载时执行（靠 sh:page 重新初始化）；
     页面级脚本每次换页重跑，因为它要绑定新插入的 DOM。 */
  var GLOBAL_SCRIPTS = ['async-ui.js', 'searchable-select.js', 'region-picker.js', 'command-palette.js'];

  function runScripts(scope) {
    Array.prototype.forEach.call(scope.querySelectorAll('script'), function (old) {
      var script = document.createElement('script');
      Array.prototype.forEach.call(old.attributes, function (attr) {
        script.setAttribute(attr.name, attr.value);
      });
      var src = old.getAttribute('src');
      if (src) {
        if (GLOBAL_SCRIPTS.some(function (name) { return src.indexOf(name) >= 0; })) return;
        var previous = document.querySelector('script[src="' + src + '"]');
        if (previous) previous.remove();
        script.src = src;
      } else {
        script.textContent = old.textContent;
      }
      document.body.appendChild(script);
    });
  }

  function syncNav(doc) {
    var nav = document.querySelector('.sidebar nav');
    var freshNav = doc.querySelector('.sidebar nav');
    if (!nav || !freshNav) return;
    var active = [];
    Array.prototype.forEach.call(freshNav.querySelectorAll('a.active'), function (a) {
      active.push(a.getAttribute('href'));
    });
    Array.prototype.forEach.call(nav.querySelectorAll('a'), function (a) {
      a.classList.toggle('active', active.indexOf(a.getAttribute('href')) >= 0);
    });
    /* 同步所有一级导航组，而不是只同步第一个：
       服务端模板按当前页面只展开所在组，异步换页后前后端必须是同一手风琴口径。 */
    var freshState = Object.create(null);
    Array.prototype.forEach.call(
      freshNav.querySelectorAll('[data-nav-toggle]'),
      function (freshToggle) {
        freshState[freshToggle.getAttribute('data-nav-toggle')] = {
          open: freshToggle.getAttribute('aria-expanded') === 'true',
          active: freshToggle.classList.contains('active')
        };
      }
    );
    Array.prototype.forEach.call(
      nav.querySelectorAll('[data-nav-toggle]'),
      function (toggle) {
        var state = freshState[toggle.getAttribute('data-nav-toggle')];
        var sub = toggle.nextElementSibling;
        var open = !!(state && state.open);
        toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        toggle.classList.toggle('active', !!(state && state.active));
        if (!sub || !sub.classList.contains('subnav')) return;
        if (open) sub.removeAttribute('hidden'); else sub.setAttribute('hidden', '');
      }
    );
  }

  function syncCmdkSeed(doc) {
    var seed = document.getElementById('cmdkSeed');
    var fresh = doc.getElementById('cmdkSeed');
    if (seed && fresh) seed.innerHTML = fresh.innerHTML;
  }

  function applyHtml(html, finalUrl, push) {
    var doc = new DOMParser().parseFromString(html, 'text/html');
    var fresh = doc.querySelector('.content');
    var current = document.querySelector('.content');
    if (!fresh || !current) { window.location.assign(finalUrl); return false; }

    var oldPath = location.pathname;
    var url = new URL(finalUrl, location.href);
    current.innerHTML = fresh.innerHTML;
    if (doc.title) document.title = doc.title;
    var crumb = document.querySelector('.crumb');
    var freshCrumb = doc.querySelector('.crumb');
    if (crumb && freshCrumb) crumb.innerHTML = freshCrumb.innerHTML;
    syncNav(doc);
    syncCmdkSeed(doc);
    if (push !== false && url.href !== location.href) {
      history.pushState({ sh: 1 }, '', url.href);
    }
    runScripts(fresh);
    document.dispatchEvent(new CustomEvent('sh:page', { detail: { url: url.href } }));
    if (oldPath !== url.pathname) window.scrollTo(0, 0);
    return true;
  }

  /* 统一请求出口：返回 Promise<boolean>，true 表示页面内容已更新 */
  function request(url, init, options) {
    var opts = options || {};
    init = init || {};
    var method = (init.method || 'GET').toUpperCase();

    // 命中预取（鼠标悬停时已取回页面）：点击瞬间直接换 DOM，不再等网络
    if (method === 'GET' && !init.body) {
      var key = new URL(url, location.href).href;
      var cached = prefetchCache.get(key);
      if (cached && Date.now() - cached.at < PREFETCH_TTL) {
        var mine0 = ++seq;
        prefetchCache.delete(key);
        progress(true);
        var ok0 = applyHtml(cached.html, cached.url || key, opts.push);
        if (mine0 === seq) progress(false);
        return Promise.resolve(ok0);
      }
    }

    var mine = ++seq;
    init.credentials = 'same-origin';
    init.headers = Object.assign({ 'X-Shenhui-Ajax': '1' }, init.headers || {});
    progress(true);
    return fetch(url, init).then(function (response) {
      var finalUrl = response.url || url;
      var finalPath = new URL(finalUrl, location.href).pathname;
      // 会话过期：交给整页跳转到登录页
      if (response.status === 401 || /\/login(\?|$)/.test(finalPath)) {
        window.location.assign(finalUrl);
        return false;
      }
      var type = response.headers.get('content-type') || '';
      if ((response.headers.get('content-disposition') || '').indexOf('attachment') >= 0) {
        return response.blob().then(function (blob) { saveBlob(blob, response); return false; });
      }
      if (type.indexOf('application/json') >= 0) {
        return response.json().then(function (data) {
          if (data && (data.error || data.ok === false)) toast(data.error || '操作失败', 'error');
          else if (data && data.redirect) request(data.redirect);
          else toast('操作成功', 'ok');
          return false;
        });
      }
      return response.text().then(function (html) {
        return applyHtml(html, finalUrl, opts.push);
      });
    }).then(function (ok) {
      if (mine === seq) progress(false);
      return ok;
    }).catch(function (err) {
      if (mine === seq) {
        progress(false);
        toast('请求失败：' + (err && err.message ? err.message : '网络异常'), 'error');
      }
      return false;
    });
  }

  function setBusy(form, busy) {
    Array.prototype.forEach.call(form.querySelectorAll('button, input[type=submit]'), function (btn) {
      if (btn.type === 'button' || btn.type === 'reset') return;
      if (busy) {
        if (btn.dataset.shText === undefined) btn.dataset.shText = btn.textContent;
        btn.disabled = true;
        btn.textContent = '处理中…';
      } else if (btn.dataset.shText !== undefined) {
        btn.textContent = btn.dataset.shText;
        btn.disabled = false;
        delete btn.dataset.shText;
      }
    });
  }

  /* 站内链接：跳过下载、新窗口、外链、脚本已接管的交互 */
  document.addEventListener('click', function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    var a = e.target && e.target.closest && e.target.closest('a[href]');
    if (!a || a.target || a.hasAttribute('download') || a.hasAttribute('data-no-ajax')) return;
    var href = a.getAttribute('href');
    if (!href || href.charAt(0) === '#' || /^(javascript|mailto|tel):/i.test(href)) return;
    if (!sameOrigin(href) || isDownload(href)) return;
    e.preventDefault();
    request(href);
  });

  /* 表单：GET 拼回 URL，POST 走 FormData / URLSearchParams；服务端逻辑一个字不改 */
  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form || form.tagName !== 'FORM' || e.defaultPrevented) return;
    if (form.target || form.hasAttribute('data-no-ajax')) return;
    var submitter = e.submitter;
    // 同一表单里「上传附件」「重新生成令牌」等按钮用 formaction 指向别的路由
    var url = (submitter && submitter.getAttribute('formaction') && submitter.formAction)
      || form.action || location.href;
    if (!sameOrigin(url)) return;
    var method = ((submitter && submitter.getAttribute('formmethod')) || form.method || 'get').toUpperCase();
    e.preventDefault();
    // 原生提交会带上被点击按钮的 name/value（如合同状态流转），FormData 不会，手动补上
    var data = new FormData(form);
    if (submitter && submitter.name && !data.has(submitter.name)) {
      data.append(submitter.name, submitter.value || '');
    }
    var init = { method: method };
    if (method === 'GET') {
      url += (url.indexOf('?') >= 0 ? '&' : '?') + new URLSearchParams(data).toString();
    } else {
      init.body = form.enctype === 'multipart/form-data' ? data : new URLSearchParams(data);
    }
    setBusy(form, true);
    request(url, init).then(function (ok) {
      setBusy(form, false);
      // 写过库了，预取的页面可能已经过期
      if (method !== 'GET') prefetchCache.clear();
      // 抽屉内提交成功：关掉抽屉并刷新父页面的列表
      if (ok && inFrame) window.parent.postMessage({ sh: 'done' }, '*');
    });
  });

  window.addEventListener('popstate', function () {
    request(location.href, {}, { push: false });
  });

  // 命令面板与父窗口统一走这里，避免再触发整页刷新
  window.shNavigate = function (url) { request(url || location.href); };
})();
