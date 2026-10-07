/*!
 * trainlive · 指标增量存储
 *
 * 只做一件事：把 Q9 `/incremental` 返回的增量点**追加**到已有曲线上。
 * 它保证：
 *   - 只追加：已渲染的点永不被重建（图表用 setOption 合并，不重新 init，因此不闪烁）；
 *   - 幂等：同一 step 重复到达 ⇒ 覆盖（LWW），不产生重复点（断线回放安全）；
 *   - 不撒谎：`value` 为 null 的点保留成 `[step, null]`，ECharts 默认 `connectNulls:false`
 *     ⇒ 曲线在缺口处**断开**，绝不插值、绝不当 0；
 *   - val/loss 缺失时 `hasMetric('val/loss')` 恒为 false，界面显示"未启用验证"而不是 0 线。
 *
 * 该文件是纯函数式实现（无 DOM 依赖），可直接在 Node 下单测（见 tests/web/test_incremental_js.py）。
 */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.TLMetricStore = factory();
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var DEFAULT_MAX_POINTS = 4000;

  function toNumberOrNull(value) {
    if (value === null || value === undefined || value === '') return null;
    var parsed = Number(value);
    return isFinite(parsed) ? parsed : null;
  }

  function MetricStore(options) {
    options = options || {};
    this.series = Object.create(null); // "stream|metric" -> {stream, metric, points: [[step, value, ts]]}
    this.lastSeq = options.sinceSeq || 0;
    this.serverTsMs = null;
    this.maxPoints = options.maxPoints || DEFAULT_MAX_POINTS;
    this.mountCount = 0; // 初始化次数（测试断言：增量轮询不得再初始化）
    this.setOptionCalls = 0; // setOption 次数（合并更新计数）
    this.ingestLog = []; // 每次 ingest 的 {added, replaced, received}
    this.gaps = [];
  }

  MetricStore.prototype.seriesKey = function (stream, metric) {
    return String(stream || 'train') + '|' + String(metric || '');
  };

  /**
   * 摄入一批增量记录。
   * @param {Object} payload Q9 形状：{next_seq, metrics:[{stream, metric, step, value, ts_ms}]}
   * @returns {{added:number, replaced:number, received:number, touched:string[], totalPoints:number}}
   */
  MetricStore.prototype.ingest = function (payload) {
    var self = this;
    var added = 0;
    var replaced = 0;
    var received = 0;
    var touched = Object.create(null);
    var records = (payload && payload.metrics) || [];

    records.forEach(function (record) {
      var metric = record && record.metric;
      if (!metric) return;
      var stream = record.stream || 'train';
      var key = self.seriesKey(stream, metric);
      var series = self.series[key];
      if (!series) {
        series = self.series[key] = { stream: stream, metric: metric, points: [], appendedAt: [] };
        touched[key] = true;
      }
      var step = toNumberOrNull(record.step);
      var value = toNumberOrNull(record.value);
      var ts = toNumberOrNull(record.ts_ms);
      var isReplacement = self._upsert(series, [step, value, ts]);
      received += 1;
      if (isReplacement) replaced += 1;
      else added += 1;
      touched[key] = true;
    });

    if (payload && payload.next_seq !== undefined && payload.next_seq !== null) {
      this.lastSeq = Number(payload.next_seq) || 0;
    }
    if (payload && payload.server_ts_unix_ms) {
      this.serverTsMs = Number(payload.server_ts_unix_ms);
    }
    this.ingestLog.push({ added: added, replaced: replaced, received: received });

    return {
      added: added,
      replaced: replaced,
      received: received,
      touched: Object.keys(touched),
      totalPoints: this.totalPoints()
    };
  };

  /** 有序插入 / 同 step 覆盖（LWW）。返回 true 表示是覆盖（不是新点）。 */
  MetricStore.prototype._upsert = function (series, point) {
    var points = series.points;
    var step = point[0];
    var last = points.length ? points[points.length - 1] : null;

    if (last && last[0] !== null && step !== null) {
      if (step === last[0]) {
        points[points.length - 1] = point;
        return true;
      }
      if (step > last[0]) {
        points.push(point);
        return false;
      }
      // 乱序（断线回放 / 多批次交错）：二分定位后插入，保持按 step 有序
      var lo = 0;
      var hi = points.length - 1;
      while (lo <= hi) {
        var mid = (lo + hi) >> 1;
        var midStep = points[mid][0];
        if (midStep === null) { lo = mid + 1; continue; }
        if (midStep === step) { points[mid] = point; return true; }
        if (midStep < step) lo = mid + 1; else hi = mid - 1;
      }
      points.splice(lo, 0, point);
      return false;
    }
    points.push(point);
    return false;
  };

  MetricStore.prototype.get = function (metric, stream) {
    return this.series[this.seriesKey(stream || 'train', metric)] || null;
  };

  MetricStore.prototype.has = function (metric, stream) {
    var series = this.get(metric, stream);
    return !!(series && series.points.length);
  };

  /** 某指标的 ECharts 数据：`[[step, value], ...]`，null 值保留以断开曲线。 */
  MetricStore.prototype.data = function (metric, stream) {
    var series = this.get(metric, stream);
    if (!series) return [];
    return series.points.map(function (point) {
      return [point[0], point[1]];
    });
  };

  MetricStore.prototype.values = function (metric, stream) {
    var series = this.get(metric, stream);
    if (!series) return [];
    return series.points
      .map(function (point) { return point[1]; })
      .filter(function (value) { return value !== null && value !== undefined; });
  };

  MetricStore.prototype.lastValue = function (metric, stream) {
    var series = this.get(metric, stream);
    if (!series || !series.points.length) return null;
    for (var i = series.points.length - 1; i >= 0; i -= 1) {
      if (series.points[i][1] !== null) return series.points[i][1];
    }
    return null;
  };

  MetricStore.prototype.totalPoints = function () {
    var total = 0;
    var self = this;
    Object.keys(this.series).forEach(function (key) { total += self.series[key].points.length; });
    return total;
  };

  MetricStore.prototype.metrics = function () {
    var self = this;
    return Object.keys(this.series).map(function (key) {
      return { stream: self.series[key].stream, metric: self.series[key].metric, count: self.series[key].points.length };
    });
  };

  /** 从初始全量（Q3 形状）装载；只调用一次，之后一律走 ingest()。 */
  MetricStore.prototype.loadInitial = function (metricsViewModel) {
    var streams = (metricsViewModel && metricsViewModel.streams) || {};
    var records = [];
    Object.keys(streams).forEach(function (stream) {
      (streams[stream] || []).forEach(function (series) {
        (series.points || []).forEach(function (point) {
          records.push({
            stream: stream,
            metric: series.metric,
            step: point[0],
            value: point[1],
            ts_ms: point.length > 2 ? point[2] : null
          });
        });
      });
    });
    return this.ingest({ metrics: records });
  };

  /** 构造增量请求 URL（主路径 = 契约 §5-Q9；fallback = web-ui 本地等价端点）。 */
  function incrementalUrl(base, runId, sinceSeq, maxPoints) {
    var url = String(base || '').replace(/\/$/, '') + '/runs/' + encodeURIComponent(runId) + '/incremental';
    var params = 'since_seq=' + encodeURIComponent(sinceSeq || 0);
    if (maxPoints) params += '&max_points=' + encodeURIComponent(maxPoints);
    return url + '?' + params;
  }

  return {
    MetricStore: MetricStore,
    incrementalUrl: incrementalUrl,
    DEFAULT_MAX_POINTS: DEFAULT_MAX_POINTS
  };
});
