(() => {
  const table = document.querySelector('#tl-instances-list');
  if (!table) return;
  const message = document.querySelector('#tl-instances-message');
  const archived = document.querySelector('#tl-instances-archived');
  const statusNames = {online: '在线', offline: '离线', revoked: '已撤销', archived: '已归档'};
  const api = '/api/v1/user/instances';

  async function request(path, options = {}) {
    const response = await fetch(path, {cache: 'no-store', ...options});
    if (!response.ok) throw new Error(`请求失败（HTTP ${response.status}）`);
    return response.json();
  }

  function element(tag, text) {
    const item = document.createElement(tag);
    if (text !== undefined) item.textContent = text;
    return item;
  }

  function cell(row, text) {
    const item = element('td', text);
    row.appendChild(item);
    return item;
  }

  function button(container, label, action) {
    const item = element('button', label);
    item.type = 'button';
    item.className = 'btn btn-ghost btn-sm';
    item.addEventListener('click', async () => {
      item.disabled = true;
      try { await action(); await refresh(); } catch (error) { message.textContent = error.message; }
      finally { item.disabled = false; }
    });
    container.appendChild(item);
  }

  function change(instance, method, suffix = '', data) {
    return request(`${api}/${encodeURIComponent(instance.instance_id)}${suffix}`, {
      method, headers: {'Content-Type': 'application/json', 'X-TL-Instance-Action': '1'},
      body: data === undefined ? undefined : JSON.stringify(data),
    });
  }

  async function refresh() {
    try {
      const result = await request(`${api}?include_archived=${archived.checked}`);
      table.replaceChildren();
      for (const instance of result.instances) {
        const row = element('tr');
        const identity = cell(row, `${instance.display_name} (${instance.username})`);
        identity.appendChild(element('div', instance.instance_id));
        const host = cell(row, `${instance.hostname} / ${instance.os_user}`);
        host.appendChild(element('div', [instance.architecture, instance.reported_ip, instance.container_id].filter(Boolean).join(' · ')));
        cell(row, statusNames[instance.status] || instance.status);
        cell(row, new Date(instance.last_seen_ms).toLocaleString());
        const runs = cell(row);
        for (const run of instance.runs) {
          const link = element('a', `${run.project} / ${run.run_name} (${run.status})`);
          link.href = `/runs/${encodeURIComponent(run.run_id)}`;
          const line = element('div'); line.appendChild(link); runs.appendChild(line);
        }
        if (!instance.runs.length) runs.textContent = '暂无训练任务';
        const actions = cell(row);
        if (instance.status !== 'archived') {
          button(actions, '重命名', async () => {
            const name = prompt('实例显示名称', instance.display_name);
            if (name && name.trim()) await change(instance, 'PATCH', '', {display_name: name.trim()});
          });
          if (instance.status !== 'revoked') button(actions, '撤销', async () => {
            if (confirm('撤销该实例的上传权限？')) await change(instance, 'POST', '/revoke');
          });
          if (['offline', 'revoked'].includes(instance.status)) button(actions, '归档', async () => {
            if (confirm('归档该实例并关闭上传权限？历史训练记录仍可查看。')) await change(instance, 'DELETE');
          });
        }
        table.appendChild(row);
      }
      message.textContent = result.instances.length ? (result.admin ? '管理员视图' : '') : '暂无训练实例';
    } catch (error) { message.textContent = error.message; }
  }

  archived.addEventListener('change', refresh);
  document.querySelector('#tl-instances-refresh').addEventListener('click', refresh);
  refresh();
})();
