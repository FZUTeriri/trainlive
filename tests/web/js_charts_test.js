/* trainlive · TLChart 增量更新语义（Node + 假 ECharts/假 DOM）
 *
 * 证明"2 s 轮询只追加新点，不整页刷新、不重画闪烁"：
 *   1. 三次 append 只 init 一次（mountCount === 1，echarts.init 只调用一次）；
 *   2. 每次 append 走 `setOption(..., {notMerge:false})` 合并更新（不是重建）；
 *   3. 数据只增长（点数单调递增），已渲染的点不丢；
 *   4. 首次 mount 的 series 里 `connectNulls:false` 且 null 点原样保留（缺口断线）；
 *   5. 存在 ≤0 值时拒绝切对数轴（log 轴画不出来，不能骗人）；
 *   6. 单序列超过 4000 点 ⇒ 拒绝渲染并给出提示（docs/02 §5.4）；
 *   7. **派生序列（EMA）**：同一 metric 能同时画原始值 + 平均值，两条 series id 不冲突，
 *      且增量 append 后的 EMA 与"整段重算"逐点一致（幂等、不漂移）；缺口处 EMA 仍为 null；
 *   8. `valueLabel: true` 才生成点旁数值标注（稀疏序列用）。
 *
 * 用法：node js_charts_test.js <charts.js 路径>
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const chartsPath = path.resolve(process.argv[2]);
const failures = [];
function check(name, condition, detail) {
  if (!condition) failures.push(name + (detail ? ' :: ' + detail : ''));
}

const elements = Object.create(null);
function makeElement(id) {
  const el = {
    id: id,
    className: '',
    textContent: '',
    parentNode: {
      insertBefore: function () {},
      querySelector: function () { return null; },
      replaceChild: function () {}
    },
    getAttribute: function () { return null; },
    setAttribute: function () {},
    classList: { add: function () {}, remove: function () {}, toggle: function () {} },
    style: {},
    remove: function () {}
  };
  elements[id] = el;
  return el;
}

let initCalls = 0;
const setOptionCalls = [];
const setOptionOptions = [];

function makeChart() {
  return {
    group: null,
    setOption: function (option, opts) {
      setOptionCalls.push(option);
      setOptionOptions.push(opts || {});
    },
    clear: function () {},
    resize: function () {},
    dispatchAction: function () {}
  };
}

const sandbox = {
  console: console,
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  document: {
    getElementById: function (id) { return elements[id] || null; },
    querySelector: function () { return null; },
    createElement: function () { return makeElement('tmp-' + Math.random()); }
  },
  echarts: {
    init: function () { initCalls += 1; return makeChart(); },
    connect: function () {}
  },
  addEventListener: function () {}
};
sandbox.window = sandbox;

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(chartsPath, 'utf8'), sandbox);
const TL = sandbox.TLChart;
check('TLChart 已加载', !!TL);

makeElement('tl-chart-loss');

// ---- mount（一次）+ 两次增量 append --------------------------------------
const mounted = TL.mount('tl-chart-loss', {
  series: [{
    metric: 'train/loss',
    label: 'train/loss',
    points: [[1, 1.141715], [2, 0.965545], [3, null]]
  }],
  maxPoints: 4000,
  name: 'loss'
});
check('mount 返回 entry', !!mounted);

TL.append('tl-chart-loss', [{ metric: 'train/loss', step: 4, value: 0.584178 }]);
TL.append('tl-chart-loss', [{ metric: 'train/loss', step: 5, value: 0.512 }]);

const debug = TL.debug('tl-chart-loss');
check('只 init 一次（不重画）', initCalls === 1, 'initCalls=' + initCalls);
check('mountCount === 1', debug.mountCount === 1, JSON.stringify(debug));
check('appendCalls === 2', debug.appendCalls === 2, JSON.stringify(debug));
check('setOption 共 3 次（1 mount + 2 append）', debug.setOptionCalls === 3, JSON.stringify(debug));
check('点数只增不减：5', debug.pointCounts['train/loss'] === 5, JSON.stringify(debug.pointCounts));

check('append 用 notMerge:false（合并更新）', setOptionOptions[1].notMerge === false, JSON.stringify(setOptionOptions[1]));
check('append 用 notMerge:false（第二次）', setOptionOptions[2].notMerge === false);
check('mount 用 notMerge:true（干净初始化）', setOptionOptions[0].notMerge === true);

const firstSeries = setOptionCalls[0].series[0];
check('connectNulls:false（缺口断线，不插值）', firstSeries.connectNulls === false, JSON.stringify(firstSeries.connectNulls));
check('null 点保留在数据里', firstSeries.data[2][1] === null, JSON.stringify(firstSeries.data));
check('静默更新（silent）避免闪动', setOptionOptions[1].silent === true);
check('lazyUpdate 打开', setOptionOptions[1].lazyUpdate === true);

// 追加后的数据只增长
const lastOption = setOptionCalls[setOptionCalls.length - 1];
check('追加后 series data 长度 5', lastOption.series[0].data.length === 5, JSON.stringify(lastOption.series[0].data));
check('追加不丢原点', lastOption.series[0].data[0][1] === 1.141715);
check('追加保留 null 缺口', lastOption.series[0].data[2][1] === null);

// 图例/缩放/工具箱：框选缩放 + 联动
check('dataZoom 含 inside + slider', setOptionCalls[0].dataZoom.length === 2);
check('toolbox 提供 dataZoom（框选缩放）', !!setOptionCalls[0].toolbox.feature.dataZoom);
check('x 轴是 step（value 轴）', setOptionCalls[0].xAxis.type === 'value' && setOptionCalls[0].xAxis.name === 'step');
check('tooltip 十字线', setOptionCalls[0].tooltip.axisPointer.type === 'cross');

// loss 图整条生命周期（mount 一次 + append 两次）结束时的 init 次数：
// 后续还会挂别的图来做 EMA/标注检查，所以这里先快照，evidence 报的是"这张图"的次数。
const initCallsAfterLossLifecycle = initCalls;

// ---- 派生序列（EMA 平滑）：同一 metric 同时画原始值 + 平均值 ---------------
check('暴露 computeEma', typeof TL.computeEma === 'function');
const emaDirect = TL.computeEma([[1, 1.0], [2, 2.0], [3, 4.0]], 0.25);
check('EMA 口径 = a*x + (1-a)*prev，种子取首个值',
      emaDirect[0][1] === 1.0 && emaDirect[1][1] === 1.25 && emaDirect[2][1] === 1.9375,
      JSON.stringify(emaDirect));
const emaGap = TL.computeEma([[1, 1.0], [2, null], [3, 3.0]], 0.25);
check('EMA 遇缺口不更新累加器，该点仍为 null（不跨缺口连线）',
      emaGap[1][1] === null && emaGap[2][1] === 1.5, JSON.stringify(emaGap));

makeElement('tl-chart-ema');
TL.mount('tl-chart-ema', {
  series: [
    { metric: 'train/loss', label: 'raw', color: '#9ec5fe', width: 1.2, points: [[1, 1.0], [2, 2.0], [3, 4.0]] },
    { metric: 'train/loss', key: 'train/loss#ema0.25', smooth: 0.25, label: 'ema', color: '#1f6feb', width: 2.4 }
  ]
});
const emaOption = setOptionCalls[setOptionCalls.length - 1];
check('同一 metric 产出两条 series（原始 + 平均值）', emaOption.series.length === 2,
      JSON.stringify(emaOption.series.map(function (s) { return s.id; })));
check('两条 series 的 id 不冲突',
      emaOption.series[0].id === 'train/loss' && emaOption.series[1].id === 'train/loss#ema0.25',
      JSON.stringify(emaOption.series.map(function (s) { return s.id; })));
check('EMA 序列画的是平均值，不是原始值', emaOption.series[1].data[2][1] === 1.9375,
      JSON.stringify(emaOption.series[1].data));
check('原始/平均值各自保留线宽与颜色',
      emaOption.series[0].lineStyle.width === 1.2 && emaOption.series[1].lineStyle.width === 2.4 &&
      emaOption.series[0].itemStyle.color === '#9ec5fe' && emaOption.series[1].itemStyle.color === '#1f6feb');

// 增量 append 后 EMA 必须与"整段重算"逐点一致（幂等、不漂移）
TL.append('tl-chart-ema', [{ metric: 'train/loss', step: 4, value: 8.0 }]);
const emaUpdates = setOptionCalls[setOptionCalls.length - 1].series;
const emaSeriesUpdate = emaUpdates.filter(function (s) { return s.id === 'train/loss#ema0.25'; })[0];
check('append 带上重算后的 EMA 序列', !!emaSeriesUpdate,
      JSON.stringify(emaUpdates.map(function (s) { return s.id; })));
const emaExpected = TL.computeEma([[1, 1.0], [2, 2.0], [3, 4.0], [4, 8.0]], 0.25)
  .map(function (p) { return p[1]; });
check('增量 EMA == 整段重算（不漂移）',
      JSON.stringify(emaSeriesUpdate.data.map(function (p) { return p[1]; })) === JSON.stringify(emaExpected),
      JSON.stringify([emaSeriesUpdate.data.map(function (p) { return p[1]; }), emaExpected]));

// 数值标注（图表上的"平均值/验证值"标签）：只在显式 valueLabel 时出现
makeElement('tl-chart-vlabel');
TL.mount('tl-chart-vlabel', {
  series: [{ metric: 'val/loss', label: 'val loss', color: '#dc2626',
             showSymbol: true, dashed: false, width: 1.8, symbolSize: 6, valueLabel: true,
             points: [[20, 1.674]] }]
});
const vlSeries = setOptionCalls[setOptionCalls.length - 1].series[0];
check('valueLabel 生成点旁数值标注', !!(vlSeries.label && vlSeries.label.show));
check('showSymbol + dashed:false ⇒ 实线带圆点（稀疏验证点）',
      vlSeries.showSymbol === true && vlSeries.lineStyle.type === 'solid' && vlSeries.symbolSize === 6,
      JSON.stringify(vlSeries.lineStyle));

// ---- 对数轴：允许 / 拒绝 --------------------------------------------------
check('全为正 ⇒ 可切对数轴', TL.setLog('tl-chart-loss', true) === true);
const yAxisUpdate = setOptionCalls[setOptionCalls.length - 1].yAxis;
check('切到 log 轴', yAxisUpdate.type === 'log', JSON.stringify(yAxisUpdate));

TL.mount('tl-chart-loss', { series: [{ metric: 'train/grad_norm', label: 'grad', points: [[1, 0], [2, 2.31]] }] });
check('含 0 值 ⇒ 拒绝切对数轴', TL.setLog('tl-chart-loss', true) === false);

// ---- 超过 4000 点 ⇒ 拒绝渲染并提示 ---------------------------------------
const many = [];
for (let i = 1; i <= 4001; i += 1) many.push([i, 1 / i]);
TL.mount('tl-chart-loss', { series: [{ metric: 'train/loss', label: 'loss', points: many }], maxPoints: 4000 });
check('超限时 refused=true', TL.debug('tl-chart-loss').refused === true, JSON.stringify(TL.debug('tl-chart-loss')));

const result = {
  ok: failures.length === 0,
  failures: failures,
  evidence: {
    init_calls: initCallsAfterLossLifecycle,
    set_option_calls: debug.setOptionCalls,
    append_calls: debug.appendCalls,
    points_after_two_polls: debug.pointCounts['train/loss'],
    append_notMerge: setOptionOptions[1].notMerge,
    connectNulls: firstSeries.connectNulls,
    null_point_preserved: firstSeries.data[2][1] === null,
    ema_series_ids: emaOption.series.map(function (s) { return s.id; }),
    ema_values: emaOption.series[1].data.map(function (p) { return p[1]; }),
    ema_incremental_matches_recompute:
      JSON.stringify(emaSeriesUpdate.data.map(function (p) { return p[1]; })) === JSON.stringify(emaExpected),
    value_label_on_sparse_series: !!(vlSeries.label && vlSeries.label.show)
  }
};
process.stdout.write(JSON.stringify(result, null, 2));
process.exit(failures.length === 0 ? 0 : 1);
