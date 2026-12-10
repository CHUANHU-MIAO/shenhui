/* 未保存修改守卫：只保护真正会写库的 POST 表单。
 *
 * 与 async-ui 的配合：
 * - document capture 先于 async-ui 的冒泡监听执行；取消离开时停掉事件，
 *   async-ui 不会发请求，也不会再弹第二次确认；
 * - 确认离开后先清掉 dirty，再交给 async-ui/浏览器继续导航。
 */
(function () {
  'use strict';

  var CONFIRM_TEXT = '有未保存的修改，确定离开？';
  var dirtyForms = new Set();

  function formMethod(form) {
    // form.method 对无 method 的 GET 表单返回 "get"，不能只看 attribute。
    return String(form.method || form.getAttribute('method') || 'get').toLowerCase();
  }

  function isGuardedForm(form) {
    return !!form &&
      form.tagName === 'FORM' &&
      formMethod(form) === 'post' &&
      !form.closest('[data-no-unsaved-guard]');
  }

  function setDirty(form, dirty) {
    if (!form || form.tagName !== 'FORM') return;
    if (!dirty || !isGuardedForm(form)) {
      dirtyForms.delete(form);
      form.removeAttribute('data-unsaved-dirty');
      return;
    }
    dirtyForms.add(form);
    form.setAttribute('data-unsaved-dirty', '1');
  }

  function formForControl(target) {
    if (!target || !/^(INPUT|SELECT|TEXTAREA)$/i.test(target.tagName || '')) return null;
    var form = target.form || (target.closest && target.closest('form'));
    return isGuardedForm(form) ? form : null;
  }

  function contains(scope, form) {
    return !scope || scope === document || scope === window ||
      scope === form || (scope.contains && scope.contains(form));
  }

  function childGuard(frame) {
    try {
      var win = frame && frame.contentWindow;
      return win && win.shUnsavedGuard;
    } catch (e) {
      return null;
    }
  }

  function hasDirty(scope) {
    var found = false;
    dirtyForms.forEach(function (form) {
      if (!form.isConnected || !isGuardedForm(form)) dirtyForms.delete(form);
      else if (contains(scope, form)) found = true;
    });
    if (found) return true;

    var root = scope && scope.querySelectorAll ? scope : document;
    var frames = root.querySelectorAll('iframe');
    for (var i = 0; i < frames.length; i += 1) {
      var guard = childGuard(frames[i]);
      if (guard && typeof guard.hasDirty === 'function') {
        try {
          if (guard.hasDirty(guard.document)) return true;
        } catch (e) {
          /* 跨源 iframe 不归本页守卫管理。 */
        }
      }
    }
    return false;
  }

  function discard(scope) {
    Array.from(dirtyForms).forEach(function (form) {
      if (contains(scope, form)) setDirty(form, false);
    });

    var root = scope && scope.querySelectorAll ? scope : document;
    Array.prototype.forEach.call(root.querySelectorAll('iframe'), function (frame) {
      var guard = childGuard(frame);
      if (guard && typeof guard.discard === 'function') {
        try { guard.discard(guard.document); } catch (e) {}
      }
    });
  }

  function confirmLeave(scope) {
    if (!hasDirty(scope)) return true;
    if (!window.confirm('有未保存的修改，确定离开？')) return false;
    discard(scope);
    return true;
  }

  function stop(event) {
    event.preventDefault();
    event.stopPropagation();
    event.stopImmediatePropagation();
  }

  function closest(target, selector) {
    return target && target.closest ? target.closest(selector) : null;
  }

  function sameOrigin(href) {
    try {
      return new URL(href, location.href).origin === location.origin;
    } catch (e) {
      return false;
    }
  }

  function leavesPage(anchor) {
    if (!anchor || anchor.hasAttribute('download')) return false;
    if (anchor.target && anchor.target.toLowerCase() !== '_self') return false;
    var href = anchor.getAttribute('href');
    if (!href || href.charAt(0) === '#' || /^(javascript|mailto|tel):/i.test(href)) return false;
    return sameOrigin(href);
  }

  /* input/change 都监听，兼容选择框、日期控件和键盘输入。 */
  function markDirty(event) {
    var form = formForControl(event.target);
    if (form) setDirty(form, true);
  }
  document.addEventListener('input', markDirty, true);
  document.addEventListener('change', markDirty, true);

  /* 提交按钮点击和 submit 两条路径都清 dirty；submit 覆盖键盘回车和 requestSubmit。 */
  document.addEventListener('click', function (event) {
    if (event.defaultPrevented || event.button !== 0) return;
    var control = closest(event.target, 'button, input');
    if (!control || (control.type !== 'submit' && control.type !== 'image')) return;
    setDirty(control.form || (control.closest && control.closest('form')), false);
  }, true);

  document.addEventListener('submit', function (event) {
    setDirty(event.target, false);
  }, true);

  /* capture 阶段先于 async-ui 的 document 冒泡监听。
     站点链接与对话框关闭都只在这里判断一次，避免双弹。 */
  document.addEventListener('click', function (event) {
    if (event.defaultPrevented || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;

    var closeTrigger = closest(event.target, '[data-dialog-close], .sh-x, .sh-mask');
    if (closeTrigger && (!closeTrigger.classList.contains('sh-mask') ||
        event.target === closeTrigger)) {
      if (!confirmLeave(document)) stop(event);
      return;
    }

    var anchor = closest(event.target, 'a[href]');
    if (!leavesPage(anchor)) return;
    if (!confirmLeave(document)) stop(event);
  }, true);

  /* 原生 dialog 按 Esc 会直接 cancel；先拦下，确认后显式 close。 */
  document.addEventListener('cancel', function (event) {
    var dialog = event.target;
    if (!dialog || dialog.tagName !== 'DIALOG' || !hasDirty(dialog)) return;
    event.preventDefault();
    if (confirmLeave(dialog)) dialog.close();
  }, true);

  /* 刷新/关页只能使用浏览器原生 beforeunload 文案，浏览器会替换自定义文本。 */
  window.addEventListener('beforeunload', function (event) {
    if (!hasDirty(document)) return;
    event.preventDefault();
    event.returnValue = '';
  });

  /* 命令面板等调用 shNavigate 的局部导航也要经过同一确认。async-ui 是 defer，
     本脚本虽排在它前面，但 DOMContentLoaded 时它已经暴露了 shNavigate。 */
  function wrapAsyncNavigate() {
    var navigate = window.shNavigate;
    if (typeof navigate !== 'function' || navigate.__shUnsavedGuard) return;
    var guardedNavigate = function () {
      if (!confirmLeave(document)) return;
      return navigate.apply(this, arguments);
    };
    guardedNavigate.__shUnsavedGuard = true;
    window.shNavigate = guardedNavigate;
  }
  document.addEventListener('DOMContentLoaded', wrapAsyncNavigate, { once: true });
  wrapAsyncNavigate();

  /* 异步换页后旧表单已脱离 DOM，顺手清掉状态，避免影响下一页。 */
  document.addEventListener('sh:page', function () {
    Array.from(dirtyForms).forEach(function (form) {
      if (!form.isConnected) setDirty(form, false);
    });
  });

  window.shUnsavedGuard = {
    confirmText: CONFIRM_TEXT,
    document: document,
    hasDirty: hasDirty,
    discard: discard,
    confirmLeave: confirmLeave,
    markDirty: function (form) { setDirty(form, true); },
    clear: function (form) { setDirty(form, false); }
  };
})();
