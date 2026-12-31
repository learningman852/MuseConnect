"""Local Docker Compose NAS upgrade, read-only unless --apply is specified."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

SERVICE = "muse-connect"
BROWSER = "muse-browser"
PROFILES = "browser-profiles"
PROFILE_TARGET = "/home/seluser/browser-profiles"
LOGIN_NETWORK = "muse-stage-login"
PROJECT = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
TARGET = "/app/data"
DB = "muse_connect.db"
KEY = "muse-cli/profiles.key"
SOURCE = "account-proxy/source.enc"
CODE = {"/app/src", "/app/src/muse_connect", "/app/src/muse_connect/web/static",
        "/app/.venv/lib/python3.11/site-packages/muse_connect"}


class Blocked(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Blocked(message)


def docker(*args, stdin=None):
    result = subprocess.run(["docker", *args], input=stdin, capture_output=True, text=True, encoding="utf-8")
    operation = args[0]
    if operation == 'compose':
        action = next((arg for arg in args if arg in ('config', 'ps', 'up', 'down', 'exec')), '')
        operation = f'compose {action}'.strip()
    require(result.returncode == 0, f"Docker {operation} 执行失败（退出码 {result.returncode}），请核对本地日志。")
    return result.stdout.strip()


def environment(info):
    return dict(item.split('=', 1) for item in info['Config']['Env'] if '=' in item)


def running():
    ids = docker('ps', '-q', '--no-trunc').splitlines()
    return json.loads(docker('inspect', *ids)) if ids else []


def check_instances(containers, expected, env):
    apps = set()
    pattern = re.compile(r'(?<![0-9])([0-9]{5,}):[A-Za-z0-9_-]{25,}')
    bots = set(pattern.findall(str(env)))
    for item in containers:
        labels = item['Config'].get('Labels') or {}
        name = item['Name'].lstrip('/')
        image = item['Config']['Image'].split('/')[-1].split(':')[0]
        require(image != 'watchtower' and name != 'watchtower', '请先暂停 Watchtower。')
        if labels.get(SERVICE_LABEL) == SERVICE or name == SERVICE or image in (SERVICE, 'museconnect'):
            apps.add(item['Id'])
        if item['Id'] != expected:
            require(not bots.intersection(pattern.findall(str(item['Config']['Env']))),
                    '其他运行容器使用了相同的 Telegram Bot。')
    require(apps == ({expected} if expected else set()), '未能确认唯一运行实例，禁止双开。')


def check_writers(containers, data, app, browser):
    for item in containers:
        if item['Id'] in (app, browser):
            continue
        for mount in item.get('Mounts', []):
            if not mount.get('RW') or not mount.get('Source'):
                continue
            source = Path(mount['Source']).resolve()
            require(not source.is_relative_to(data), '其他运行容器可写入现用数据或子目录，请先排查共享挂载。')
            require(not data.is_relative_to(source), '其他运行容器有数据父目录的可写共享挂载，请先隔离再升级。')


def browser_idle(container, *, wait=False):
    deadline = time.monotonic() + (60 if wait else 0)
    while True:
        status = json.loads(docker('exec', container, 'curl', '--noproxy', '*', '-fsS', '--max-time', '5',
                                   'http://127.0.0.1:4444/status'))['value']
        nodes = status.get('nodes') or []
        require(not any(slot.get('session') is not None for node in nodes for slot in node.get('slots', [])),
                '登录浏览器正在使用，请稍后再试。')
        if status.get('ready') is True and nodes and all(node.get('slots') for node in nodes):
            return
        require(time.monotonic() < deadline, '登录浏览器未就绪。')
        time.sleep(1)


def browser_plan(containers, networks, data, env, config):
    matches = []
    for item in containers:
        for name, endpoint in item['NetworkSettings']['Networks'].items():
            if name in networks and (item['Name'] == '/' + BROWSER or BROWSER in (endpoint.get('Aliases') or [])):
                matches.append(item)
                break
    if not matches:
        require(BROWSER not in config['services'] and env.get('MUSE_BROWSER_LOGIN') not in ('embedded', 'docker')
                and not (data / PROFILES).exists(), '找不到当前服务使用的登录浏览器。')
        return None
    require(len(matches) == 1, '同一网络存在多个登录浏览器。')
    info = matches[0]
    host = info['HostConfig']
    settings = info['Config']
    require(env.get('MUSE_BROWSER_LOGIN', 'auto') in ('', 'auto', 'embedded')
            and not any(env.get(key) for key in ('MUSE_BROWSER_DRIVER_URL', 'MUSE_BROWSER_VNC_ADDR', 'MUSE_BROWSER_VNC_PASSWORD')),
            '非默认登录浏览器或自定义连接参数，需要人工核对。')
    require(not host.get('PortBindings') and not host.get('Privileged') and not host.get('CapAdd')
            and host['RestartPolicy']['Name'] != 'always' and settings['User'] == '1200',
            '浏览器有额外端口、权限或重启设置，需要人工核对。')
    labels = settings.get('Labels') or {}
    if BROWSER in config['services'] or labels.get(PROJECT):
        require(BROWSER in config['services'] and labels.get(PROJECT) == config['name']
                and labels.get(SERVICE_LABEL) == BROWSER, '浏览器不属于现用 Compose 项目。')
    require(settings['Image'].startswith('selenium/standalone-chromium:') or (
        settings['Image'] == info['Image'] and labels.get(SERVICE_LABEL) == BROWSER
        and config['services'].get(BROWSER, {}).get('image') == info['Image']), '无法识别浏览器镜像。')
    mounts = info['Mounts']
    directory = data / PROFILES
    if BROWSER in config['services']:
        declared = config['services'][BROWSER].get('volumes', [])
        require(len(declared) == len(mounts) and (not declared or (
            declared[0].get('type') == 'bind' and declared[0].get('target') == PROFILE_TARGET
            and not declared[0].get('read_only') and directory.is_dir()
            and Path(declared[0]['source']).resolve() == directory
        )), '浏览器实际挂载与 Compose 不一致。')
    if mounts:
        mount = mounts[0]
        require(len(mounts) == 1 and mount['Destination'] == PROFILE_TARGET and mount['Type'] == 'bind'
                and mount['RW'] and directory.is_dir() and not directory.is_symlink()
                and directory.samefile(mount['Source']), '浏览器挂载未指向现用 data 的独立可写目录。')
    browser_idle(info['Id'])
    require(docker('exec', info['Id'], 'id', '-u') == '1200' and docker('exec', info['Id'], 'id', '-g') == '1201',
            '登录浏览器 UID/GID 与预期不符。')
    options = environment(info)
    allowed = {'SE_START_NO_VNC': 'false', 'SE_VNC_NO_PASSWORD': 'true', 'SE_SCREEN_WIDTH': '1024',
               'SE_SCREEN_HEIGHT': '768', 'SE_NODE_MAX_SESSIONS': '1', 'SE_ENABLE_TRACING': 'false'}
    require(all(options.get(key) == value for key, value in allowed.items()) and not options.get('SE_VNC_PASSWORD'),
            '非标准 Selenium 登录配置，需要人工核对。')
    for key in ('SE_NODE_SESSION_TIMEOUT', 'SE_SESSION_REQUEST_TIMEOUT'):
        require(options.get(key, '').isdigit(), '浏览器超时配置无效。')
        allowed[key] = options[key]
    current = directory.stat() if mounts else None
    if not current or (current.st_uid, current.st_gid, current.st_mode & 0o777) != (1200, 1201, 0o700):
        print('旧浏览器目录缺失或权限不符，仅在新副本中创建或修正。')
    env['MUSE_BROWSER_LOGIN'] = 'embedded'
    service = {
        'image': info['Image'], 'pull_policy': 'never', 'restart': 'unless-stopped',
        'shm_size': host['ShmSize'], 'mem_limit': host['Memory'], 'environment': allowed,
        'networks': {LOGIN_NETWORK: {}},
        'volumes': [{'type': 'bind', 'source': str(directory), 'target': PROFILE_TARGET,
                     'bind': {'create_host_path': False}}],
        'healthcheck': {'test': ['CMD', 'curl', '--noproxy', '*', '-fsS', 'http://127.0.0.1:4444/status'],
                        'interval': '5s', 'timeout': '5s', 'retries': 18},
    }
    return info['Id'], service


def inventory(data):
    require((data / DB).is_file(), "未找到主数据库，拒绝创建空实例。")
    paths = [data / DB, *sorted((data / "profiles").glob("*/" + DB))]
    counts = []
    for path in paths:
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / DB
            for suffix in ("", "-wal", "-journal"):
                part = Path(str(path) + suffix)
                if part.exists():
                    shutil.copyfile(part, str(snapshot) + suffix)
            with contextlib.closing(sqlite3.connect(snapshot)) as database:
                require(database.execute("PRAGMA quick_check").fetchone() == ("ok",), "数据库完整性检查失败。")
                version = database.execute("PRAGMA user_version").fetchone()[0]
                require(version in (1, 2), "仅支持数据库版本 1 或 2。")
                row = database.execute("SELECT value FROM kv_state WHERE key='console:muse_profiles:v1'").fetchone()
                accounts = json.loads(row[0]) if row else {"default": {}}
                require(isinstance(accounts, dict) and "default" in accounts, "账号记录无效。")
                if len(accounts) > 1 or (data / SOURCE).exists():
                    require((data / KEY).is_file() and (data / KEY).stat().st_size == 44,
                            "缺少有效 profiles.key，禁止升级。")
                groups = tuple(database.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                               for table in ("group_chats", "group_members", "group_messages", "group_output_bindings"))
                counts.append((str(path.relative_to(data)), sorted(accounts), groups))
    print(f"数据库 {len(counts)} 个，主库账号记录 {len(counts[0][1])}，群聊/成员/消息/绑定 {counts[0][2]}，"
          f"密钥 {'存在' if (data / KEY).is_file() else '未使用'}，加密代理源 {'存在' if (data / SOURCE).is_file() else '无'}")
    return counts


def discover(root, image):
    staged = (root / 'compose.json').is_file()
    command = ["compose", "--project-directory", str(root)]
    if staged:
        require(re.fullmatch(r'muse-stage-[a-z0-9_-]+', root.name) and not (root / 'docker-compose.yml').exists(),
                '无法确认运行代次，不能混用两种 Compose 项目。')
        files = [root / 'compose.json']
        command.extend(['-p', root.name])
    else:
        require((root / '.env').is_file(), "部署目录缺少 .env。")
        files = [root / 'docker-compose.yml']
        if (root / 'docker-compose.override.yml').exists():
            files.append(root / 'docker-compose.override.yml')
    require(all(path.is_file() and not path.is_symlink() for path in files), "找不到可信的旧 Compose 文件。")
    for path in files:
        command.extend(["-f", str(path)])
    config = json.loads(docker(*command, "config", "--format", "json"))
    old = docker(*command, "ps", "-q", SERVICE)
    require(old and len(old.splitlines()) == 1, "需要唯一运行中的旧服务。")
    info = json.loads(docker("inspect", old))[0]
    old = info['Id']
    labels = info['Config']['Labels']
    require(labels.get(SERVICE_LABEL) == SERVICE and labels.get(PROJECT) == config.get('name')
            and labels.get(PROJECT + '.working_dir') == str(root)
            and labels.get(PROJECT + '.config_files') == ','.join(map(str, files)),
            '运行容器与指定 Compose 项目、目录或配置文件不匹配。')
    if not staged:
        files.append(root / '.env')
    require(info["State"]["Running"] and info['HostConfig']['RestartPolicy']['Name'] != 'always',
            "旧容器必须运行，重启策略不能为 always。")
    service = config["services"][SERVICE]
    env = service["environment"]
    live = environment(info)
    containers = running()
    check_instances(containers, old, live)
    require(all(str(values.get('MUSE_CONNECT_MOCK', '')).lower() in ('', 'false', 'off', 'no', '0')
                for values in (env, live)), '禁止从模拟实例升级。')
    if staged:
        require(docker('image', 'inspect', '--format', '{{.Id}}', service['image']) == info['Image'],
                '现用镜像标签与运行容器不一致，先按镜像 ID 核对。')
        require(all(live.get(key) == value for key, value in env.items()), '现用 Compose 与运行环境不一致。')
    require(env.get('MUSE_CONNECT_DATA_DIR', TARGET) == live.get('MUSE_CONNECT_DATA_DIR', TARGET) == TARGET,
            "不支持自定义容器数据路径。")
    require(all((env.get(key) or '') == (live.get(key) or '') for key in env.keys() | live.keys()
                if key.startswith(('TELEGRAM_', 'AIRPORT_', 'ACCOUNT_PROXY_', 'SINGBOX_', 'MUSE_COOKIE', 'ADMIN_TOKEN'))),
            "实际账号、Bot 或代理配置与 Compose 不一致。")
    require(not any(service.get(key) for key in ('command', 'entrypoint', 'network_mode', 'volumes_from', 'secrets', 'configs', 'user', 'deploy')),
            "自定义命令、网络或额外挂载需要人工核对。")
    for key in ('command', 'entrypoint', 'network_mode', 'volumes_from', 'secrets', 'configs', 'user', 'deploy'):
        if not service.get(key):
            service.pop(key, None)
    mounts = {mount['Destination']: mount for mount in info['Mounts']}
    volumes = {volume['target']: volume for volume in service.get('volumes', [])}
    require(TARGET in mounts and mounts.keys() == volumes.keys(), "实际挂载与 Compose 不符。")
    for target, mount in mounts.items():
        volume = volumes[target]
        require(mount['Type'] == volume['type'] == 'bind' and Path(mount['Source']).exists()
                and Path(mount['Source']).samefile(volume['source']), "仅支持与配置一致的本地 bind 挂载。")
        if target in CODE:
            print(f"新版使用镜像内代码，移除旧源码挂载 {target}")
            del volumes[target]
        elif target != TARGET:
            require(not target.startswith((TARGET + '/', '/app/src/', '/app/.venv/')) and target not in ('/', '/app', '/app/.venv')
                    and not mount['RW'] and volume.get('read_only'), "额外挂载须只读，不能覆盖程序或数据子目录。")
            print(f"沿用只读挂载 {target}")
    data = Path(mounts[TARGET]['Source']).resolve()
    require(data != root and not root.is_relative_to(data), '数据挂载包含部署目录，拒绝升级。')
    require(mounts[TARGET]['RW'] and not volumes[TARGET].get('read_only'), "数据目录不可写。")
    require(not staged or (data == root / 'data' and not (root / 'data').is_symlink()), '运行代次的数据目录不匹配。')
    require(1 <= len((env.get('ADMIN_USERNAME') or '').strip()) <= 64
            and 12 <= len(env.get('ADMIN_PASSWORD') or '') <= 256,
            '请先设置 ADMIN_USERNAME（1–64 字符）和 ADMIN_PASSWORD（12–256 字符）。')
    require(not env.get('PYTHONPATH'), "请先核对旧 PYTHONPATH 源码注入。")
    for key in ('AIRPORT_SUBSCRIPTION_FILE', 'ACCOUNT_PROXY_EXTRA_NODES_FILE'):
        path = env.get(key)
        if path:
            require(path in volumes or (path.startswith(TARGET + '/') and (data / path[len(TARGET) + 1:]).is_file()),
                    f'{key} 未对应已核对的文件挂载。')
    if (data / SOURCE).exists() or env.get('ACCOUNT_PROXY_NODES') or env.get('AIRPORT_SUBSCRIPTION_FILE') or env.get('AIRPORT_SUBSCRIPTION_URL'):
        binary = env.get('SINGBOX_BIN') or 'sing-box'
        require(any(target == binary or (binary == 'sing-box' and target.endswith('/sing-box')) for target in volumes),
                "代理启用但未找到对应的只读 sing-box 挂载。")
    networks = {}
    for name in service['networks']:
        actual = config['networks'][name]['name']
        require(actual in info['NetworkSettings']['Networks'], "网络与旧容器不一致。")
        networks[name] = {'external': True, 'name': actual}
    browser = browser_plan(containers, {network['name'] for network in networks.values()}, data, env, config)
    old_browser = None
    services = {SERVICE: service}
    if browser:
        old_browser, services[BROWSER] = browser
        if LOGIN_NETWORK in networks:
            require(staged and BROWSER in config['services'] and not config['networks'][LOGIN_NETWORK].get('external'),
                    '专用登录网络名称冲突。')
        networks[LOGIN_NETWORK] = {}
        service['networks'][LOGIN_NETWORK] = {}
        print('登录浏览器已空闲，候选项目使用独立网络和新副本的可写 Profile 挂载。')
    check_writers(containers, data, old, old_browser)
    for field in ('depends_on', 'build', 'container_name', 'pull_policy', 'env_file', 'healthcheck'):
        service.pop(field, None)
    service['image'] = docker('image', 'inspect', '--format', '{{.Id}}', image)
    require(service['image'].startswith('sha256:'), '无法锁定候选镜像。')
    service['pull_policy'] = 'never'
    service['volumes'] = list(volumes.values())
    service['restart'] = 'unless-stopped'
    env['MUSE_RECOVERY_OWNER'] = 'external'
    env['MUSE_CONNECT_STATIC_DIR'] = '/app/src/muse_connect/web/static'
    print(f"旧目录 {root}，数据挂载 {data} -> {TARGET}，内置自动换线锁定，仅允许告警。")
    return old, data, files, {'services': services, 'networks': networks}, old_browser


MIGRATE = """
import asyncio, json
from pathlib import Path
from cryptography.fernet import Fernet
from muse_connect.store import StateStore
from muse_connect.web.telegram_control import TelegramControl
async def main():
    data = Path('/app/data')
    for path in [data/'muse_connect.db', *sorted((data/'profiles').glob('*/muse_connect.db'))]:
        store = StateStore(path)
        try:
            await store.initialize()
            records = json.loads(await store.get_kv('console:muse_profiles:v1') or '{}')
            for key, record in records.items():
                if key != 'default':
                    Fernet((data/'muse-cli/profiles.key').read_bytes()).decrypt(record['credential'].encode()).decode()
        finally:
            await store.close()
    source = data/'account-proxy/source.enc'
    if source.exists():
        json.loads(Fernet((data/'muse-cli/profiles.key').read_bytes()).decrypt(source.read_bytes()))
asyncio.run(main())
"""


def check_output_mode(mode):
    require(mode & 0o777 == 0o700, '请使用权限为 700 的私有快照父目录。')


def check_tree(data, output):
    require(output.is_dir(), '快照父目录不存在。')
    if os.name == 'posix':
        check_output_mode(output.stat().st_mode)
    require(not output.is_relative_to(data), "快照不能在原数据目录中。")
    size = 0
    def fail_scan(error):
        raise Blocked('无法完整读取数据目录，请检查权限。') from error

    for directory, folders, files in os.walk(data, onerror=fail_scan):
        for name in folders + files:
            path = Path(directory) / name
            require(not path.is_symlink() and (path.is_dir() or path.is_file()), "数据含软链接或特殊文件，需要人工备份。")
            size += path.stat().st_size
    minimum = size * 2 + 256 * 1024**2
    free = shutil.disk_usage(output).free
    print(f'数据 {size} 字节，最低空间 {minimum} 字节，可用 {free} 字节。')
    require(free >= minimum, "空间不足，需要两份数据副本及 256 MiB 余量。")


def candidate_config(config, stage, *, dry_run):
    candidate = stage / 'data'
    service = config['services'][SERVICE]
    for volume in service['volumes']:
        if volume['target'] == TARGET:
            volume['source'] = str(candidate)
    browser = config['services'].get(BROWSER)
    if browser:
        browser['volumes'][0]['source'] = str(candidate / PROFILES)
    content = json.dumps(config, ensure_ascii=False).replace('$', '$$')
    compose = stage / 'compose.json'
    if not dry_run:
        compose.write_text(content, encoding='utf-8')
        compose.chmod(0o600)
    command = ['compose', '--project-directory', str(stage.parent if dry_run else stage), '-p', stage.name,
               '-f', '-' if dry_run else str(compose)]
    output = docker(*command, 'config', '--format', 'json', stdin=content if dry_run else None)
    services = json.loads(output)['services']
    require(services.keys() == config['services'].keys(), '候选服务集合发生变化。')
    resolved = services[SERVICE]
    if browser:
        checked = services[BROWSER]
        mounts = checked['volumes']
        require(len(mounts) == 1 and mounts[0]['type'] == 'bind' and not mounts[0].get('read_only')
                and mounts[0]['target'] == PROFILE_TARGET and mounts[0]['source'] == str(candidate / PROFILES)
                and checked['image'] == browser['image'] and checked['environment'] == browser['environment']
                and set(checked['networks']) == {LOGIN_NETWORK} and LOGIN_NETWORK in resolved['networks']
                and not checked.get('ports'), '浏览器挂载、网络或镜像二次解析不符。')
    def mounts_for(app):
        return {item['target']: (item['source'], item['type'], item.get('read_only', False))
                for item in app['volumes']}

    resolved_mounts = mounts_for(resolved)
    require(resolved_mounts == mounts_for(service)
            and resolved_mounts[TARGET] == (str(candidate), 'bind', False) and resolved['environment'] == service['environment']
            and resolved['image'] == service['image'], '新版 Compose 二次解析后的挂载、环境或镜像不符。')
    return command


def upgrade(root, image, output, apply):
    require(not os.getenv('DOCKER_HOST', '').startswith(('tcp:', 'ssh:')), '仅支持本机 Docker。')
    require(docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}').startswith('unix://'),
            '仅支持本机 Unix socket，禁止远程 Docker。')
    old, data, files, config, old_browser = discover(root, image)
    check_tree(data, output)
    inventory(data)
    candidate_config(config, output / 'muse-stage-dry-run', dry_run=True)
    if not apply:
        print('DRY-RUN 通过。未停服、未创建快照或容器。密钥解密在正式切换前断网验证。')
        return
    require(os.name == 'posix' and os.geteuid() == 0, '正式升级需要在 NAS 本机以 root 执行。')
    import fcntl

    with (root / '.nas-upgrade.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = discover(root, image)
        candidate_config(current[3], output / 'muse-stage-dry-run', dry_run=True)
        require(current == (old, data, files, config, old_browser), '预检后配置或实例发生变化。')
        switch(root, output, old, data, files, config, old_browser)


def prepare_copy(candidate, browser):
    profiles = candidate / PROFILES
    if browser:
        profiles.mkdir(mode=0o700, exist_ok=True)
    for path in [candidate, *candidate.rglob('*')]:
        if browser and path.is_relative_to(profiles):
            os.chown(path, 1200, 1201)
            path.chmod(0o700 if path.is_dir() else 0o600 | (path.stat().st_mode & 0o100))
        else:
            os.chown(path, 10001, 10001)


def stopped(container):
    return docker('inspect', '--format', '{{.State.Running}}', container) == 'false'


def switch(root, output, old, data, files, config, old_browser=None):
    stage = Path(tempfile.mkdtemp(prefix='muse-stage-', dir=output))
    candidate = stage / 'data'
    snapshot = stage / 'snapshot'
    snapshot.mkdir(mode=0o700)
    for path in files:
        shutil.copy2(path, snapshot / path.name)
    previous = json.loads(docker('inspect', old))[0]
    rollback = {'previous_root': str(root), 'app_id': old, 'browser_id': old_browser,
                'previous_image': previous['Image'],
                'candidate_images': {name: item['image'] for name, item in config['services'].items()}}
    (stage / 'rollback.json').write_text(json.dumps(rollback), encoding='utf-8')
    (stage / 'rollback.json').chmod(0o600)
    service = config['services'][SERVICE]
    command = candidate_config(config, stage, dry_run=False)
    print(f'升级目录 {stage}，原容器 {old}，请妥善保存。', flush=True)
    started = False
    containers = running()
    check_instances(containers, old, service['environment'])
    check_writers(containers, data, old, old_browser)
    if old_browser:
        browser_idle(old_browser)
    try:
        docker('stop', '-t', '60', old)
        require(stopped(old), '旧容器未停止。')
        if old_browser:
            browser_idle(old_browser)
            docker('stop', '-t', '60', old_browser)
            require(stopped(old_browser), '旧浏览器未停止。')
        containers = running()
        check_instances(containers, None, service['environment'])
        check_writers(containers, data, None, None)
        check_tree(data, output)
        before = inventory(data)
        shutil.copytree(data, snapshot / 'data')
        shutil.copytree(snapshot / 'data', candidate)
        prepare_copy(candidate, old_browser)
        docker('run', '--rm', '-i', '--network', 'none', '--pull', 'never', '--mount',
               f'type=bind,src={candidate},dst={TARGET}', '--entrypoint', 'python', service['image'], '-', stdin=MIGRATE)
        require(inventory(candidate) == before, '迁移后账号或群聊数量不符。')
        require(stopped(old) and (not old_browser or stopped(old_browser)), '外部程序重新启动了旧容器。')
        started = True
        up = [*command, 'up', '-d', '--no-build', '--wait', '--wait-timeout', '180']
        if old_browser:
            docker(*up, BROWSER)
            new_browser = docker(*command, 'ps', '-q', BROWSER)
            browser_idle(new_browser, wait=True)
            docker('exec', new_browser, 'test', '-w', PROFILE_TARGET)
            require(stopped(old_browser), '旧浏览器已被外部程序启动。')
        check_instances(running(), None, service['environment'])
        docker(*up, SERVICE)
        new = docker(*command, 'ps', '-q', SERVICE)
        require(new and len(new.splitlines()) == 1, '无法确认新版服务。')
        new = json.loads(docker('inspect', new))[0]['Id']
        check_instances(running(), new, service['environment'])
        ready = docker(*command, 'exec', '-T', SERVICE, 'curl', '--noproxy', '*', '-fsS', '--max-time', '10',
                       'http://127.0.0.1:8080/readyz')
        health = json.loads(ready)
        require(health.get('ok') is True and health.get('db') == 'ok', '新版数据库未就绪。')
        print('升级成功。请验证账号、Bot、代理及群聊。不要再启动旧项目。')
    except BaseException:
        if started:
            try:
                docker(*command, 'down', '--timeout', '60')
                require(not docker(*command, 'ps', '-q'), '新版项目仍有运行中的容器。')
            except BaseException:
                raise Blocked('无法确认新版已停止，禁止双开。请手动停新版再启动原容器。') from None
        try:
            check_instances(running(), None if stopped(old) else old, service['environment'])
            if old_browser and stopped(old_browser):
                docker('start', old_browser)
            if stopped(old):
                docker('start', old)
        except Exception:
            raise Blocked(f'自动恢复旧容器失败。确认新版已停止后，请手动启动 {old}。') from None
        print('升级失败，已重新启动旧容器，原数据未被新版写入。')
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--image', help='本机已构建的新版镜像')
    parser.add_argument('--output', type=Path, help='独立快照父目录，默认旧项目同级')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--dry-run', action='store_true')
    parser.add_argument('--offline', action='store_true', help='仅检查目录内 data 副本，不访问 Docker')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.offline:
            require(not args.apply, '离线模式禁止执行升级。')
            inventory(root / 'data')
            print('DRY-RUN 离线检查通过，未验证 Docker 挂载、镜像或解密。')
        else:
            require(args.image and not args.image.startswith('-'), '请指定本地镜像 --image。')
            upgrade(root, args.image, (args.output or root.parent).resolve(), args.apply)
    except Blocked as error:
        parser.exit(1, f'阻止升级：{error}\n')
    except Exception as error:
        parser.exit(1, f'检查失败：{type(error).__name__}，请核对本地权限、数据与 Compose 配置。\n')


if __name__ == '__main__':
    main()
