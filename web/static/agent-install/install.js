const settings = document.querySelector('#settings');
const endpoint = document.querySelector('#endpoint');
const command = document.querySelector('#command');
const download = document.querySelector('#download');
const feedback = document.querySelector('#feedback');

if (location.protocol === 'https:') {
  endpoint.value = location.origin;
  const auto = document.querySelector('#auto-command');
  auto.textContent = auto.textContent.replace('https://trainlive.example.com', location.origin);
}

document.querySelectorAll('[name=arch]').forEach(choice => {
  choice.addEventListener('change', () => {
    const archive = `trainlive-tb-install-linux-${choice.value}-cp312.tar.gz`;
    download.href = archive;
    command.textContent = `tar -xzf ${archive}\ncd trainlive-tb-install\nbash install.sh --config ../setup.json`;
    feedback.textContent = '';
  });
});

settings.addEventListener('submit', event => {
  event.preventDefault();
  if (new URL(endpoint.value).protocol !== 'https:') {
    endpoint.setCustomValidity('请输入 HTTPS 地址。');
    endpoint.reportValidity();
    return;
  }
  const config = {
    endpoint: endpoint.value.trim(),
    node_id: document.querySelector('#node').value.trim(),
    log_root: document.querySelector('#root').value.trim(),
    project: document.querySelector('#project').value.trim(),
    history: document.querySelector('#history').checked ? 'all' : 'new',
  };
  const url = URL.createObjectURL(new Blob([JSON.stringify(config, null, 2) + '\n'], {type: 'application/json'}));
  const file = document.createElement('a');
  file.href = url;
  file.download = 'setup.json';
  file.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

endpoint.addEventListener('input', () => endpoint.setCustomValidity(''));
function bindCopy(button, source, result) {
  document.querySelector(button).addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(source.textContent);
      result.textContent = '已复制';
    } catch {
      result.textContent = '请选中上方命令并复制。';
    }
  });
}

bindCopy('#copy', command, feedback);
bindCopy('#copy-auto', document.querySelector('#auto-command'), document.querySelector('#auto-feedback'));
