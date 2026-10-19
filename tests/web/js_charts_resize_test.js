/* trainlive · 图表尺寸自适应 + 稀疏序列(val/loss) 回归测试
 *
 * 覆盖两个用户报告的缺陷：
 *   (A) "所有的四个训练曲线应该可以自适应窗口宽度，现在它还不能自适应窗口宽度"
 *       —— 原实现只监听 window.resize，且容器**自身**变宽（grid 列数变化、
 *          侧栏折叠、父容器变化）不会触发 window.resize；首次 init 若容器尚未布局
 *          （clientWidth=0）会按 0 宽初始化且永不纠正。
 *       修复：ResizeObserver 观测容器 + rAF 防抖 + 尺寸去重 + 首帧校正。
 *
 *   (B) "再加一个指标作为显示的第四个指标，就是验证集的 val-loss"
 *       —— 需要 val/loss 能被挂载，且 val 无数据时**不画空线/0 线**。
 *       现状（2026-10-19 起）：val/loss 已与 train/loss **合并进同一张图**，
 *       不再单独成图；本文件用自建的 c-loss/c-lr/c-grad/c-val 容器验证
 *       charts.js 对**稀疏序列**的通用处理（空序列不建 series、迟到的点只追加）。
 *
 * 用法：node js_charts_resize_test.js <charts.js 路径>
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

// ------------------------------------------------------------------ 假 DOM
const elements = Object.create(null);
let resizeObserverCallbacks = [];

function makeElement(id, w, h) {
  const el = {
    id: id,
    className: 'chart',
    textContent: '',
    clientWidth: w === undefined ? 800 : w,
    clientHeight: h === undefined ? 240 : h,
    parentNode: {
      insertBefore: function () {}, querySelector: function () { return null; },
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
function makeChart() {
  let curW = 0, curH = 0;
  return {
    group: null,
    setOption: function () {},
    clear: function () {},
    resize: function (opts) {
      if (opts && opts.width) { curW = opts.width; curH = opts.height; }
      // 无参 resize：按当前容器尺寸（ECharts 真实语义）
      else { curW = 0; curH = 0; }
    },
    getWidth: function () { return curW; },
    getHeight: function () { return curH; },
    dispatchAction: function () {}
  };
}

// rAF 立即执行的假实现（测试里我们手动 flush，避免 async）
const rafQueue = [];
const sandbox = {
  console: console,
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  requestAnimationFrame: function (fn) { rafQueue.push(fn); return rafQueue.length; },
  document: {
    getElementById: function (id) { return elements[id] || null; },
    querySelector: function () { return null; },
    createElement: function () { return makeElement('tmp-' + Math.random()); }
  },
  echarts: {
    init: function () { initCalls += 1; return makeChart(); },
    connect: function () {}
  },
  // ResizeObserver 桩：记录回调，供测试手动触发
  ResizeObserver: function (cb) {
    this.observe = function () { resizeObserverCallbacks.push(cb); };
    this.disconnect = function () {};
  },
  addEventListener: function () {}
};
sandbox.window = sandbox;

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(chartsPath, 'utf8'), sandbox);
const TL = sandbox.TLChart;
check('TLChart 已加载', !!TL);
check('暴露 resizeAll', typeof TL.resizeAll === 'function');
check('暴露 size', typeof TL.size === 'function');

function flushRaf() {
  while (rafQueue.length) { const fn = rafQueue.shift(); fn(); }
}

// 旧实现（未修复 resize）没有 TL.size/resizeAll：显式记为失败而不是崩溃，
// 这样本测试在"修复前"是一个**可读的失败**，而不是 TypeError。
if (typeof TL.size !== 'function' || typeof TL.resizeAll !== 'function') {
  check('缺少 resizeAll/size ⇒ 尺寸自适应未实现（旧版）', false,
        'resizeAll=' + typeof TL.resizeAll + ' size=' + typeof TL.size);
  process.stdout.write(JSON.stringify({ ok: false, failures: failures, evidence: {
    note: '旧版 charts.js：无 ResizeObserver 观测与 size/resizeAll 探针',
    init_calls: initCalls
  } }, null, 2));
  process.exit(1);
}

// ============================ (A) 尺寸自适应 ============================
makeElement('c-loss', 800, 240);
TL.mount('c-loss', { series: [{ metric: 'train/loss', label: 'loss', points: [[1, 1.0], [2, 0.5]] }] });
flushRaf();

let size = TL.size('c-loss');
check('初次挂载后按容器宽 resize', size && size.width === 800, JSON.stringify(size));
check('canvas 宽度与容器一致', size && size.canvasWidth === 800, JSON.stringify(size));

// --- 容器自身变宽（不触发 window.resize）→ ResizeObserver 应触发 ---
elements['c-loss'].clientWidth = 1200;
check('存在 ResizeObserver 回调', resizeObserverCallbacks.length > 0);
resizeObserverCallbacks.forEach(function (cb) { cb([]); });
flushRaf();

size = TL.size('c-loss');
check('容器变宽后 canvas 跟随（关键 bug 修复）', size && size.width === 1200, JSON.stringify(size));
check('canvas 宽度已更新为 1200', size && size.canvasWidth === 1200, JSON.stringify(size));

// --- 尺寸未变时不得反复 resize（防抖/去重）---
const beforeW = TL.size('c-loss').canvasWidth;
resizeObserverCallbacks.forEach(function (cb) { cb([]); });
flushRaf();
check('尺寸未变时不重复 resize（去重生效）',
      TL.size('c-loss').canvasWidth === beforeW, JSON.stringify(TL.size('c-loss')));

// --- 容器变窄 ---
elements['c-loss'].clientWidth = 480;
resizeObserverCallbacks.forEach(function (cb) { cb([]); });
flushRaf();
check('容器变窄后 canvas 跟随', TL.size('c-loss').width === 480, JSON.stringify(TL.size('c-loss')));

// --- 宽度为 0（尚未布局，如 display:none）不得把图表压成 0 ---
elements['c-loss'].clientWidth = 0;
resizeObserverCallbacks.forEach(function (cb) { cb([]); });
flushRaf();
check('容器宽 0 时不做 resize（等待布局，避免压成 0 宽）',
      TL.size('c-loss').width === 480, JSON.stringify(TL.size('c-loss')));

// --- 从 0 宽恢复布局后应纠正回来（首帧校正语义）---
elements['c-loss'].clientWidth = 900;
resizeObserverCallbacks.forEach(function (cb) { cb([]); });
flushRaf();
check('从 0 宽恢复后能纠正', TL.size('c-loss').canvasWidth === 900, JSON.stringify(TL.size('c-loss')));

// --- resizeAll 手动重排（htmx 换片段/侧栏折叠场景）---
elements['c-loss'].clientWidth = 1024;
TL.resizeAll();
check('resizeAll 立即按当前容器重排', TL.size('c-loss').canvasWidth === 1024,
      JSON.stringify(TL.size('c-loss')));

// --- 多图各自独立自适应 ---
makeElement('c-lr', 600, 240);
makeElement('c-grad', 600, 240);
makeElement('c-val', 600, 240);
TL.mount('c-lr', { series: [{ metric: 'train/lr', label: 'lr', points: [[1, 1e-5]] }] });
TL.mount('c-grad', { series: [{ metric: 'train/grad_norm', label: 'gn', points: [[1, 1.0]] }] });
flushRaf();
check('三张已挂载的图各 init 一次（不重复 init 同一张）', initCalls === 3, 'initCalls=' + initCalls);
check('lr 图已按容器宽', TL.size('c-lr').canvasWidth === 600, JSON.stringify(TL.size('c-lr')));

elements['c-lr'].clientWidth = 1500;
resizeObserverCallbacks.forEach(function (cb) { cb([]); });
flushRaf();
check('单图变宽只影响自身', TL.size('c-lr').canvasWidth === 1500 &&
      TL.size('c-loss').canvasWidth === 1024,
      JSON.stringify([TL.size('c-lr'), TL.size('c-loss')]));

// ==================== (B) 第四指标 val/loss 独立成图 ====================
// val 有数据 → 正常系列
TL.mount('c-val', {
  series: [{ metric: 'val/loss', label: 'val/loss', points: [[100, 0.0248], [200, 0.0215]] }]
});
flushRaf();
let valDebug = TL.debug('c-val');
check('val 图挂载成功', !!valDebug && valDebug.pointCounts['val/loss'] === 2,
      JSON.stringify(valDebug));

// val 无数据 → 不创建任何系列（不画空线/0 线）
makeElement('c-val-empty', 600, 240);
TL.mount('c-val-empty', { series: [] });
flushRaf();
const emptyDebug = TL.debug('c-val-empty');
check('val 无数据时不创建系列（不画空线）',
      emptyDebug && Object.keys(emptyDebug.pointCounts).length === 0,
      JSON.stringify(emptyDebug && emptyDebug.pointCounts));

// 迟到的首个 val 点：append 应能新建系列（训练中途才启用验证）
TL.append('c-val-empty', [{ metric: 'val/loss', step: 300, value: 0.019 }]);
const lateDebug = TL.debug('c-val-empty');
check('迟到 val 点可新建系列（不重画已有图）',
      lateDebug && lateDebug.pointCounts['val/loss'] === 1, JSON.stringify(lateDebug));

// 四个指标互不干扰
['train/loss', 'train/lr', 'train/grad_norm', 'val/loss'].forEach(function (m, i) {
  const id = 'c-four-' + i;
  makeElement(id, 700, 240);
  TL.mount(id, { series: [{ metric: m, label: m, points: [[i + 1, 0.5 + i]] }] });
});
flushRaf();
const fourOk = [0, 1, 2, 3].every(function (i) {
  const dbg = TL.debug('c-four-' + i);
  return dbg && dbg.mountCount === 1 && Object.keys(dbg.pointCounts).length === 1;
});
check('四个指标各自独立挂载（loss/val/loss/lr/grad_norm）', fourOk);

// ============================== 输出 ==============================
const result = { ok: failures.length === 0, failures: failures, evidence: {
  init_calls: initCalls,
  resize_observer_count: resizeObserverCallbacks.length,
  charts_registered: Object.keys(TL.registry).length,
  loss_size: TL.size('c-loss'),
  lr_size: TL.size('c-lr'),
  val_points: valDebug && valDebug.pointCounts['val/loss'],
  val_empty_series: Object.keys(emptyDebug.pointCounts).length,
  late_val_points: lateDebug && lateDebug.pointCounts['val/loss']
} };
process.stdout.write(JSON.stringify(result, null, 2));
if (failures.length) process.exit(1);
