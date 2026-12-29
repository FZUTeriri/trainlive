/*!
 * trainlive · 实时增量轮询
 *
 * 契约 §4：详情页与硬件页每 **2 s** 轮询 `GET /api/v1/runs/{id}/incremental?since_seq=N`，
 * 只更新变化部分 —— 不整页刷新、不重画闪烁：
 *   1. 曲线：TLMetricStore 只追加新点 → TLChart.setOption(merge) 更新；
 *   2. 事件 / 产物：命中新记录时才 htmx.ajax 拉片段（局部替换）；
 *   3. 头部数字/进度条：直接改 textContent / style。
 * 另外：页面隐藏时降频到 30 s；失败指数退避到 30 s，并在页面上标注"实时连接不稳定"。
 */
(function () {
  'use strict';

  var POLL_MS = 2000;
  var HIDDEN_MS = 30000;
  var MAX_BACKOFF_MS = 30000;
  var FETCH_TIMEOUT_MS = 8000;

  var stores = Object.create(null);
  var timers = Object.create(null);
  var backoff = Object.create(null);
  var hwMetric = 'util_pct';

  function readJson(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    try {
      return JSON.parse(el.textContent);
    } catch (err) {
      return null;
    }
  }

  function fetchJson(url) {
    var controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    var timer = controller ? setTimeout(function () { controller.abort(); }, FETCH_TIMEOUT_MS) : null;
    return fetch(url, {
      headers: { Accept: 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      signal: controller ? controller.signal : undefined
    }).then(function (res) {
      if (timer) clearTimeout(timer);
      return res.json().then(function (body) {
        return { ok: res.ok, status: res.status, body: body };
      });
    }).catch(function (err) {
      if (timer) clearTimeout(timer);
      throw err;
    });
  }

  function setFlag(ok, text) {
    var flag = document.querySelector('[data-tl-live-flag]');
    if (!flag) return;
    flag.classList.toggle('live-bad', !ok);
    var dot = flag.querySelector('.dot-sm');
    if (dot) dot.className = 'dot-sm ' + (ok ? 'hl-green' : 'hl-red');
    if (text) flag.title = text;
    var label = flag.querySelector('.live-text');
    if (label) label.textContent = ok ? '实时' : '实时连接不稳定';
  }

  function setText(selector, text) {
    var el = document.querySelector(selector);
    if (el) el.textContent = text;
  }

  function fmtNum(value, digits) {
    if (value === null || value === undefined || !isFinite(value)) return '—';
    var abs = Math.abs(value);
    if (abs === 0) return '0';
    if (abs >= 1000000) return Math.round(value).toLocaleString('en-US');
    if (abs >= 1000) return value.toFixed(1);
    if (abs < 0.001) return value.toExponential(2);
    return value.toFixed(digits === undefined ? 4 : digits);
  }

  function fmtDuration(seconds) {
    if (seconds === null || seconds === undefined || !isFinite(seconds)) return '—';
    var total = Math.max(0, Math.round(seconds));
    var days = Math.floor(total / 86400);
    var hours = Math.floor((total % 86400) / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    if (days) return days + 'd ' + hours + 'h ' + minutes + 'm';
    if (hours) return hours + 'h ' + minutes + 'm';
    if (minutes) return minutes + 'm ' + (total % 60) + 's';
    return (total % 60) + 's';
  }

  function htmxRefresh(url, target) {
    if (!window.htmx || !document.querySelector(target)) return;
    window.htmx.ajax('GET', url, { target: target, swap: 'innerHTML' });
  }

  /** 用增量里的 latest 逐卡数据就地更新矩阵（同 step 覆盖，不重排 DOM）。 */
  function updateMatrix(latest) {
    if (!latest || !latest.nodes) return;
    latest.nodes.forEach(function (node) {
      node.cards.forEach(function (card) {
        var cell = document.querySelector('.cardcell[data-card-id="' + card.card_id + '"]');
        if (!cell) return;
        var util = cell.querySelector('.cc-util');
        if (util) util.textContent = card.util_pct === null || card.util_pct === undefined ? '—' : Math.round(card.util_pct) + '%';
        cell.classList.remove('cc-good', 'cc-mid', 'cc-low', 'cc-warn', 'cc-bad', 'cc-none');
        cell.classList.add(card.cell_class || 'cc-none');
      });
    });
  }

  function applyRunPayload(host, payload, store) {
    var metrics = (payload.metrics || []).flatMap(function (item) {
      if (!item.series) return [item];
      return item.series.flatMap(function (series) {
        return series.points.map(function (point) {
          return {stream: item.stream, metric: series.metric, step: point[0], value: point[1], ts_ms: point[2]};
        });
      });
    });
    if (metrics.length >= 2000 && payload.metrics_seq_max != null) {
      payload.next_seq = payload.metrics_seq_max;
    }
    payload.metrics = metrics;
    var result = store.ingest(payload);
    host.dispatchEvent(new CustomEvent('tl:metrics', {detail: {store: store, touched: result.touched}}));

    if (result.added || result.replaced) {
      document.querySelectorAll('.chart[data-tl-chart]').forEach(function (el) {
        var wanted = (el.getAttribute('data-tl-series') || '').split(',').map(function (s) { return s.trim(); });
        var records = (payload.metrics || []).filter(function (r) {
          return wanted.indexOf(r.metric) >= 0;
        });
        if (records.length) window.TLChart.append(el.id, records);
      });
    }

    var run = payload.run || {};
    if (run.status) {
      var pill = document.querySelector('[data-tl-status]');
      if (pill) {
        pill.textContent = run.status_label || run.status;
        pill.className = 'pill ' + (run.status_class || 'st-unknown');
      }
    }
    if (run.last_step !== null && run.last_step !== undefined) {
      setText('[data-tl-last-step]', Number(run.last_step).toLocaleString('en-US'));
    }
    if (run.total_steps !== null && run.total_steps !== undefined) {
      setText('[data-tl-total-steps]', Number(run.total_steps).toLocaleString('en-US'));
    }
    var bar = document.querySelector('[data-tl-progressbar] i');
    if (bar && run.last_step && run.total_steps) {
      bar.style.width = Math.max(0, Math.min(100, (100 * run.last_step) / run.total_steps)).toFixed(1) + '%';
    }
    var lossValue = store.lastValue('train/loss');
    if (lossValue !== null) setText('[data-tl-kpi="loss"]', fmtNum(lossValue, 4));
    var lrValue = store.lastValue('train/lr');
    if (lrValue !== null) setText('[data-tl-kpi="lr"]', fmtNum(lrValue, 4));

    // val/loss：KPI 随轮询更新；首个 val 点到达时清掉图下的"未启用验证"说明
    var valValue = store.lastValue('val/loss');
    if (valValue !== null && valValue !== undefined) {
      setText('[data-tl-kpi="val"]', fmtNum(valValue, 4));
      var valNote = document.querySelector('[data-tl-val-note]');
      if (valNote) valNote.remove();
    }

    if (payload.events && payload.events.length) {
      htmxRefresh(host.getAttribute('data-events-url'), '#tl-events');
    }
    if (payload.assets && payload.assets.length) {
      htmxRefresh(host.getAttribute('data-assets-url'), '#tl-assets');
    }
    if (payload.hw_latest) updateMatrix(payload.hw_latest);
  }

  function scheduleTick(name, tick, immediate) {
    if (timers[name]) clearTimeout(timers[name]);
    var delay = immediate ? 0 : (document.hidden ? HIDDEN_MS : POLL_MS + backoff[name]);
    timers[name] = setTimeout(tick, delay);
  }

  function makeTick(name, host, doTick) {
    return function tick() {
      doTick().then(function () {
        backoff[name] = 0;
        setFlag(true, '每 2 s 增量轮询（页面隐藏时 30 s）');
      }).catch(function () {
        backoff[name] = Math.min(MAX_BACKOFF_MS, backoff[name] ? backoff[name] * 2 : 1000);
        setFlag(false, '实时轮询失败，正在退避重试（最长 30 s）。曲线仍显示最后一次成功的数据。');
      }).then(function () {
        scheduleTick(name, tick, false);
      });
    };
  }

  /**
   * loss 图的序列构成（train 与 val 同图）。
   *
   * 注意 `label` 是**图例名**；`valueLabel: true` 才是"把数值标在点旁"。
   * EMA 用 `smooth: 0.25` 声明成派生序列：由 charts.js 从源 metric 算出平滑线，
   * 增量轮询时随源数据整体重算，因此曲线不会因分页/补点而漂移。
   * `key` 必须显式给：同一个 metric 要画两条线，不能共用 series id。
   */
  var LOSS_SERIES = [
    { metric: 'train/loss', label: 'train loss（逐 step）', color: '#9ec5fe', width: 1.2 },
    { metric: 'train/loss', key: 'train/loss#ema0.25', smooth: 0.25, label: 'train loss（EMA 0.25）', color: '#1f6feb', width: 2.4 },
    { metric: 'val/loss', label: 'val loss', color: '#dc2626', showSymbol: true, dashed: false, width: 1.8, symbolSize: 6, valueLabel: true }
  ];

  function startRunLive() {
    var host = document.querySelector('[data-tl-live="run"]');
    if (!host) return;
    var runId = host.getAttribute('data-run-id');
    var init = readJson('tl-metrics-init');
    var store = new window.TLMetricStore.MetricStore({ sinceSeq: Number(host.getAttribute('data-since-seq') || 0) });
    if (init) store.loadInitial(init.metrics || init);
    stores[runId] = store;

    host.setAttribute('data-events-url', (host.getAttribute('data-frag-base') || document.body.getAttribute('data-frag-base')) + '/runs/' + runId + '/events?limit=200');
    host.setAttribute('data-assets-url', (document.body.getAttribute('data-frag-base') || '/fragments') + '/runs/' + runId + '/assets');

    var primary = host.getAttribute('data-incremental-url');
    var fallback = host.getAttribute('data-incremental-fallback');
    var module = window.TLMetricStore;

    // 首屏初始化三张图（只 init 一次；之后一律 append）
    // loss 图把 train/loss 与 val/loss 合在一起：原始值 + EMA 平均值 + 验证点。
    // 无 val 数据时不建 val 系列（不画 0/空线），图下由模板给"未启用验证"说明。
    ['tl-chart-loss', 'tl-chart-lr', 'tl-chart-grad'].forEach(function (elId) {
      var el = document.getElementById(elId);
      if (!el) return;
      var wanted = (el.getAttribute('data-tl-series') || '').split(',').map(function (s) { return s.trim(); });
      var series = [];
      if (elId === 'tl-chart-loss') {
        LOSS_SERIES.forEach(function (item) {
          var stream = item.metric.indexOf('val/') === 0 ? 'val' : 'train';
          if (!store.has(item.metric, stream)) return; // val 无数据 ⇒ 不创建系列
          var spec = {};
          Object.keys(item).forEach(function (k) { spec[k] = item[k]; });
          spec.points = store.get(item.metric, stream).points;
          series.push(spec);
        });
      } else {
        wanted.forEach(function (metric) {
          var stream = metric.indexOf('val/') === 0 ? 'val' : 'train';
          if (!store.has(metric, stream)) return; // val 无数据 ⇒ 不创建系列（不画 0/空线）
          series.push({ metric: metric, label: metric, points: store.get(metric, stream).points });
        });
      }
      // 无数据时给一张空图（坐标轴仍在，占位文案由模板渲染），不画空线
      window.TLChart.mount(elId, { series: series, maxPoints: 4000, name: elId });
    });

    var doTick = function () {
      var url = module.incrementalUrl(primary, runId, store.lastSeq, 2000);
      return fetchJson(url).then(function (res) {
        if (!res.ok && (res.status === 404 || res.status === 405) && fallback) {
          return fetchJson(module.incrementalUrl(fallback, runId, store.lastSeq, 2000)).then(function (fb) {
            if (!fb.ok) throw new Error('incremental ' + fb.status);
            applyRunPayload(host, fb.body, store);
            return true;
          });
        }
        if (!res.ok) throw new Error('incremental ' + res.status);
        applyRunPayload(host, res.body, store);
        return true;
      });
    };
    var tick = makeTick('run', host, doTick);
    activeTicks.run = tick;
    scheduleTick('run', tick, true);
  }

  function startHwLive() {
    var host = document.querySelector('[data-tl-live="hw"]');
    if (!host) return;
    var runId = host.getAttribute('data-run-id');
    if (!runId) return;
    var init = readJson('tl-hw-series-init');
    var primary = host.getAttribute('data-incremental-url');
    var fallback = host.getAttribute('data-incremental-fallback');
    var module = window.TLMetricStore;

    if (init) window.TLChart.mountHw('tl-chart-hw', init, hwMetric);
    document.querySelectorAll('[data-tl-hw-metric]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        hwMetric = btn.getAttribute('data-tl-hw-metric');
        var fresh = readJson('tl-hw-series-init');
        if (fresh) window.TLChart.mountHw('tl-chart-hw', fresh, hwMetric);
        document.querySelectorAll('[data-tl-hw-metric]').forEach(function (other) {
          other.className = other === btn ? 'btn btn-xs' : 'btn btn-xs btn-ghost';
        });
      });
    });

    var doTick = function () {
      var url = module.incrementalUrl(primary, runId, Number(host.getAttribute('data-since-seq') || 0), 200);
      return fetchJson(host.getAttribute('data-incremental-fallback') ? url : url).then(function (res) {
        var run = function (body) {
          if (body && body.hw_latest && body.hw_latest.nodes && body.hw_latest.nodes.length) {
            window.TLChart.appendHwSample('tl-chart-hw', body.hw_latest.nodes[0], hwMetric);
          }
          if (body && body.next_seq !== undefined) host.setAttribute('data-since-seq', body.next_seq);
        };
        if (!res.ok && (res.status === 404 || res.status === 405) && fallback) {
          return fetchJson(module.incrementalUrl(fallback, runId, Number(host.getAttribute('data-since-seq') || 0), 200)).then(function (fb) {
            if (!fb.ok) throw new Error('incremental ' + fb.status);
            run(fb.body);
          });
        }
        if (!res.ok) throw new Error('incremental ' + res.status);
        run(res.body);
      });
    };
    var tick = makeTick('hw', host, doTick);
    activeTicks.hw = tick;
    scheduleTick('hw', tick, true);
  }

  function onVisibleChange() {
    if (!document.hidden) {
      Object.keys(timers).forEach(function (name) { if (timers[name]) clearTimeout(timers[name]); });
      // 回到前台立即刷新一次
      Object.keys(activeTicks).forEach(function (name) { scheduleTick(name, activeTicks[name], true); });
    }
  }

  var activeTicks = Object.create(null);

  function boot() {
    startRunLive();
    startHwLive();
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) {
        Object.keys(timers).forEach(function (name) { if (timers[name]) clearTimeout(timers[name]); });
      } else {
        onVisibleChange();
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

  window.TLLive = { stores: stores, fmtDuration: fmtDuration, fmtNum: fmtNum };
})();
