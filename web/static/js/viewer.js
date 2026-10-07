/*!
 * trainlive · 只读代码/配置查看器（CodeMirror 6，本地内置 bundle）
 *
 * 安全纪律：文本来源是服务端 **HTML 转义后**的 `<pre>` 内容，这里只读 `textContent`
 * （浏览器自动解码实体），再用 CodeMirror 作为**文本**渲染 —— 全程不 innerHTML，
 * 因此 `</script>`、`<img onerror>` 之类的注入只会显示成字符，不会执行。
 * 编辑能力被显式关闭：`EditorState.readOnly.of(true)` + `EditorView.editable.of(false)`。
 */
(function () {
  'use strict';

  function extensionsFor(CM, language) {
    var ext = [
      CM.lineNumbers(),
      CM.highlightActiveLine(),
      CM.highlightSpecialChars(),
      CM.drawSelection(),
      CM.history(),
      CM.bracketMatching(),
      CM.indentOnInput(),
      CM.foldGutter(),
      CM.highlightSelectionMatches(),
      CM.syntaxHighlighting(CM.defaultHighlightStyle, { fallback: true }),
      CM.indentUnit.of('  '),
      CM.EditorState.tabSize.of(2),
      CM.EditorState.readOnly.of(true),
      CM.EditorView.editable.of(false),
      CM.EditorView.lineWrapping,
      CM.keymap.of([].concat(CM.defaultKeymap, CM.historyKeymap, CM.foldKeymap, CM.searchKeymap))
    ];
    if (language === 'json') ext.push(CM.json());
    else if (language === 'yaml' || language === 'yml') ext.push(CM.yaml());
    return ext;
  }

  function build(pre) {
    var CM = window.TLCodeMirror;
    if (!CM || !CM.EditorView) return;
    var language = (pre.getAttribute('data-lang') || 'text').toLowerCase();
    var text = pre.textContent || '';
    var parent = pre.parentNode;

    var header = document.createElement('div');
    header.className = 'viewer-head';
    var badge = document.createElement('span');
    badge.className = 'badge badge-muted';
    badge.textContent = language.toUpperCase() + ' · 只读';
    header.appendChild(badge);
    var lines = document.createElement('span');
    lines.className = 'muted small';
    lines.textContent = text.split('\n').length + ' 行';
    header.appendChild(lines);
    var copy = document.createElement('button');
    copy.type = 'button';
    copy.className = 'btn btn-xs btn-ghost';
    copy.textContent = '复制全文';
    header.appendChild(copy);

    var state = CM.EditorState.create({ doc: text, extensions: extensionsFor(CM, language) });
    var view = new CM.EditorView({ state: state, parent: parent });

    parent.insertBefore(header, view.dom);
    parent.replaceChild(view.dom, pre);

    copy.addEventListener('click', function () {
      var full = view.state.doc.toString();
      if (window.TLApp) window.TLApp.copyText(full, copy);
    });
  }

  function mountAll(rootNode) {
    var scope = rootNode || document;
    var nodes = scope.querySelectorAll('pre[data-tl-viewer]');
    Array.prototype.forEach.call(nodes, function (pre) {
      if (pre.getAttribute('data-tl-viewer-mounted') === '1') return;
      pre.setAttribute('data-tl-viewer-mounted', '1');
      try {
        build(pre);
      } catch (err) {
        // 降级：保留原始 <pre>（只读、已转义），绝不让页面因此挂掉
        if (window.console) console.warn('viewer failed, fallback to <pre>:', err);
      }
    });
  }

  window.TLViewer = { mountAll: mountAll };

  if (document.readyState !== 'loading') mountAll(document);
})();
