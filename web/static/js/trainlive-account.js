(() => {
  const currentUser = document.querySelector('[data-tl-session-user]');
  const logout = document.querySelector('[data-tl-session-logout]');
  const account = document.querySelector('[data-tl-account]');

  async function request(path, options = {}) {
    const response = await fetch(path, {cache: 'no-store', ...options});
    if (!response.ok) throw new Error(`请求失败（HTTP ${response.status}）`);
    return response.json();
  }

  if (currentUser && logout) {
    request('/api/v1/session').then(session => {
      currentUser.textContent = `账户 · ${session.username}`;
      logout.hidden = false;
    }).catch(() => {});
  }
  if (!account) return;

  const keyUrl = '/api/v1/user/api-keys';
  const headers = {'X-TL-Key-Action': '1', 'Content-Type': 'application/json'};
  const keyList = account.querySelector('[data-tl-key-list]');
  const label = account.querySelector('[data-tl-key-label]');
  const create = account.querySelector('[data-tl-key-create]');
  const status = account.querySelector('[data-tl-key-status]');
  const once = account.querySelector('[data-tl-key-once]');
  const keyValue = account.querySelector('[data-tl-key-value]');
  const date = value => value == null ? '—' : new Date(value).toLocaleString();

  async function refresh() {
    const {keys} = await request(keyUrl);
    keyList.replaceChildren();
    if (!keys.length) {
      const cell = keyList.insertRow().insertCell();
      cell.colSpan = 5;
      cell.textContent = '还没有 API Key';
    }
    for (const key of keys) {
      const row = keyList.insertRow();
      for (const text of [key.label, date(key.issued_at_ms), date(key.last_used_at_ms), key.enabled ? '启用' : '已撤销']) {
        row.insertCell().textContent = text;
      }
      const actions = row.insertCell();
      if (!key.enabled) continue;
      const revoke = document.createElement('button');
      revoke.type = 'button';
      revoke.className = 'btn btn-xs';
      revoke.textContent = '撤销';
      revoke.addEventListener('click', async () => {
        if (!window.confirm('撤销此 API Key 后，使用它注册的实例会停止上传。继续撤销？')) return;
        revoke.disabled = true;
        try {
          await request(`${keyUrl}/${encodeURIComponent(key.key_id)}`, {method: 'DELETE', headers});
          status.textContent = 'API Key 已撤销';
          await refresh();
        } catch (error) {
          status.textContent = error.message;
          revoke.disabled = false;
        }
      });
      actions.append(revoke);
    }
  }

  create.addEventListener('click', async () => {
    create.disabled = true;
    try {
      const key = await request(keyUrl, {method: 'POST', headers, body: JSON.stringify({label: label.value.trim()})});
      keyValue.value = key.token;
      once.hidden = false;
      status.textContent = 'API Key 已创建';
      await refresh();
    } catch (error) {
      status.textContent = error.message;
    } finally {
      create.disabled = false;
    }
  });
  account.querySelector('[data-tl-key-copy]').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(keyValue.value);
      status.textContent = 'API Key 已复制';
    } catch {
      keyValue.select();
      status.textContent = '请手动复制选中的 API Key';
    }
  });
  refresh().catch(error => {
    keyList.replaceChildren();
    status.textContent = error.message;
  });
})();
