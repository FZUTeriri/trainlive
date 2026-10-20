/*!
 * trainlive · 页面交互（无框架、无构建步骤）
 *
 * 纪律：
 *   - 所有服务端数据只经 textContent / value 写入 DOM，**绝不 innerHTML**（避免 XSS）；
 *   - 时间统一按浏览器本地时区显示（`<time data-ts-ms>`），tooltip 保留 UTC；
 *   - "一键存档"是 v1 唯一的写操作：默认不删源，删源需勾选 + 输入 run 名确认。
 */
(function () {
  'use strict';

  function apiBase() { return document.body.getAttribute('data-api-base') || '/api/v1'; }
  function fragBase() { return document.body.getAttribute('data-frag-base') || '/fragments'; }

  // ---------------------------------------------------------------- 时间本地化
  function localizeTimes(rootNode) {
    var scope = rootNode || document;
    var nodes = scope.querySelectorAll('time[data-ts-ms]');
    Array.prototype.forEach.call(nodes, function (node) {
      var ms = Number(node.getAttribute('data-ts-ms'));
      if (!isFinite(ms)) return;
      var d = new Date(ms);
      if (isNaN(d.getTime())) return;
      var pad = function (n) { return n < 10 ? '0' + n : String(n); };
      node.textContent = d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' +
        pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
      node.title = 'UTC: ' + d.toISOString().replace('T', ' ').replace('.000Z', 'Z') + '（本机时区 ' +
        (Intl.DateTimeFormat().resolvedOptions().timeZone || '?') + '）';
    });
  }

  // ---------------------------------------------------------------- 运行时长跳动
  function tickElapsed() {
    var now = Date.now();
    document.querySelectorAll('[data-tl-elapsed][data-started-ms]').forEach(function (node) {
      var started = Number(node.getAttribute('data-started-ms'));
      if (!isFinite(started) || !started) return;
      node.textContent = window.TLLive ? window.TLLive.fmtDuration((now - started) / 1000) : node.textContent;
    });
  }

  // ---------------------------------------------------------------- 复制
  function copyText(text, button) {
    var done = function (ok) {
      if (!button) return;
      var old = button.textContent;
      button.textContent = ok ? '已复制' : '复制失败';
      setTimeout(function () { button.textContent = old; }, 1200);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); });
      return;
    }
    var area = document.createElement('textarea');
    area.value = text;
    document.body.appendChild(area);
    area.select();
    try { document.execCommand('copy'); done(true); } catch (err) { done(false); }
    document.body.removeChild(area);
  }

  function wireCopy(rootNode) {
    var scope = rootNode || document;
    scope.querySelectorAll('[data-tl-copy]').forEach(function (node) {
      if (node.getAttribute('data-tl-copy-wired') === '1') return;
      node.setAttribute('data-tl-copy-wired', '1');
      node.addEventListener('click', function () {
        copyText(node.getAttribute('data-tl-copy') || '', node.tagName === 'BUTTON' ? node : null);
      });
      if (node.tagName !== 'BUTTON') {
        node.style.cursor = 'copy';
        node.title = (node.title ? node.title + ' · ' : '') + '点击复制：' + (node.getAttribute('data-tl-copy') || '');
      }
    });
  }

  // ---------------------------------------------------------------- 图表控件
  // 键 → 元素 id。**新增图表只需加一行**（原来硬编码 3 张图，加第 4 张会静默失效）
  var CHART_EL = {
    loss: 'tl-chart-loss', // train/loss 与 val/loss 已合并为同一张图
    lr: 'tl-chart-lr',
    grad_norm: 'tl-chart-grad'
  };

  function wireChartControls(rootNode) {
    var scope = rootNode || document;
    scope.querySelectorAll('[data-tl-log-toggle]').forEach(function (button) {
      if (button.getAttribute('data-tl-wired') === '1') return;
      button.setAttribute('data-tl-wired', '1');
      button.addEventListener('click', function () {
        var byteKey = button.getAttribute('data-tl-log-toggle');
        var elId = CHART_EL[byteKey];
        if (!elId) return;
        var next = !window.TLChart.isLog(elId);
        var applied = window.TLChart.setLog(elId, next);
        if (applied) button.classList.toggle('btn-ghost', !next);
      });
    });
    scope.querySelectorAll('[data-tl-chart-reset]').forEach(function (button) {
      if (button.getAttribute('data-tl-wired') === '1') return;
      button.setAttribute('data-tl-wired', '1');
      button.addEventListener('click', function () {
        var key = button.getAttribute('data-tl-chart-reset');
        var elId = CHART_EL[key];
        if (elId) window.TLChart.resetZoom(elId);
      });
    });
  }

  // ---------------------------------------------------------------- 对比勾选
  function wireCompare(rootNode) {
    var scope = rootNode || document;
    var boxes = scope.querySelectorAll('.tl-compare');
    if (!boxes.length) return;
    var bar = document.querySelector('[data-tl-comparebar]');
    var update = function () {
      var checked = document.querySelectorAll('.tl-compare:checked');
      if (bar) {
        bar.hidden = checked.length === 0;
        var counter = bar.querySelector('[data-tl-compare-count]');
        if (counter) counter.textContent = String(checked.length);
      }
    };
    boxes.forEach(function (box) {
      if (box.getAttribute('data-tl-wired') === '1') return;
      box.setAttribute('data-tl-wired', '1');
      box.addEventListener('change', update);
    });
    var clear = document.querySelector('[data-tl-compare-clear]');
    if (clear) {
      clear.onclick = function () {
        document.querySelectorAll('.tl-compare:checked').forEach(function (box) { box.checked = false; });
        update();
      };
    }
    update();
  }

  // ---------------------------------------------------------------- 一键存档
  function field(labelText, control) {
    var wrap = document.createElement('label');
    wrap.className = 'field';
    var span = document.createElement('span');
    span.textContent = labelText;
    wrap.appendChild(span);
    wrap.appendChild(control);
    return wrap;
  }

  function select(options) {
    var el = document.createElement('select');
    options.forEach(function (value) {
      var option = document.createElement('option');
      option.value = value;
      option.textContent = value;
      el.appendChild(option);
    });
    return el;
  }

  function openArchiveDialog(button) {
    var assetId = button.getAttribute('data-asset-id');
    var assetName = button.getAttribute('data-asset-name') || '';
    var runName = button.getAttribute('data-run-name') || '';
    var sizeText = button.getAttribute('data-size') || '';
    var path = button.getAttribute('data-path') || '';

    var overlay = document.createElement('div');
    overlay.className = 'modal-overlay';
    var modal = document.createElement('div');
    modal.className = 'modal';
    overlay.appendChild(modal);

    var h = document.createElement('h3');
    h.textContent = '一键存档：' + assetName;
    modal.appendChild(h);

    var info = document.createElement('dl');
    info.className = 'modal-info';
    [['资产', assetName], ['大小', sizeText], ['源路径', path]].forEach(function (pair) {
      var dt = document.createElement('dt');
      dt.textContent = pair[0];
      var dd = document.createElement('dd');
      dd.textContent = pair[1] || '—';
      info.appendChild(dt);
      info.appendChild(dd);
    });
    modal.appendChild(info);

    var rootInput = document.createElement('input');
    rootInput.type = 'text';
    rootInput.value = '/share/users/liangzhu/trainlive-archive/artifacts';
    rootInput.size = 48;
    modal.appendChild(field('目标根目录（服务端白名单内）', rootInput));

    var method = select(['auto', 'nfs-local', 'rsync-ssh', 'push-upload']);
    modal.appendChild(field('传输方式', method));

    var verify = select(['manifest', 'sha256']);
    modal.appendChild(field('校验方式', verify));

    var bwlimit = document.createElement('input');
    bwlimit.type = 'number';
    bwlimit.min = '0';
    bwlimit.placeholder = '不限速';
    modal.appendChild(field('限速（KB/s，留空=不限）', bwlimit));

    var deleteBox = document.createElement('input');
    deleteBox.type = 'checkbox';
    var deleteWrap = document.createElement('label');
    deleteWrap.className = 'danger-line';
    deleteWrap.appendChild(deleteBox);
    var deleteText = document.createElement('span');
    deleteText.textContent = '归档完成后删除源目录（危险，默认不勾）';
    deleteWrap.appendChild(deleteText);
    modal.appendChild(deleteWrap);

    var confirmInput = document.createElement('input');
    confirmInput.type = 'text';
    confirmInput.placeholder = '输入 run 名以确认删除源';
    confirmInput.disabled = true;
    modal.appendChild(field('二次确认（仅删源时需要）', confirmInput));

    deleteBox.addEventListener('change', function () {
      confirmInput.disabled = !deleteBox.checked;
    });

    var note = document.createElement('p');
    note.className = 'muted small';
    note.textContent =
      '服务端会先做容量预检（剩余空间 - 需要 > 总量 20%），不足会返回 409；' +
      '同一资产已有排队/运行中的作业时返回既有作业（幂等）。归档内容按哈希去重，硬链接只传一次。';
    modal.appendChild(note);

    var error = document.createElement('div');
    error.className = 'banner banner-warn';
    error.hidden = true;
    modal.appendChild(error);

    var actions = document.createElement('div');
    actions.className = 'modal-actions';
    var cancel = document.createElement('button');
    cancel.className = 'btn btn-ghost';
    cancel.type = 'button';
    cancel.textContent = '取消';
    var submit = document.createElement('button');
    submit.className = 'btn';
    submit.type = 'button';
    submit.textContent = '开始归档';
    actions.appendChild(cancel);
    actions.appendChild(submit);
    modal.appendChild(actions);

    // 幂等关闭：弹窗被移除过（htmx 换页/重复触发）时再调不能抛错，否则会把后面的点击一起带崩。
    function close() {
      if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
      document.removeEventListener('keydown', onKeydown, true);
    }
    function onKeydown(event) {
      if (event.key === 'Escape' || event.key === 'Esc') close();
    }
    cancel.addEventListener('click', close);
    overlay.addEventListener('click', function (event) { if (event.target === overlay) close(); });
    // 遮罩会挡住整页的点击（position:fixed; inset:0），必须保证随时有一条退出通道：Esc。
    document.addEventListener('keydown', onKeydown, true);

    submit.addEventListener('click', function () {
      if (deleteBox.checked && confirmInput.value.trim() !== runName) {
        error.hidden = false;
        error.textContent = '要删除源目录，必须在二次确认框里输入完整 run 名：' + runName;
        return;
      }
      var payload = {
        asset_id: assetId,
        target_root: rootInput.value.trim(),
        method: method.value,
        verify: verify.value,
        delete_source: deleteBox.checked,
        bwlimit_kbps: bwlimit.value ? Number(bwlimit.value) : null,
        confirm_run_name: confirmInput.value.trim(),
        actor: 'ui'
      };
      submit.disabled = true;
      submit.textContent = '提交中…';
      error.hidden = true;

      function post(url) {
        return fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify(payload)
        });
      }
      post(apiBase() + '/archive/jobs')
        .then(function (res) {
          if (res.status === 404 || res.status === 405) {
            return post(fragBase() + '/archive/jobs');
          }
          return res;
        })
        .then(function (res) {
          return res.json().catch(function () { return {}; }).then(function (body) {
            if (!res.ok) {
              var detail = (body && body.error && (body.error.message || body.error.code)) || ('HTTP ' + res.status);
              throw new Error(detail);
            }
            return body;
          });
        })
        .then(function (body) {
          close();
          window.location.reload();
        })
        .catch(function (err) {
          error.hidden = false;
          error.textContent = '归档请求失败：' + (err && err.message ? err.message : String(err));
          submit.disabled = false;
          submit.textContent = '开始归档';
        });
    });

    document.body.appendChild(overlay);
  }

  function wireArchive(rootNode) {
    var scope = rootNode || document;
    scope.querySelectorAll('[data-tl-archive]').forEach(function (button) {
      if (button.getAttribute('data-tl-wired') === '1') return;
      button.setAttribute('data-tl-wired', '1');
      button.addEventListener('click', function () { openArchiveDialog(button); });
    });
  }

  function wireJobs(rootNode) {
    var scope = rootNode || document;
    scope.querySelectorAll('[data-tl-job-cancel]').forEach(function (button) {
      if (button.getAttribute('data-tl-wired') === '1') return;
      button.setAttribute('data-tl-wired', '1');
      button.addEventListener('click', function () {
        fetch(apiBase() + '/archive/jobs/' + encodeURIComponent(button.getAttribute('data-tl-job-cancel')) + '/cancel', {
          method: 'POST', credentials: 'same-origin'
        }).then(function () { window.location.reload(); });
      });
    });
    scope.querySelectorAll('[data-tl-job-retry]').forEach(function (button) {
      if (button.getAttribute('data-tl-wired') === '1') return;
      button.setAttribute('data-tl-wired', '1');
      button.addEventListener('click', function () {
        fetch(apiBase() + '/archive/jobs/' + encodeURIComponent(button.getAttribute('data-tl-job-retry')) + '/retry', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify({ force_verify: false })
        }).then(function () { window.location.reload(); });
      });
    });
  }

  function enhance(rootNode) {
    localizeTimes(rootNode);
    wireCopy(rootNode);
    wireChartControls(rootNode);
    wireCompare(rootNode);
    wireArchive(rootNode);
    wireJobs(rootNode);
    if (window.TLViewer) window.TLViewer.mountAll(rootNode);
  }

  function boot() {
    enhance(document);
    setInterval(tickElapsed, 1000);
    tickElapsed();
    if (window.htmx) {
      document.body.addEventListener('htmx:afterSwap', function (event) {
        enhance(event.target || document);
      });
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

  window.TLApp = { enhance: enhance, copyText: copyText };
})();
