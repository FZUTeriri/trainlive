#!/usr/bin/env python3
"""Install an offline TrainLive collector under the current Linux account."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

PACKAGE = 'trainlive-tb-agent==0.3.0'
BUNDLE = Path(__file__).resolve().parent
UNIT = 'trainlive-tb.service'


def systemctl(*args, check=True):
    return subprocess.run(['systemctl', '--user', *args], check=check,
                          stdout=subprocess.DEVNULL, stderr=None if check else subprocess.DEVNULL)


def has_systemd():
    return bool(shutil.which('systemctl')) and systemctl('show-environment', check=False).returncode == 0


def collector_pid(home):
    path = home / 'collector.pid'
    try:
        pid = int(path.read_text())
        if pid <= 1:
            return None
        command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    except (OSError, ValueError):
        return None
    for arg in command[1:-1]:
        executable = Path(os.fsdecode(arg))
        if executable.name == 'trainlive-tb' and executable.is_absolute() and home in executable.parents and b'run' in command:
            return pid
    return None


def stop_local(home):
    pid = collector_pid(home)
    if not pid:
        return
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if collector_pid(home) != pid:
            return
        time.sleep(0.2)
    raise ValueError('旧采集进程仍在退出，请稍后重试。')


def start_local(home, conf_dir):
    if collector_pid(home):
        return
    config_file = conf_dir / 'config.json'
    env = os.environ.copy()
    if json.loads(config_file.read_text(encoding='utf-8')).get('instance_id'):
        env.pop('TRAINLIVE_API_KEY', None)
    with (home / 'collector.log').open('ab') as log:
        child = subprocess.Popen([str(home / 'venv/bin/trainlive-tb'), '--config', str(config_file), 'run'], stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT, start_new_session=True, env=env)
    (home / 'collector.pid').write_text(f'{child.pid}\n')
    time.sleep(1.5)
    if child.poll() is not None:
        raise ValueError(f'采集器启动失败，请查看 {home / "collector.log"}')


def install_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary.write(data)
        staged = Path(temporary.name)
    staged.replace(path)


def write_config(path, config):
    install_file(path, (json.dumps(config, indent=2, ensure_ascii=False) + '\n').encode())


def read_setup(settings, conf_dir):
    if not isinstance(settings, dict):
        raise ValueError('setup.json 必须是 JSON 对象。')
    for key in ('endpoint', 'node_id', 'log_root', 'project'):
        if not isinstance(settings.get(key), str) or not settings[key].strip():
            raise ValueError(f'请在 setup.json 中填写 {key}。')
    root = Path(settings['log_root']).expanduser()
    if not root.is_absolute():
        raise ValueError('log_root 需要绝对路径，也可以使用 ~/ 开头。')
    if settings.get('history', 'new') not in ('new', 'all'):
        raise ValueError('history 只能填 new 或 all。')
    target = conf_dir / 'config.json'
    config = json.loads(target.read_text(encoding='utf-8')) if target.exists() else {}
    endpoint = settings['endpoint'].strip().rstrip('/')
    node = settings['node_id'].strip()
    if config and (config['endpoint'].rstrip('/') != endpoint or config['node_id'] != node):
        raise ValueError('现有安装绑定了其他服务地址或节点 ID，保留原状态以免混用。')
    sources = [item for item in config.get('sources', []) if item['name'] != 'training']
    sources.append(dict(name='training', root=str(root), project=settings['project'].strip(),
                        run_depth=1, history=settings.get('history', 'new')))
    config.update(endpoint=endpoint, node_id=node, sources=sources)
    config.setdefault('state', 'state.sqlite3')
    return config, root


def request_enrollment(endpoint):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(20)
            client.connect('/run/trainlive-machine/agent.sock')
            peer = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
            if struct.unpack('3i', peer)[1] != 0:
                raise ValueError('机器身份服务必须由 root 运行。')
            with client.makefile('rb') as response:
                result = json.loads(response.readline(8192))
    except OSError as error:
        raise ValueError('无法连接机器身份服务，请管理员先绑定这台训练机。') from error
    if result.get('error'):
        raise ValueError(result['error'])
    if result.get('endpoint') != endpoint or result.get('uid') != os.getuid():
        raise ValueError('服务地址或当前用户与机器绑定不符。')
    if not isinstance(result.get('token'), str) or not result['token'].startswith('tlu_'):
        raise ValueError('服务端未返回用户专用上传凭据。')
    return result


def automatic_setup(args, conf_dir):
    endpoint = args.auto.rstrip('/')
    target = conf_dir / 'config.json'
    settings = None
    if target.exists():
        saved = json.loads(target.read_text(encoding='utf-8'))
        if not saved.get('self_enrolled'):
            raise ValueError('此账号已有手动安装。请继续使用原配置升级，保留原训练任务及上传进度。')
        if saved['endpoint'] != endpoint:
            raise ValueError('自动安装地址与已有配置不一致。')
        source = next(item for item in saved['sources'] if item['name'] == 'training')
        settings = dict(endpoint=endpoint, node_id=saved['node_id'], log_root=source['root'],
                        project=source['project'], history=source.get('history', 'new'))
        token_file = conf_dir / saved.get('token_file', 'node.token')
        if token_file.exists():
            return settings, token_file.read_bytes()
    result = request_enrollment(endpoint)
    if settings:
        if (settings['node_id'], settings['project']) != (result['node_id'], result['project']):
            raise ValueError('当前身份与已有节点或项目不一致，已保留本地采集配置。')
    else:
        settings = dict(endpoint=endpoint, node_id=result['node_id'], log_root='~/tensorboard_log/trainlive_runs',
                        project=result['project'], history='new')
    return settings, (result['token'] + '\n').encode()


def credential(path, fallback, required):
    if path.is_file():
        return path.read_bytes()
    if fallback.is_file():
        return fallback.read_bytes()
    if required:
        raise ValueError(f'缺少 {path.name}，请将站点管理员提供的文件放在 setup.json 旁边。')
    return None


def install(args, home, conf_dir):
    setup = args.config.resolve()
    if not args.auto and not args.dynamic and not setup.exists():
        shutil.copyfile(BUNDLE / 'setup.example.json', setup)
        raise ValueError(f'已生成 {setup}，填写后重新执行 bash install.sh。')
    if platform.system() != 'Linux' or sys.version_info[:2] != (3, 12):
        raise ValueError('离线安装包需要 Linux 和 Python 3.12，请在指定的 Python 环境中运行。')
    abi = platform.machine()
    if not (BUNDLE / f'linux-{abi}-cp312').is_file():
        raise ValueError(f'当前机器是 {abi}，请下载对应架构的离线包。')
    fresh_dynamic = False
    if args.dynamic:
        target = conf_dir / 'config.json'
        if target.exists():
            saved = json.loads(target.read_text(encoding='utf-8'))
            if not saved.get('instance_id') or saved['endpoint'] != args.dynamic.rstrip('/'):
                raise ValueError('已有其他身份或服务地址，使用 --profile 新建独立安装。')
            source = next(item for item in saved['sources'] if item['name'] == 'training')
            settings = dict(endpoint=saved['endpoint'], node_id=saved['node_id'], log_root=source['root'],
                            project=source['project'], history=source.get('history', 'new'))
            token = (conf_dir / saved['token_file']).read_bytes()
        else:
            fresh_dynamic = True
            settings = dict(endpoint=args.dynamic, node_id='container',
                            log_root=args.logdir or os.environ.get('TRAINLIVE_LOGDIR') or '~/tensorboard_log/trainlive_runs',
                            project=args.project or os.environ.get('TRAINLIVE_PROJECT') or 'training',
                            history=args.history or os.environ.get('TRAINLIVE_HISTORY') or 'new')
            token = None
    elif args.auto:
        settings, token = automatic_setup(args, conf_dir)
    else:
        settings = json.loads(setup.read_text(encoding='utf-8-sig'))
    config, root = read_setup(settings, conf_dir)
    ca_path = args.ca_file or setup.with_name('trainlive-ca.crt')
    ca = credential(ca_path, conf_dir / (config.get('ca_file') or 'trainlive-ca.crt'), False)
    if args.auto:
        config['self_enrolled'] = True
    elif not args.dynamic:
        if config.get('self_enrolled') or config.get('instance_id'):
            raise ValueError('此账号通过自助方式安装，请使用原安装命令升级。')
        token = credential(setup.with_name('node.token'), conf_dir / config.get('token_file', 'node.token'), True)
    root.mkdir(parents=True, exist_ok=True)
    systemd_available = has_systemd()
    if args.systemd and not systemd_available:
        raise ValueError('此环境没有用户级 systemd，请去掉 --systemd 后重试。')
    use_systemd = systemd_available and not args.no_start
    unit = f'trainlive-tb-{args.profile}.service' if args.profile else UNIT
    unit_path = Path.home() / '.config/systemd/user' / unit
    version_dir = Path(tempfile.mkdtemp(prefix='release-', dir=home))
    version_agent = version_dir / 'bin/trainlive-tb'
    published = home / 'venv'
    prior = None
    old_local = False
    old_unit = False
    old_enabled = False
    supervisor_changed = False
    published_new = False
    committed = False
    files = {conf_dir / 'config.json': None, conf_dir / 'node.token': token,
             home / 'manage.sh': (BUNDLE / 'manage.sh').read_bytes(),
             home / 'manage.py': Path(__file__).read_bytes()}
    config.update(token_file='node.token', ca_file='trainlive-ca.crt' if ca else None)
    if ca:
        files[conf_dir / 'trainlive-ca.crt'] = ca
    if use_systemd:
        unit_content = (BUNDLE / UNIT).read_text()
        if args.dynamic:
            unit_content = unit_content.replace('[Service]', '[Service]\nUnsetEnvironment=TRAINLIVE_API_KEY')
        if args.profile:
            unit_content = unit_content.replace('trainlive-tb/venv/bin/trainlive-tb run',
                f'trainlive-tb/profiles/{args.profile}/venv/bin/trainlive-tb --config %h/.config/trainlive-tb/profiles/{args.profile}/config.json run')
        files[unit_path] = unit_content.encode()
    previous_files = {path: path.read_bytes() if path.exists() else None for path in files}
    try:
        print('1/3 安装离线依赖', flush=True)
        subprocess.run([sys.executable, '-m', 'venv', str(version_dir)], check=True)
        subprocess.run([str(version_dir / 'bin/python'), '-m', 'pip', '--disable-pip-version-check',
                        'install', '--no-index', '--find-links', str(BUNDLE / 'wheelhouse'), PACKAGE], check=True)
        print('2/3 验证服务连接、节点令牌和日志目录', flush=True)
        with tempfile.TemporaryDirectory(dir=conf_dir) as temp:
            stage = Path(temp)
            if ca:
                install_file(stage / 'trainlive-ca.crt', ca)
            if fresh_dynamic:
                command = [str(version_agent), '--config', str(stage / 'config.json'), 'enroll',
                           '--endpoint', settings['endpoint'], '--logdir', str(root), '--project', settings['project'],
                           '--history', settings['history'], '--registration-file', str(conf_dir / 'instance-registration.json')]
                name = args.name or os.environ.get('TRAINLIVE_INSTANCE_NAME')
                if name:
                    command.extend(['--name', name])
                if ca:
                    command.extend(['--ca-file', str(stage / 'trainlive-ca.crt')])
                subprocess.run(command, check=True)
                registered = json.loads((stage / 'config.json').read_text(encoding='utf-8'))
                token = (stage / registered['token_file']).read_bytes()
                config.update(instance_id=registered['instance_id'], node_id=registered['instance_id'])
                files[conf_dir / 'node.token'] = token
            install_file(stage / 'node.token', token)
            write_config(stage / 'config.json', config)
            subprocess.run([str(version_agent), '--config', str(stage / 'config.json'), 'doctor'], check=True)

        old_local = bool(collector_pid(home))
        old_unit = systemd_available and systemctl('is-active', '--quiet', unit, check=False).returncode == 0
        if args.no_start and (old_local or old_unit):
            raise ValueError('已有采集器运行中，升级请执行 bash install.sh，让安装程序重新启动服务。')
        if use_systemd:
            old_enabled = systemctl('is-enabled', '--quiet', unit, check=False).returncode == 0
        if old_unit:
            systemctl('stop', unit)
        if old_local:
            stop_local(home)
        if published.exists() or published.is_symlink():
            backup = version_dir.with_name(version_dir.name + '-previous-venv')
            published.rename(backup)
            prior = backup
        published.symlink_to(version_dir, target_is_directory=True)
        published_new = True
        for path, data in files.items():
            if data is not None:
                install_file(path, data)
        write_config(conf_dir / 'config.json', config)

        print('3/3 保存配置' if args.no_start else '3/3 启动采集器', flush=True)
        if use_systemd:
            supervisor_changed = True
            systemctl('daemon-reload')
            systemctl('enable', '--now', unit)
            time.sleep(1.5)
            systemctl('is-active', '--quiet', unit)
        elif not args.no_start:
            supervisor_changed = True
            start_local(home, conf_dir)
        committed = True
    finally:
        if not committed:
            if supervisor_changed and use_systemd:
                systemctl('stop', unit, check=False)
                if not old_enabled:
                    systemctl('disable', unit, check=False)
            if supervisor_changed and not use_systemd:
                stop_local(home)
            if published_new:
                published.unlink()
                for path, original in previous_files.items():
                    if original is None:
                        path.unlink(missing_ok=True)
                    else:
                        install_file(path, original)
            if prior:
                prior.rename(published)
            if old_unit or supervisor_changed and use_systemd:
                systemctl('daemon-reload', check=False)
            if old_unit:
                systemctl('start', unit, check=False)
            if old_local:
                start_local(home, conf_dir)
            shutil.rmtree(version_dir)
    print(f'安装成功。日志目录：{root}')
    print(f'训练项目：{settings["project"]}')
    print(f'训练页面：{config["endpoint"]}/runs')
    if args.no_start:
        print(f'手动启动：bash {home}/manage.sh start')
    elif use_systemd:
        print(f'检查服务：systemctl --user status {unit}')
    else:
        print(f'检查后台进程：bash {home}/manage.sh status')
        print('重启训练机或重建容器后，用 manage.sh start 重新启动。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=BUNDLE / 'setup.json')
    identity = parser.add_mutually_exclusive_group()
    identity.add_argument('--auto', metavar='HTTPS_URL', help='enroll through the local machine identity service')
    identity.add_argument('--dynamic', metavar='HTTPS_URL', help='register using a personal TrainLive API key')
    parser.add_argument('--profile', default=os.environ.get('TRAINLIVE_PROFILE'), help='separate installation/configuration for a shared home directory')
    parser.add_argument('--logdir')
    parser.add_argument('--project')
    parser.add_argument('--name')
    parser.add_argument('--history', choices=('new', 'all'))
    parser.add_argument('--ca-file', type=Path, help='use an administrator-provided CA certificate')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--no-start', action='store_true')
    mode.add_argument('--systemd', action='store_true')
    mode.add_argument('--manage', choices=('start', 'stop', 'status'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    home = Path.home() / '.local/share/trainlive-tb'
    conf_dir = Path.home() / '.config/trainlive-tb'
    try:
        if args.manage and BUNDLE.parent.name == 'profiles':
            args.profile = BUNDLE.name
        if args.profile:
            if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', args.profile):
                raise ValueError('profile 只能包含小写字母、数字和短横线。')
            home = home / 'profiles' / args.profile
            conf_dir = conf_dir / 'profiles' / args.profile
        home.mkdir(parents=True, exist_ok=True)
        conf_dir.mkdir(parents=True, exist_ok=True)
        import fcntl
        with (home / 'install.lock').open('ab') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.manage:
                if args.manage == 'start':
                    start_local(home, conf_dir)
                elif args.manage == 'stop':
                    stop_local(home)
                pid = collector_pid(home)
                print(f'采集器正在运行，PID {pid}。' if pid else '采集器未运行。')
                return int(args.manage == 'status' and not pid)
            install(args, home, conf_dir)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f'安装未完成：{error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
