/*!
 * trainlive · ECharts 封装
 *
 * 设计要点（对应用户诉求"简单、直接、一眼看懂"与契约 §5.4）：
 *   - 一次 init，多次 setOption 合并更新 ⇒ 增量轮询**不重画、不闪烁**；
 *   - `connectNulls:false`：缺口处曲线**断开**，绝不插值；
 *   - val 缺失时不创建任何 val 系列（不画 0 线、不画空线）；
 *   - 三张图用 `echarts.connect` 联动缩放，共享同一 step 轴；
 *   - 工具箱的 `dataZoom` 提供**框选缩放**；`yAxis.type` 可切 log（存在非正值时拒绝切换并说明原因）；
 *   - 单图超过 4000 点时拒绝渲染并提示缩小范围（docs/02 §5.4）。
 */
(function (root) {
  'use strict';

  var TL = (root.TLChart = root.TLChart || {});
  var registry = Object.create(null);
  var group = 'tl-charts-' + Math.random().toString(36).slice(2, 8);
  var connected = false;

  var COLORS = ['#1f6feb', '#d97706', '#17a34a', '#9333ea', '#0891b2', '#dc2626', '#65a30d', '#db2777'];

  function fmtAxis(value) {
    if (value === null || value === undefined) return '';
    var abs = Math.abs(value);
    if (abs === 0) return '0';
    if (abs >= 1000) return String(Math.round(value));
    if (abs < 0.001) return value.toExponential(1);
    if (abs < 1) return value.toFixed(3);
    return value.toFixed(2).replace(/\.?0+$/, '');
  }

  function toPoints(points) {
    // [x, value] 保留 null ⇒ ECharts 断线（不插值）
    return (points || []).map(function (p) {
      return [p[0], (p[1] === undefined ? null : p[1])];
    });
  }

  function allPositive(data) {
    var seen = false;
    for (var i = 0; i < data.length; i += 1) {
      var value = data[i][1];
      if (value === null || value === undefined) continue;
      seen = true;
      if (!(value > 0)) return false;
    }
    return seen;
  }

  function maxPoints(data) {
    return data.length;
  }

  function buildOption(spec) {
    var timeAxis = !!spec.timeAxis;
    var logOn = !!spec.log && spec.logAllowed;
    var series = (spec.series || []).map(function (item, index) {
      var data = toPoints(item.points);
      return {
        id: item.metric,
        name: item.label || item.metric,
        type: 'line',
        showSymbol: item.showSymbol === true,
        symbol: 'circle',
        symbolSize: item.showSymbol ? 6 : 4,
        connectNulls: false,
        sampling: 'none',
        animation: false,
        lineStyle: { width: item.showSymbol ? 1.0 : 1.7, type: item.showSymbol ? 'dashed' : 'solid' },
        itemStyle: { color: item.color || COLORS[index % COLORS.length] },
        emphasis: { focus: 'series' },
        data: data
      };
    });

    var markAreas = (spec.gaps || []).map(function (gap) {
      return [
        { xAxis: gap.from_ts_unix_ms !== null && gap.from_ts_unix_ms !== undefined ? gap.from_ts_unix_ms : gap.from_x, itemStyle: { color: 'rgba(220,38,38,0.08)' } },
        { xAxis: gap.to_ts_unix_ms !== null && gap.to_ts_unix_ms !== undefined ? gap.to_ts_unix_ms : gap.to_x }
      ];
    });
    if (markAreas.length && series.length) {
      series[series.length - 1].markArea = { silent: true, data: markAreas };
    }

    return {
      animation: false,
      animationDurationUpdate: 0,
      color: COLORS,
      grid: { left: 62, right: 22, top: series.length > 1 ? 30 : 18, bottom: 52, containLabel: false },
      legend: series.length > 1 ? { top: 2, right: 96, itemWidth: 14, itemHeight: 8, textStyle: { fontSize: 11 } } : undefined,
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'cross' },
        valueFormatter: function (value) {
          return value === null || value === undefined ? '缺口（无数据）' : fmtAxis(value);
        }
      },
      toolbox: {
        right: 10,
        top: 0,
        itemSize: 13,
        feature: {
          dataZoom: { yAxisIndex: 'none', title: { zoom: '框选缩放', back: '还原缩放' } },
          restore: { title: '重置' },
          saveAsImage: { title: '保存图片', name: 'trainlive-' + (spec.name || 'chart'), pixelRatio: 2 }
        }
      },
      dataZoom: [
        { type: 'inside', xAxisIndex: 0, filterMode: 'none' },
        { type: 'slider', xAxisIndex: 0, height: 18, bottom: 8, filterMode: 'none' }
      ],
      xAxis: {
        type: timeAxis ? 'time' : 'value',
        name: spec.xName || (timeAxis ? '' : 'step'),
        nameLocation: 'middle',
        nameGap: 26,
        nameTextStyle: { fontSize: 11, color: '#6b7683' },
        min: timeAxis ? undefined : 'dataMin',
        max: timeAxis ? undefined : 'dataMax',
        axisLine: { lineStyle: { color: '#cfd6dd' } },
        axisLabel: { fontSize: 11, color: '#6b7683', hideOverlap: true }
      },
      yAxis: {
        type: logOn ? 'log' : 'value',
        scale: true,
        name: spec.yName || '',
        nameTextStyle: { fontSize: 11, color: '#6b7683' },
        axisLabel: { fontSize: 11, color: '#6b7683', formatter: fmtAxis },
        splitLine: { lineStyle: { color: '#eef1f4' } }
      },
      series: series
    };
  }

  function ensureChart(el) {
    if (!el || !root.echarts) return null;
    var id = el.id;
    if (!id) {
      id = 'tl-chart-auto-' + Object.keys(registry).length;
      el.id = id;
    }
    var entry = registry[id];
    if (!entry) {
      entry = registry[id] = {
        chart: root.echarts.init(el, null, { renderer: 'canvas' }),
        el: el,
        data: Object.create(null),
        spec: null,
        mountCount: 0,
        setOptionCalls: 0,
        appendCalls: 0,
        refused: false
      };
      registry[id].chart.group = group;
      if (!connected) {
        // 缩放联动：三张图同一 step 轴，框选一张其余跟随
        connected = true;
        root.addEventListener('load', function () { root.echarts.connect(group); });
        setTimeout(function () { root.echarts.connect(group); }, 0);
      }
      root.addEventListener('resize', function () { registry[id].chart.resize(); });
    }
    return entry;
  }

  /**
   * 初始化一张图。
   * spec.series: [{metric, label, points:[[x, value, ts]]}]；缺失的指标**不会**被创建。
   */
  TL.mount = function (elId, spec) {
    var el = document.getElementById(elId);
    if (!el || !root.echarts) return null;
    var entry = ensureChart(el);
    if (!entry) return null;
    entry.spec = spec || {};
    entry.data = Object.create(null);
    (spec.series || []).forEach(function (item) {
      entry.data[item.metric] = toPoints(item.points);
    });
    var flat = [];
    Object.keys(entry.data).forEach(function (key) { flat = flat.concat(entry.data[key]); });
    entry.logAllowed = allPositive(flat);
    entry.log = false;
    entry.mountCount += 1;
    entry.tooMany = Object.keys(entry.data).some(function (key) { return maxPoints(entry.data[key]) > (spec.maxPoints || 4000); });
    if (entry.tooMany) {
      entry.refused = true;
      entry.chart.clear();
      TL._notice(el, '数据点超过 ' + (spec.maxPoints || 4000) + ' 个/序列，已停止渲染 —— 请缩小 step/时间范围（服务端 max_points 降采样）。');
      return entry;
    }
    entry.refused = false;
    TL._notice(el, null);
    entry.chart.setOption(buildOption({ series: spec.series, log: false, logAllowed: entry.logAllowed, timeAxis: spec.timeAxis, xName: spec.xName, yName: spec.yName, gaps: spec.gaps, name: spec.name }), { notMerge: true });
    entry.setOptionCalls += 1;
    return entry;
  };

  /**
   * 追加增量点（轮询路径）。**只追加**：不重建图表、不改变缩放窗口。
   * records: [{metric, step, value, ts_ms}]（Q9 的 metrics 数组）
   */
  TL.append = function (elId, records) {
    var entry = registry[elId];
    if (!entry || !records || !records.length) return { added: 0 };
    var updates = [];
    var seen = Object.create(null);
    records.forEach(function (record) {
      if (!record || !record.metric) return;
      if (!entry.data[record.metric]) {
        entry.data[record.metric] = []; // 新指标（例如事后启用验证）⇒ 追加一条新系列，不重画已有的
        seen[record.metric] = true;
      }
      entry.data[record.metric].push([record.step, record.value === undefined ? null : record.value]);
      seen[record.metric] = true;
    });
    Object.keys(seen).forEach(function (metric) {
      var data = entry.data[metric];
      if (data.length > (entry.spec && entry.spec.maxPoints ? entry.spec.maxPoints : 4000)) {
        entry.tooMany = true;
        entry.refused = true;
        TL._notice(entry.el, '数据点超过上限，已停止渲染 —— 请缩小 step 范围。');
        return;
      }
      updates.push({ id: metric, data: data });
    });
    if (!updates.length || entry.refused) return { added: 0 };
    // notMerge:false ⇒ ECharts 合并更新（保留缩放窗口与其它系列），animationDurationUpdate=0 ⇒ 无闪烁
    entry.chart.setOption({ series: updates }, { notMerge: false, lazyUpdate: true, silent: true });
    entry.setOptionCalls += 1;
    entry.appendCalls += 1;
    return { added: updates.length };
  };

  /** 切换对数轴。存在非正值时拒绝（log 轴画不出 ≤0），并给出说明。 */
  TL.setLog = function (elId, enabled) {
    var entry = registry[elId];
    if (!entry || !entry.spec) return false;
    if (enabled && !entry.logAllowed) {
      TL._notice(entry.el, '该序列包含 ≤ 0 的值，无法使用对数轴（log 轴画不出 0 与负数）。');
      return false;
    }
    entry.log = !!enabled;
    entry.chart.setOption({ yAxis: { type: enabled ? 'log' : 'value', scale: true } }, { notMerge: false, lazyUpdate: true });
    entry.setOptionCalls += 1;
    return true;
  };

  TL.resetZoom = function (elId) {
    var entry = registry[elId];
    if (!entry) return;
    entry.chart.dispatchAction({ type: 'dataZoom', start: 0, end: 100 });
  };

  TL.isLog = function (elId) {
    var entry = registry[elId];
    return !!(entry && entry.log);
  };

  /** 供测试/排障：证明"只追加、不重建"。 */
  TL.debug = function (elId) {
    var entry = registry[elId];
    if (!entry) return null;
    var counts = {};
    Object.keys(entry.data).forEach(function (key) { counts[key] = entry.data[key].length; });
    return {
      mountCount: entry.mountCount,
      setOptionCalls: entry.setOptionCalls,
      appendCalls: entry.appendCalls,
      pointCounts: counts,
      log: !!entry.log,
      refused: !!entry.refused
    };
  };

  TL._notice = function (el, text) {
    if (!el) return;
    var box = el.parentNode && el.parentNode.querySelector('.chart-notice');
    if (!text) {
      if (box) box.remove();
      return;
    }
    if (!box) {
      box = document.createElement('div');
      box.className = 'chart-notice banner banner-warn';
      el.parentNode.insertBefore(box, el);
    }
    box.textContent = text;
  };

  /** 硬件逐卡曲线：x 轴是时间（ts_ms），按 card 展开多条。 */
  TL.mountHw = function (elId, hwSeriesView, metric) {
    var nodes = (hwSeriesView && hwSeriesView.nodes) || [];
    var series = [];
    var gaps = nodes.length ? nodes[0].gaps || [] : [];
    nodes.forEach(function (node) {
      (node.series || []).forEach(function (item) {
        if (item.metric !== metric) return;
        series.push({
          metric: 'card-' + item.card + '-' + metric,
          label: '卡 ' + item.card,
          points: item.points,
          showSymbol: false
        });
      });
    });
    return TL.mount(elId, {
      series: series,
      timeAxis: true,
      xName: '时间',
      name: 'hw-' + metric,
      gaps: gaps,
      maxPoints: 4000
    });
  };

  /** 把最新一次采样的逐卡值追加到硬件曲线（增量轮询）。 */
  TL.appendHwSample = function (elId, nodeView, metric) {
    var entry = registry[elId];
    if (!entry || !nodeView || !nodeView.cards) return { added: 0 };
    var ts = nodeView.ts_unix_ms;
    if (!ts) return { added: 0 };
    var records = [];
    nodeView.cards.forEach(function (card) {
      if (card[metric] === undefined) return;
      records.push({ metric: 'card-' + card.card_id + '-' + metric, step: ts, value: card[metric], ts_ms: ts });
    });
    return TL.append(elId, records);
  };

  TL.registry = registry;
  TL.fmtAxis = fmtAxis;
})(typeof window !== 'undefined' ? window : this);
