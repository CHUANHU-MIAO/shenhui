(function () {
  'use strict';

  function initCustomerList(root) {
    var scope = root || document;
    var table = scope.querySelector('[data-customer-list]');
    if (!table || table.dataset.clReady === '1') return;
    table.dataset.clReady = '1';

    var bar = scope.querySelector('[data-bulk-bar]');
    var count = scope.querySelector('[data-bulk-count]');
    var selectPage = scope.querySelector('[data-select-page]');
    var toggle = scope.querySelector('[data-bulk-toggle]');
    var exportLink = scope.querySelector('[data-bulk-export]');
    var transferLink = scope.querySelector('[data-bulk-transfer]');
    var boxes = Array.prototype.slice.call(
      table.querySelectorAll('[data-customer-select]')
    );

    if (!bar || !boxes.length) return;

    function selectedIds() {
      return boxes.filter(function (box) {
        return box.checked;
      }).map(function (box) {
        return box.value;
      });
    }

    function update() {
      var ids = selectedIds();
      bar.hidden = ids.length === 0;
      if (count) count.textContent = String(ids.length);

      var encodedIds = encodeURIComponent(ids.join(','));
      if (exportLink) {
        exportLink.href = '/customers/export?ids=' + encodedIds;
        exportLink.setAttribute('aria-disabled', ids.length ? 'false' : 'true');
      }
      if (transferLink) {
        var base = transferLink.getAttribute('data-batch-transfer-url') ||
          '/crm/transfer/batch';
        transferLink.href = base + '?ids=' + encodedIds;
        transferLink.setAttribute('aria-disabled', ids.length ? 'false' : 'true');
      }

      if (selectPage) {
        selectPage.checked = ids.length > 0 && ids.length === boxes.length;
        selectPage.indeterminate = ids.length > 0 && ids.length < boxes.length;
      }
    }

    boxes.forEach(function (box) {
      box.addEventListener('change', update);
    });

    if (selectPage) {
      selectPage.addEventListener('change', function () {
        boxes.forEach(function (box) {
          box.checked = selectPage.checked;
        });
        update();
      });
    }

    if (toggle) {
      toggle.addEventListener('click', function () {
        var shouldCheck = !boxes.every(function (box) { return box.checked; });
        boxes.forEach(function (box) {
          box.checked = shouldCheck;
        });
        update();
      });
    }

    update();
  }

  function init() {
    initCustomerList(document);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
  if (!window.__shCustomerListPageBound) {
    window.__shCustomerListPageBound = true;
    document.addEventListener('sh:page', init);
  }
})();
