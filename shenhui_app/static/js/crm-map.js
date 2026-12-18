/* 客户分布地图（ECharts）：按省市聚合 + 下钻部门/主负责人 + 阶段/类型/口径筛选。
 *
 * 兼容站内异步换页（async-ui.js）：
 *   1. 按需单例加载 echarts.min.js 与 china.json，避免多个 script 标签并行加载乱序；
 *   2. 每次进入页面都只操作当前 #crmMapApp 内的 DOM，不跨页留残留监听。
 */
(function () {
  'use strict';

  var root = document.getElementById('crmMapApp');
  if (!root || root.dataset.mapReady === '1') return;
  root.dataset.mapReady = '1';

  var apiUrl = root.getAttribute('data-api-url') || '/crm/map/data';
  var echartsUrl = root.getAttribute('data-echarts-url') || '';
  var geoUrl = root.getAttribute('data-geo-url') || '';
  var worldGeoUrl = root.getAttribute('data-geo-world-url') || '';

  var initNode = root.querySelector('script[data-crm-map-init]');
  var currentData = {};
  try {
    currentData = JSON.parse((initNode && initNode.textContent) || '{}');
  } catch (e) {
    currentData = {};
  }

  var state = normalizeFilters(currentData.filters || {}, 'china');

  var seq = 0;
  var chart = null;
  var chartDom = document.getElementById('crmMapChart');
  var statusEl = document.getElementById('crmMapStatus');

  var selStage = document.getElementById('mapFilterStage');
  var selType = document.getElementById('mapFilterType');
  var selSegment = document.getElementById('mapFilterSegment');
  var selBizSegment = document.getElementById('mapFilterBizSegment');
  var selDept = document.getElementById('mapFilterDept');
  var resetBtn = document.getElementById('mapResetBtn');

  function normalizeFilters(f, fallbackMode) {
    return {
      stage: f.stage || '',
      type: f.type || '',
      segment: f.segment || '',
      biz_segment: f.biz_segment || '',
      province: f.province || '',
      city: f.city || '',
      dept_id: f.dept_id ? String(f.dept_id) : '',
      owner_id: f.owner_id ? String(f.owner_id) : '',
      country: f.country || '',
      // 复审 P1-5：mode 必须透传保留——世界接口无 filters 字段，
      // 此前响应合并后 state.mode 立即丢失，世界渲染永远不执行
      // 初始化时 state 还没赋值：必须由调用方传入兜底 mode，不能反向读 state。
      mode: f.mode || fallbackMode || 'china',
    };
  }

  function esc(text) {
    return String(text == null ? '' : text).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  function loadEcharts() {
    if (window.echarts) return Promise.resolve(window.echarts);
    if (window.__shEchartsPromise) return window.__shEchartsPromise;
    window.__shEchartsPromise = new Promise(function (resolve, reject) {
      if (!echartsUrl) { reject(new Error('缺少 ECharts 脚本路径')); return; }
      var s = document.createElement('script');
      s.src = echartsUrl;
      s.onload = function () {
        if (window.echarts) resolve(window.echarts);
        else reject(new Error('ECharts 加载后未就绪'));
      };
      s.onerror = function () {
        window.__shEchartsPromise = null;
        reject(new Error('ECharts 资源加载失败'));
      };
      document.head.appendChild(s);
    });
    return window.__shEchartsPromise;
  }

  function loadWorldGeo(echarts) {
    if (echarts.getMap && echarts.getMap('world')) return Promise.resolve();
    if (window.__shWorldGeoPromise) return window.__shWorldGeoPromise;
    window.__shWorldGeoPromise = fetch(worldGeoUrl, { credentials: 'same-origin' })
      .then(function (resp) {
        if (!resp.ok) throw new Error('世界地图数据加载失败（HTTP ' + resp.status + '）');
        return resp.json();
      })
      .then(function (geo) {
        echarts.registerMap('world', geo);
      })
      .catch(function (err) {
        window.__shWorldGeoPromise = null;
        throw err;
      });
    return window.__shWorldGeoPromise;
  }

  function loadChinaGeo(echarts) {
    if (echarts.getMap && echarts.getMap('china')) return Promise.resolve();
    if (window.__shChinaGeoPromise) return window.__shChinaGeoPromise;
    window.__shChinaGeoPromise = fetch(geoUrl, { credentials: 'same-origin' })
      .then(function (resp) {
        if (!resp.ok) throw new Error('地图数据加载失败（HTTP ' + resp.status + '）');
        return resp.json();
      })
      .then(function (geo) {
        echarts.registerMap('china', geo);
      })
      .catch(function (err) {
        window.__shChinaGeoPromise = null;
        throw err;
      });
    return window.__shChinaGeoPromise;
  }

  function buildQuery() {
    var params = new URLSearchParams();
    ['stage', 'type', 'segment', 'biz_segment', 'province', 'city', 'dept_id', 'owner_id'].forEach(function (k) {
      if (state[k]) params.set(k, state[k]);
    });
    if (state.mode === 'world') params.set('mode', 'world');
    if (state.country) params.set('country', state.country);
    return params.toString();
  }

  function syncUrl() {
    try {
      var qs = buildQuery();
      var next = location.pathname + (qs ? '?' + qs : '');
      history.replaceState({ sh: 1 }, '', next);
    } catch (e) {}
  }

  function fetchData() {
    var mine = ++seq;
    var qs = buildQuery();
    var url = apiUrl + (qs ? '?' + qs : '');
    if (statusEl) statusEl.textContent = '正在更新…';
    syncUrl();

    fetch(url, {
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'fetch' },
    })
      .then(function (resp) {
        if (resp.status === 401 || (resp.redirected && resp.url.indexOf('/login') >= 0)) {
          window.location.assign(resp.url || '/login');
          return null;
        }
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        return resp.json();
      })
      .then(function (data) {
        if (!data || mine !== seq) return;
        currentData = data;
        state = normalizeFilters(data.filters || state, state.mode);
        if (statusEl) statusEl.textContent = '';
        renderAll();
      })
      .catch(function (err) {
        if (mine !== seq) return;
        if (statusEl) statusEl.textContent = '加载失败：' + (err && err.message ? err.message : '网络异常');
      });
  }

  function syncFilterControls() {
    if (selStage) selStage.value = state.stage;
    if (selType) selType.value = state.type;
    if (selSegment) selSegment.value = state.segment;
    if (selBizSegment) selBizSegment.value = state.biz_segment;
    if (selDept) selDept.value = state.dept_id;
  }

  function renderSummary() {
    if (state.mode === 'world') {
      var ws = currentData.summary || {};
      setText('worldTotal', ws.total || 0);
      setText('worldCountries', ws.countries || 0);
      setText('worldRegions', ws.regions || 0);
      setText('worldUnlabeled', ws.unlabeled || 0);
      return;
    }
    var s = currentData.summary || {};
    setText('sumTotal', s.total || 0);
    setText('sumMapped', s.mapped || 0);
    setText('sumCovered', (s.covered_provinces || 0) + ' / ' + (s.total_provinces || 34));
    var blankCount = (s.blank_provinces || []).length;
    setText('sumBlankHint', '空白省份 ' + blankCount + ' 个');
    setText('sumUnfilled', s.unfilled || 0);
    setText('sumUnmatched', s.unmatched || 0);
    setText('sumActiveTitle', currentData.scope_label || '当前范围');
  }

  function setText(id, val) {
    var el = document.getElementById(id);
    if (el) el.textContent = String(val);
  }

  function setHidden(id, hidden) {
    var el = document.getElementById(id);
    if (el) el.hidden = !!hidden;
  }

  function renderDataStatus() {
    var box = document.getElementById('crmMapDataStatus');
    if (!box) return;
    var msg = (currentData.data_status && currentData.data_status.message) || '';
    box.hidden = !msg;
    var textEl = box.querySelector('.muted.small');
    if (textEl) textEl.textContent = msg;
  }

  function updateModeUI() {
    var world = state.mode === 'world';
    root.setAttribute('data-map-mode', state.mode);
    setHidden('domesticSummary', world);
    setHidden('worldSummary', !world);
    setHidden('mapBlankWrap', world);
    setHidden('ownerCard', world);
    setHidden('mapFilterSegmentWrap', world);
    var chinaHead = document.getElementById('chinaTableHead');
    var worldHead = document.getElementById('worldTableHead');
    if (chinaHead) chinaHead.hidden = world;
    if (worldHead) worldHead.hidden = !world;
    setText('mapChartTitle', world ? '世界客户分布（按国家气泡）' : '区域密度分布');
    setText('mapTableTitle', world ? '当前国家客户明细' : '当前区域客户明细');
    setText('areaPanelTitle', world ? '国家分布（点击查看地区）' : '省级覆盖排行（点击下钻）');
    setText('deptPanelTitle', world ? '国家内地区分布' : '下钻：部门分布');
    var btn = document.getElementById('mapModeBtn');
    if (btn) btn.textContent = world ? '切换到国内地图' : '切换到世界地图';
    var crumb = document.getElementById('crmMapCrumb');
    if (crumb && world) crumb.innerHTML = '';
  }

  function renderBreadcrumb() {
    var box = document.getElementById('crmMapCrumb');
    if (!box) return;
    var parts = [];
    var isAll = !state.province && !state.city;
    parts.push('<button type="button" class="map-crumb-btn' + (isAll ? ' on' : '') + '" data-crumb="all">全国</button>');
    if (state.province) {
      var label = state.province === '__unfilled__' ? '未填写地区' :
                  state.province === '__unmatched__' ? '未归类 / 海外' : state.province;
      parts.push('<span class="muted">/</span>');
      parts.push('<button type="button" class="map-crumb-btn' + (!state.city ? ' on' : '') + '" data-crumb="province">' + esc(label) + '</button>');
    }
    if (state.city) {
      parts.push('<span class="muted">/</span>');
      parts.push('<span class="map-crumb-btn on">' + esc(state.city) + '</span>');
    }
    if (state.dept_id) {
      var dHit = (currentData.departments || []).find(function (d) { return String(d.dept_id || '') === state.dept_id; }) ||
                 ((currentData.options && currentData.options.depts) || []).find(function (d) { return String(d.id || '') === state.dept_id; });
      var dName = dHit ? (dHit.dept_name || dHit.name) : state.dept_id;
      parts.push('<span class="badge">部门：' + esc(dName) + ' <button type="button" class="chip-x" data-clear="dept_id" title="清除部门">×</button></span>');
    }
    if (state.owner_id) {
      var oHit = (currentData.owners || []).find(function (o) { return String(o.owner_id || '') === state.owner_id; });
      if (oHit) parts.push('<span class="badge">负责人：' + esc(oHit.owner_name) + ' <button type="button" class="chip-x" data-clear="owner_id" title="清除负责人">×</button></span>');
    }
    box.innerHTML = parts.join('');
  }

  function renderBlankProvinces() {
    var box = document.getElementById('crmBlankProvinces');
    if (!box) return;
    var blanks = (currentData.summary && currentData.summary.blank_provinces) || [];
    if (!blanks.length) {
      box.innerHTML = '<span class="muted small">当前口径下全国 34 个省级行政区已全部覆盖</span>';
      return;
    }
    box.innerHTML = blanks.map(function (name) {
      return '<span class="tag">' + esc(name) + '</span>';
    }).join('');
  }

  function renderAreaList() {
    var titleEl = document.getElementById('areaPanelTitle');
    var listEl = document.getElementById('areaPanelBody');
    if (!listEl) return;

    if (state.province && state.province !== '__unfilled__' && state.province !== '__unmatched__') {
      if (titleEl) titleEl.textContent = state.province + ' · 城市分布';
      var cities = currentData.cities || [];
      if (!cities.length) {
        listEl.innerHTML = '<div class="muted small" style="padding:12px 0">该省份暂无城市级客户</div>';
        return;
      }
      var maxC = Math.max.apply(null, cities.map(function (c) { return c.value; }).concat([1]));
      listEl.innerHTML = cities.map(function (c) {
        var active = state.city === c.name ? ' is-on' : '';
        var pct = Math.max(4, Math.round((c.value / maxC) * 100));
        return '<button type="button" class="drill-row' + active + '" data-city="' + esc(c.name) + '">' +
          '<span class="dr-name">' + esc(c.name) + '</span>' +
          '<span class="dr-bar"><i style="width:' + pct + '%"></i></span>' +
          '<span class="dr-val num">' + c.value + '</span>' +
        '</button>';
      }).join('');
      return;
    }

    if (titleEl) titleEl.textContent = '省级覆盖排行（点击下钻）';
    var provs = (currentData.provinces || []).filter(function (p) { return p.value > 0; });
    if (!provs.length) {
      listEl.innerHTML = '<div class="muted small" style="padding:12px 0">当前筛选条件下暂无已定位省市的客户</div>';
      return;
    }
    var maxP = Math.max.apply(null, provs.map(function (p) { return p.value; }).concat([1]));
    listEl.innerHTML = provs.slice(0, 15).map(function (p) {
      var active = state.province === p.name ? ' is-on' : '';
      var pct = Math.max(4, Math.round((p.value / maxP) * 100));
      return '<button type="button" class="drill-row' + active + '" data-province="' + esc(p.name) + '">' +
        '<span class="dr-name">' + esc(p.name) + '</span>' +
        '<span class="dr-bar"><i style="width:' + pct + '%"></i></span>' +
        '<span class="dr-val num">' + p.value + '</span>' +
      '</button>';
    }).join('');
  }

  function renderDeptList() {
    var el = document.getElementById('deptPanelBody');
    if (!el) return;
    var rows = currentData.departments || [];
    if (!rows.length) {
      el.innerHTML = '<div class="muted small" style="padding:10px 0">暂无部门分布数据</div>';
      return;
    }
    var maxV = Math.max.apply(null, rows.map(function (r) { return r.count; }).concat([1]));
    el.innerHTML = rows.map(function (r) {
      var did = r.dept_id ? String(r.dept_id) : '';
      var active = did && state.dept_id === did ? ' is-on' : '';
      var clickable = did ? ' data-dept="' + esc(did) + '"' : ' disabled';
      var pct = Math.max(4, Math.round((r.count / maxV) * 100));
      return '<button type="button" class="drill-row' + active + '"' + clickable + '>' +
        '<span class="dr-name">' + esc(r.dept_name) + '</span>' +
        '<span class="dr-bar"><i style="width:' + pct + '%"></i></span>' +
        '<span class="dr-val num">' + r.count + ' <small class="muted">(' + r.pct + '%)</small></span>' +
      '</button>';
    }).join('');
  }

  function renderOwnerList() {
    var el = document.getElementById('ownerPanelBody');
    if (!el) return;
    var rows = currentData.owners || [];
    if (!rows.length) {
      el.innerHTML = '<div class="muted small" style="padding:10px 0">暂无主负责人分布数据</div>';
      return;
    }
    var maxV = Math.max.apply(null, rows.map(function (r) { return r.count; }).concat([1]));
    el.innerHTML = rows.slice(0, 15).map(function (r) {
      var oid = r.owner_id ? String(r.owner_id) : '';
      var active = oid && state.owner_id === oid ? ' is-on' : '';
      var clickable = oid ? ' data-owner="' + esc(oid) + '"' : ' disabled';
      var pct = Math.max(4, Math.round((r.count / maxV) * 100));
      return '<button type="button" class="drill-row' + active + '"' + clickable + '>' +
        '<span class="dr-name">' + esc(r.owner_name) + ' <small class="muted">' + esc(r.dept_name) + '</small></span>' +
        '<span class="dr-bar"><i style="width:' + pct + '%"></i></span>' +
        '<span class="dr-val num">' + r.count + ' <small class="muted">(' + r.pct + '%)</small></span>' +
      '</button>';
    }).join('');
  }

  function renderCustomersTable() {
    var tbody = document.getElementById('crmMapCustomerRows');
    var countEl = document.getElementById('crmMapCustomerCount');
    if (!tbody) return;
    var list = currentData.customers || [];
    var total = currentData.customers_total || 0;
    if (countEl) {
      countEl.textContent = total > list.length
        ? ('共 ' + total + ' 家，当前展示前 ' + list.length + ' 家')
        : ('共 ' + total + ' 家');
    }
    if (!list.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="empty"><p>当前区域/筛选条件下没有客户</p></td></tr>';
      return;
    }
    tbody.innerHTML = list.map(function (c) {
      var geoText = c.matched
        ? (esc(c.province) + (c.city && c.city !== c.province ? ' · ' + esc(c.city) : ''))
        : '<span class="muted">未定位</span>';
      return '<tr>' +
        '<td class="mono nowrap">' + esc(c.customer_no) + '</td>' +
        '<td><b><a href="' + esc(c.detail_url) + '">' + esc(c.name) + '</a></b></td>' +
        '<td class="nowrap"><span class="badge">' + esc(c.stage) + '</span></td>' +
        '<td>' + (c.region ? esc(c.region) : '<span class="muted">—</span>') + '</td>' +
        '<td>' + geoText + '</td>' +
        '<td class="nowrap">' + esc(c.dept_name) + '</td>' +
        '<td class="nowrap">' + esc(c.owner_name) + '</td>' +
        '<td class="right nowrap"><a href="' + esc(c.detail_url) + '">查看</a></td>' +
      '</tr>';
    }).join('');
  }

  function renderWorldMap() {
    if (!chart || !window.echarts) return;
    var countries = currentData.countries || [];
    // 世界模式不使用颜色浓度：底图统一浅色，仅按经纬度显示国家级气泡。
    var bubbles = countries.filter(function (c) {
      return c.has_map && c.lat != null && c.lon != null && c.count > 0;
    }).map(function (c) {
      var selected = state.country === c.name;
      return {
        name: c.name,
        countryKey: c.name,
        value: [Number(c.lon), Number(c.lat), Number(c.count)],
        size: Math.min(44, Math.max(16, 12 + Math.sqrt(c.count) * 5)),
        selected: selected,
        itemStyle: {
          color: selected ? '#A9823F' : '#1C3358',
          borderColor: '#FFFFFF',
          borderWidth: 1.5,
          shadowBlur: selected ? 14 : 6,
          shadowColor: selected ? 'rgba(169,130,63,.55)' : 'rgba(28,51,88,.35)',
        },
        label: {
          show: true,
          position: 'inside',
          formatter: String(c.count),
          color: '#FFFFFF',
          fontSize: 11,
          fontWeight: 'bold',
        },
      };
    });
    var selectedInfo = countries.find(function (c) { return c.name === state.country; });
    var sub = selectedInfo
      ? ('已选：' + selectedInfo.name + ' · ' + selectedInfo.count + ' 家' +
         (selectedInfo.has_map ? '，点击气泡/右侧国家可切换' : '（无地图坐标，无法画气泡）'))
      : ((currentData.data_status && currentData.data_status.message) ||
         '气泡大小代表客户数；点击气泡查看该国客户所在地区与明细');
    chart.setOption({
      tooltip: {
        trigger: 'item',
        backgroundColor: '#FFFFFF',
        borderColor: '#E7DFD1',
        borderWidth: 1,
        textStyle: { color: '#0F1E36', fontSize: 13 },
        formatter: function (params) {
          var d = params.data || {};
          if (!d.countryKey) return '';
          return '<b>' + esc(d.name) + '</b>：<b>' + d.value[2] + '</b> 家' +
            (d.selected ? '<br><span style="color:#A9823F">已选中（再点可取消）</span>' : '');
        },
      },
      title: {
        text: '世界客户分布 · 气泡大小代表客户数',
        subtext: sub,
        left: 16,
        top: 12,
        textStyle: { color: '#0F1E36', fontSize: 16, fontWeight: 'bold' },
        subtextStyle: { color: '#4C5A72', fontSize: 12 },
      },
      geo: {
        map: 'world',
        roam: true,
        zoom: 1.2,
        scaleLimit: { min: 1, max: 8 },
        label: { show: false },
        itemStyle: { areaColor: '#F3EEE3', borderColor: '#FFFFFF', borderWidth: 0.6 },
        emphasis: { label: { show: false } },
      },
      series: [{
        name: '海外客户（按国家）',
        type: 'scatter',
        coordinateSystem: 'geo',
        zlevel: 2,
        symbol: 'circle',
        symbolSize: function (val, params) {
          var d = (params && params.data) || {};
          return d.size || 16;
        },
        data: bubbles,
        emphasis: { scale: 1.25 },
      }],
    }, true);
    if (statusEl) statusEl.textContent = '';
  }

  function renderWorldCountryList() {
    var el = document.getElementById('areaPanelBody');
    if (!el) return;
    var rows = currentData.countries || [];
    if (!rows.length) {
      el.innerHTML = '<div class="muted small" style="padding:12px 0">当前筛选条件下暂无海外客户</div>';
      return;
    }
    var maxV = Math.max.apply(null, rows.map(function (r) { return r.count; }).concat([1]));
    el.innerHTML = rows.map(function (r) {
      var active = state.country === r.name ? ' is-on' : '';
      var pct = Math.max(4, Math.round((r.count / maxV) * 100));
      var noBubble = r.has_map ? '' : ' <small class="muted">（无气泡）</small>';
      return '<button type="button" class="drill-row' + active + '" data-country="' + esc(r.name) + '">' +
        '<span class="dr-name">' + esc(r.name) + noBubble + '</span>' +
        '<span class="dr-bar"><i style="width:' + pct + '%"></i></span>' +
        '<span class="dr-val num">' + r.count + '</span>' +
      '</button>';
    }).join('');
  }

  function renderWorldRegions() {
    var el = document.getElementById('deptPanelBody');
    if (!el) return;
    var selected = currentData.selected_country || '';
    setText('deptPanelTitle', '国家内地区分布' + (selected ? ' · ' + selected : ''));
    if (!selected) {
      el.innerHTML = '<div class="muted small" style="padding:12px 0;line-height:1.8">点击地图上的国家气泡，或点击右侧「国家分布」中的国家，查看该国客户所在地区与城市。</div>';
      return;
    }
    var rows = currentData.regions || [];
    if (!rows.length) {
      el.innerHTML = '<div class="muted small" style="padding:12px 0">该国家在当前筛选条件下没有客户</div>';
      return;
    }
    var maxV = Math.max.apply(null, rows.map(function (r) { return r.count; }).concat([1]));
    el.innerHTML = rows.map(function (r) {
      var pct = Math.max(4, Math.round((r.count / maxV) * 100));
      return '<div class="drill-row" style="cursor:default">' +
        '<span class="dr-name" title="' + esc(r.name) + '">' + esc(r.name) + '</span>' +
        '<span class="dr-bar"><i style="width:' + pct + '%"></i></span>' +
        '<span class="dr-val num">' + r.count + ' <small class="muted">家</small></span>' +
      '</div>';
    }).join('');
  }

  function renderWorldCustomers() {
    var tbody = document.getElementById('crmMapCustomerRows');
    var countEl = document.getElementById('crmMapCustomerCount');
    if (!tbody) return;
    var selected = currentData.selected_country || '';
    if (!selected) {
      if (countEl) countEl.textContent = '请点击国家气泡';
      tbody.innerHTML = '<tr><td colspan="8" class="empty"><p>请点击地图上的国家气泡，或点击右侧国家分布查看该国的地区与客户</p></td></tr>';
      return;
    }
    var list = currentData.customers || [];
    var total = currentData.customers_total || 0;
    if (countEl) {
      countEl.textContent = total > list.length
        ? ('共 ' + total + ' 家，当前展示前 ' + list.length + ' 家')
        : ('共 ' + total + ' 家');
    }
    if (!list.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="empty"><p>该国家在当前筛选条件下没有客户</p></td></tr>';
      return;
    }
    tbody.innerHTML = list.map(function (c) {
      return '<tr>' +
        '<td class="mono nowrap">' + esc(c.customer_no) + '</td>' +
        '<td><b><a href="' + esc(c.detail_url) + '">' + esc(c.name) + '</a></b></td>' +
        '<td class="nowrap"><span class="badge">' + esc(c.stage) + '</span></td>' +
        '<td class="nowrap">' + esc(c.country) + '</td>' +
        '<td>' + (c.region ? esc(c.region) : '<span class="muted">未填写地区</span>') + '</td>' +
        '<td class="nowrap">' + esc(c.dept_name) + '</td>' +
        '<td class="nowrap">' + esc(c.owner_name) + '</td>' +
        '<td class="right nowrap"><a href="' + esc(c.detail_url) + '">查看</a></td>' +
      '</tr>';
    }).join('');
  }

  function renderWorldAll() {
    updateModeUI();
    syncFilterControls();
    renderSummary();
    renderDataStatus();
    renderWorldCountryList();
    renderWorldRegions();
    renderWorldCustomers();
    renderWorldMap();
  }

  function renderMap() {
    if (!chart || !window.echarts) return;
    var provinces = currentData.provinces || [];
    var maxVal = Math.max.apply(null, provinces.map(function (p) { return p.value; }).concat([1]));
    var seriesData = provinces.map(function (p) {
      return {
        name: p.name,
        value: p.value,
        cities_count: p.cities_count,
        stages: p.stages || {},
        selected: state.province === p.name,
      };
    });

    chart.setOption({
      tooltip: {
        trigger: 'item',
        backgroundColor: '#FFFFFF',
        borderColor: '#E7DFD1',
        borderWidth: 1,
        textStyle: { color: '#0F1E36', fontSize: 13 },
        formatter: function (params) {
          var d = params.data || {};
          var val = typeof d.value === 'number' ? d.value : 0;
          var lines = ['<b>' + esc(params.name) + '</b>：<b>' + val + '</b> 家'];
          if (d.cities_count) lines.push('覆盖城市：' + d.cities_count + ' 个');
          var stages = d.stages || {};
          var stageParts = Object.keys(stages).map(function (k) {
            return esc(k) + ' ' + stages[k];
          });
          if (stageParts.length) lines.push('<span style="color:#4C5A72">' + stageParts.join(' · ') + '</span>');
          if (!val) lines.push('<span style="color:#66748C">空白市场（点击可查看）</span>');
          return lines.join('<br>');
        },
      },
      visualMap: {
        min: 0,
        max: maxVal,
        left: 16,
        bottom: 16,
        text: ['高密度', '空白 (0)'],
        calculable: false,
        inRange: {
          color: ['#F3EEE3', '#C9D3E2', '#5C82B8', '#1C3358'],
        },
        textStyle: { color: '#4C5A72', fontSize: 12 },
      },
      series: [{
        name: '客户分布',
        type: 'map',
        map: 'china',
        roam: true,
        scaleLimit: { min: 1, max: 5 },
        selectedMode: 'single',
        label: {
          show: false,
          color: '#0F1E36',
          fontSize: 11,
        },
        emphasis: {
          label: { show: true, color: '#0F1E36', fontWeight: 'bold' },
          itemStyle: { areaColor: '#D8B478', borderColor: '#A9823F', borderWidth: 1.2 },
        },
        select: {
          label: { show: true, color: '#0F1E36', fontWeight: 'bold' },
          itemStyle: { areaColor: '#D8B478', borderColor: '#A9823F', borderWidth: 1.5 },
        },
        itemStyle: {
          borderColor: '#FFFFFF',
          borderWidth: 0.9,
          areaColor: '#F3EEE3',
        },
        data: seriesData,
      }],
    }, true);
  }

  function renderAll() {
    if (state.mode === 'world') {
      renderWorldAll();
      return;
    }
    updateModeUI();
    syncFilterControls();
    renderSummary();
    renderDataStatus();
    renderBreadcrumb();
    renderBlankProvinces();
    renderAreaList();
    renderDeptList();
    renderOwnerList();
    renderCustomersTable();
    renderMap();
  }

  function initChart() {
    if (!chartDom) return;
    var geoLoader = state.mode === 'world'
      ? function (ec) { return loadWorldGeo(ec); }
      : function (ec) { return loadChinaGeo(ec).then(function () { return ec; }); };
    loadEcharts()
      .then(function (echarts) {
        return geoLoader(echarts);
      })
      .then(function (echarts) {
        if (!document.body.contains(chartDom)) return;
        var prev = echarts.getInstanceByDom(chartDom);
        if (prev) prev.dispose();
        chart = echarts.init(chartDom);
        chart.on('click', function (params) {
          if (state.mode === 'world') {
            var d = params && params.data;
            if (!d || !d.countryKey) return;
            state.country = state.country === d.countryKey ? '' : d.countryKey;
            state.owner_id = '';
            fetchData();
            return;
          }
          if (!params || !params.name) return;
          if (state.province === params.name) {
            state.province = '';
            state.city = '';
          } else {
            state.province = params.name;
            state.city = '';
          }
          state.owner_id = '';
          fetchData();
        });
        if (state.mode === 'world') renderWorldMap(); else renderMap();

        var onResize = function () {
          if (!document.body.contains(chartDom)) {
            window.removeEventListener('resize', onResize);
            if (chart) { chart.dispose(); chart = null; }
            return;
          }
          if (chart) chart.resize();
        };
        window.addEventListener('resize', onResize);
      })
      .catch(function (err) {
        if (chartDom) {
          chartDom.innerHTML = '<div class="empty"><p>地图组件未能加载</p><span>' +
            esc(err && err.message ? err.message : '请刷新重试') + '</span></div>';
        }
      });
  }

  // 事件绑定：筛选下拉 + 下钻列表 + 面包屑
  if (selStage) selStage.addEventListener('change', function () {
    state.stage = selStage.value;
    fetchData();
  });
  if (selType) selType.addEventListener('change', function () {
    state.type = selType.value;
    fetchData();
  });
  if (selSegment) selSegment.addEventListener('change', function () {
    state.segment = selSegment.value;
    fetchData();
  });
  if (selBizSegment) selBizSegment.addEventListener('change', function () {
    state.biz_segment = selBizSegment.value;
    fetchData();
  });
  if (selDept) selDept.addEventListener('change', function () {
    state.dept_id = selDept.value;
    state.owner_id = '';
    fetchData();
  });
  if (resetBtn) resetBtn.addEventListener('click', function () {
    // 复审 P1-5：重置保留当前地图模式（mode 不清）
    var keepMode = state.mode;
    state = { stage: '', type: '', segment: '', biz_segment: '', province: '', city: '', dept_id: '', owner_id: '', country: '', mode: keepMode };
    fetchData();
  });

  var modeBtn = document.getElementById('mapModeBtn');
  if (modeBtn) {
    // 复审 P1-5：模式切换监听只绑定一次（此前写在 chart.on('click') 回调内，
    // 必须先点省份才生效且每点一次地图重复绑定一个监听）
    modeBtn.addEventListener('click', function () {
      state.mode = state.mode === 'world' ? 'china' : 'world';
      state.country = '';
      state.province = '';
      state.city = '';
      state.owner_id = '';
      updateModeUI();
      var echarts = window.echarts;
      if (echarts && chart) {
        (state.mode === 'world' ? loadWorldGeo(echarts) : loadChinaGeo(echarts))
          .then(function () { fetchData(); })
          .catch(function (err) {
            if (statusEl) statusEl.textContent = '地图数据加载失败：' + (err && err.message ? err.message : '');
          });
      } else {
        fetchData();
      }
    });
    updateModeUI();
  }

  root.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest && e.target.closest('[data-province],[data-city],[data-dept],[data-owner],[data-crumb],[data-clear],[data-zone-pick],[data-country]');
    if (!btn) return;
    if (btn.hasAttribute('data-country')) {
      var country = btn.getAttribute('data-country');
      state.country = state.country === country ? '' : country;
      state.owner_id = '';
      fetchData();
      return;
    }
    if (btn.hasAttribute('data-clear')) {
      e.preventDefault();
      var key = btn.getAttribute('data-clear');
      state[key] = '';
      if (key === 'dept_id') state.owner_id = '';
      fetchData();
      return;
    }
    if (btn.hasAttribute('data-crumb')) {
      var crumb = btn.getAttribute('data-crumb');
      if (crumb === 'all') {
        state.province = '';
        state.city = '';
        state.owner_id = '';
      } else if (crumb === 'province') {
        state.city = '';
        state.owner_id = '';
      }
      fetchData();
      return;
    }
    if (btn.hasAttribute('data-zone-pick')) {
      var z = btn.getAttribute('data-zone-pick');
      state.province = (state.province === z) ? '' : z;
      state.city = '';
      state.owner_id = '';
      fetchData();
      return;
    }
    if (btn.hasAttribute('data-province')) {
      var p = btn.getAttribute('data-province');
      state.province = (state.province === p) ? '' : p;
      state.city = '';
      state.owner_id = '';
      fetchData();
      return;
    }
    if (btn.hasAttribute('data-city')) {
      var c = btn.getAttribute('data-city');
      state.city = (state.city === c) ? '' : c;
      state.owner_id = '';
      fetchData();
      return;
    }
    if (btn.hasAttribute('data-dept')) {
      var d = btn.getAttribute('data-dept');
      state.dept_id = (state.dept_id === d) ? '' : d;
      state.owner_id = '';
      fetchData();
      return;
    }
    if (btn.hasAttribute('data-owner')) {
      var o = btn.getAttribute('data-owner');
      state.owner_id = (state.owner_id === o) ? '' : o;
      fetchData();
    }
  });

  renderAll();
  initChart();
})();
