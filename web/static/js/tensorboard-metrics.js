(() => {
  const panel = document.querySelector('#tensorboard-metrics');
  if (!panel || !window.echarts) return;

  const host = document.querySelector('[data-tl-live="run"]');
  const pageSize = 6;
  const groups = new Map();
  const charts = new Map();
  const tabs = panel.querySelector('[data-groups]');
  const grid = panel.querySelector('[data-charts]');
  const status = panel.querySelector('[data-status]');
  const previous = panel.querySelector('[data-previous]');
  const next = panel.querySelector('[data-next]');
  const pageLabel = panel.querySelector('[data-page]');
  let selected, page = 0;

  function upsert(stream, name, points) {
    const slash = name.indexOf('/');
    const group = slash > 0 ? name.slice(0, slash) : '';
    if (!groups.has(group)) groups.set(group, new Map());
    const series = groups.get(group);
    const key = JSON.stringify([stream, name]);
    series.set(key, {name, points, dirty: true});
  }

  function render() {
    if (!groups.size) return;
    const names = [...groups.keys()].sort((a, b) => {
      const order = ['rollout', 'train', 'perf'];
      const rank = key => key === '' ? 4 : order.includes(key) ? order.indexOf(key) : 3;
      return rank(a) - rank(b) || a.localeCompare(b);
    });
    selected ??= groups.has('train') ? 'train' : names[0];
    for (const group of names) {
      let button = [...tabs.children].find(item => item.dataset.group === group);
      if (!button) {
        button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn-xs btn-ghost';
        button.dataset.group = group;
        button.addEventListener('click', () => { selected = group; page = 0; render(); });
        const following = [...tabs.children].find(item => names.indexOf(item.dataset.group) > names.indexOf(group));
        tabs.insertBefore(button, following || null);
      }
      button.textContent = `${group || '其他'} (${groups.get(group).size})`;
      button.setAttribute('aria-pressed', group === selected);
    }
    const entries = [...groups.get(selected)];
    const pages = Math.ceil(entries.length / pageSize);
    previous.disabled = page === 0;
    next.disabled = page + 1 >= pages;
    pageLabel.textContent = `${page + 1} / ${pages}`;
    const visible = entries.slice(page * pageSize, (page + 1) * pageSize);
    const keys = new Set(visible.map(([key]) => key));
    for (const [key, card] of charts) {
      if (keys.has(key)) continue;
      card.observer.disconnect();
      card.chart.dispose();
      card.element.remove();
      charts.delete(key);
    }
    for (const [key, metric] of visible) {
      if (!charts.has(key)) {
        const element = document.createElement('article');
        const heading = document.createElement('h3');
        heading.textContent = metric.name;
        const canvas = document.createElement('div');
        canvas.className = 'tensorboard-chart';
        canvas.setAttribute('role', 'img');
        canvas.setAttribute('aria-label', metric.name);
        element.append(heading, canvas);
        grid.append(element);
        const chart = window.echarts.init(canvas);
        const observer = new ResizeObserver(() => chart.resize());
        observer.observe(canvas);
        charts.set(key, {element, chart, observer});
        metric.dirty = true;
      }
      if (!metric.dirty) continue;
      charts.get(key).chart.setOption({
        animation: false, tooltip: {trigger: 'axis'},
        grid: {top: 12, right: 20, bottom: 52, left: 66},
        xAxis: {type: 'value', name: 'step', nameLocation: 'middle', nameGap: 30, minInterval: 1},
        yAxis: {type: 'value', scale: true},
        series: [{type: 'line', showSymbol: metric.points.length < 3,
          data: metric.points.map(([step, value]) => [step, value])}],
      });
      metric.dirty = false;
    }
  }

  function update(store, touched) {
    for (const key of touched) {
      const series = store.series[key];
      upsert(series.stream, series.metric, series.points);
    }
    if (touched.length) render();
    status.textContent = groups.size ? '' : '暂无指标';
  }

  host.addEventListener('tl:metrics', event => update(event.detail.store, event.detail.touched));
  const store = window.TLLive?.stores[host.dataset.runId];
  if (store) update(store, Object.keys(store.series));

  previous.addEventListener('click', () => { page--; render(); });
  next.addEventListener('click', () => { page++; render(); });
})();
