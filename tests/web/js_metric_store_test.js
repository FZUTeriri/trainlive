/* trainlive · TLMetricStore 增量语义（Node 单测，无 DOM 依赖）
 *
 * 断言"2 s 轮询只追加新点"：
 *   1. 第一次轮询 3 点；第二次轮询 2 点 ⇒ 共 5 点，且前 3 点未被触碰；
 *   2. 同一批重放（断线恢复）⇒ 不产生重复点；
 *   3. 乱序到达 ⇒ 按 step 有序插入，仍无重复；
 *   4. null 值保留成 [step, null]（ECharts connectNulls:false 才会断线，绝不插值/当 0）；
 *   5. val/loss 缺失时 has('val/loss') === false（UI 显示"未启用验证"，不画 0 线）；
 *   6. since_seq 游标严格前进（前端不猜游标）。
 *
 * 用法：node js_metric_store_test.js —— 全部通过输出 JSON 并 exit 0。
 */
'use strict';

const path = require('path');
const fs = require('fs');

const storePath = process.argv[2];
const mod = require(path.resolve(storePath));
const { MetricStore, incrementalUrl } = mod;

const failures = [];
function check(name, condition, detail) {
  if (!condition) failures.push(name + (detail ? ' :: ' + detail : ''));
}

const store = new MetricStore({ maxPoints: 4000 });

// ---- 第一轮轮询：3 个点（其中第 3 个是缺口 null） -------------------------
const poll1 = {
  next_seq: 100,
  server_ts_unix_ms: 1791388351400,
  metrics: [
    { stream: 'train', metric: 'train/loss', step: 1, value: 1.141715, ts_ms: 1791387061000 },
    { stream: 'train', metric: 'train/loss', step: 2, value: 0.965545, ts_ms: 1791387106500 },
    { stream: 'train', metric: 'train/loss', step: 3, value: null, ts_ms: 1791387151700 },
    { stream: 'train', metric: 'train/lr', step: 1, value: 9.5e-6, ts_ms: 1791387061000 }
  ]
};
const first = store.ingest(poll1);
const snapshotAfterFirst = JSON.stringify(store.get('train/loss', 'train').points);
check('poll1 added=4', first.added === 4, JSON.stringify(first));
check('poll1 totalPoints=4', first.totalPoints === 4);
check('poll1 cursor=100', store.lastSeq === 100, String(store.lastSeq));

// ---- 第二轮轮询：只回增量 2 个点 -----------------------------------------
const poll2 = {
  next_seq: 101,
  server_ts_unix_ms: 1791388353400,
  metrics: [
    { stream: 'train', metric: 'train/loss', step: 4, value: 0.584178, ts_ms: 1791387196900 },
    { stream: 'train', metric: 'train/lr', step: 2, value: 9.4e-6, ts_ms: 1791387106500 }
  ]
};
const second = store.ingest(poll2);
check('poll2 added=2（只追加新点）', second.added === 2, JSON.stringify(second));
check('poll2 replaced=0', second.replaced === 0);
check('poll2 累计 6 点', second.totalPoints === 6, String(second.totalPoints));

const lossPoints = store.get('train/loss', 'train').points;
check('train/loss 共 4 点（3+1）', lossPoints.length === 4, String(lossPoints.length));
const prefix = JSON.stringify(lossPoints.slice(0, 3));
check('前 3 点未被重建/改写（只追加）', prefix === snapshotAfterFirst, prefix);
check('游标前进到 101', store.lastSeq === 101, String(store.lastSeq));

// ---- 重放同一批（断线恢复）：不产生重复点 ---------------------------------
const replay = store.ingest(poll2);
check('重放 added=0', replay.added === 0, JSON.stringify(replay));
check('重放 replaced=2（同 step 覆盖，LWW）', replay.replaced === 2, JSON.stringify(replay));
check('重放后点数不变', store.get('train/loss', 'train').points.length === 4);

// ---- 乱序到达：按 step 有序插入、无重复 -----------------------------------
const store2 = new MetricStore();
store2.ingest({ metrics: [
  { stream: 'train', metric: 'train/loss', step: 1, value: 1.0 },
  { stream: 'train', metric: 'train/loss', step: 3, value: 0.7 }
]});
store2.ingest({ metrics: [
  { stream: 'train', metric: 'train/loss', step: 2, value: 0.9 },
  { stream: 'train', metric: 'train/loss', step: 3, value: 0.65 }
]});
const steps = store2.get('train/loss', 'train').points.map(function (p) { return p[0]; });
check('乱序后按 step 有序', JSON.stringify(steps) === JSON.stringify([1, 2, 3]), JSON.stringify(steps));
check('乱序后无重复点', steps.length === 3);
check('同 step 后到覆盖（LWW）', store2.get('train/loss', 'train').points[2][1] === 0.65);

// ---- 缺口：null 原样保留 -------------------------------------------------
check('null 点保留为 [step, null]', lossPoints[2][0] === 3 && lossPoints[2][1] === null, JSON.stringify(lossPoints[2]));
const chartData = store.data('train/loss', 'train');
check('data() 保留 null（ECharts 断线）', chartData[2][1] === null, JSON.stringify(chartData));

// ---- val/loss 缺失 ⇒ 不创建系列 ------------------------------------------
check('val/loss 不存在时 has()=false', store.has('val/loss', 'val') === false);
check('val/loss 的 data() 为空', store.data('val/loss', 'val').length === 0);

// ---- 装载初始全量后继续增量 ----------------------------------------------
const store3 = new MetricStore();
store3.loadInitial({ streams: { train: [{ metric: 'train/loss', points: [[1, 1.1, 1000], [2, 0.9, 2000]] }] } });
check('loadInitial 装 2 点', store3.get('train/loss', 'train').points.length === 2);
store3.ingest({ next_seq: 7, metrics: [{ stream: 'train', metric: 'train/loss', step: 3, value: 0.8 }] });
check('loadInitial 之后仍可增量追加', store3.get('train/loss', 'train').points.length === 3);
check('loadInitial 不丢已有前缀', store3.get('train/loss', 'train').points[0][1] === 1.1);

// ---- URL 构造：游标必须带上 ----------------------------------------------
const url = incrementalUrl('/api/v1', '01J8ZQ7K', 101, 2000);
check('URL 带 since_seq=101', url === '/api/v1/runs/01J8ZQ7K/incremental?since_seq=101&max_points=2000', url);
const fallbackUrl = incrementalUrl('/fragments', 'run with space', 0);
check('URL 转义 run_id', fallbackUrl.indexOf('run%20with%20space') > 0, fallbackUrl);

const result = {
  ok: failures.length === 0,
  failures: failures,
  evidence: {
    poll1_added: first.added,
    poll2_added: second.added,
    replay_added: replay.added,
    train_loss_points: lossPoints.length,
    prefix_unchanged: prefix === snapshotAfterFirst,
    cursor_after: store.lastSeq,
    ingest_log: store.ingestLog
  }
};
process.stdout.write(JSON.stringify(result, null, 2));
process.exit(failures.length === 0 ? 0 : 1);
