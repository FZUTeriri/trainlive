/* trainlive · TLChart 增量更新语义（Node + 假 ECharts/假 DOM）
 *
 * 证明"2 s 轮询只追加新点，不整页刷新、不重画闪烁"：
 *   1. 三次 append 只 init 一次（mountCount === 1，echarts.init 只调用一次）；
 *   2. 每次 append 走 `setOption(..., {notMerge:false})` 合并更新（不是重建）；
 *   3. 数据只增长（点数单调递增），已渲染的点不丢；
 *   4. 首次 mount 的 series 里 `connectNulls:false` 且 null 点原样保留（缺口断线）；
 *   5. 存在 ≤0 值时拒绝切对数轴（log 轴画不出来，不能骗人）；
 *   6. 单序列超过 4000 点 ⇒ 拒绝渲染并给出提示（docs/02 §5.4）。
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
    init_calls: initCalls,
    set_option_calls: debug.setOptionCalls,
    append_calls: debug.appendCalls,
    points_after_two_polls: debug.pointCounts['train/loss'],
    append_notMerge: setOptionOptions[1].notMerge,
    connectNulls: firstSeries.connectNulls,
    null_point_preserved: firstSeries.data[2][1] === null
  }
};
process.stdout.write(JSON.stringify(result, null, 2));
process.exit(failures.length === 0 ? 0 : 1);
