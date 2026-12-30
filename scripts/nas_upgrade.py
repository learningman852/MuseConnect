"""Local Docker Compose NAS upgrade, read-only unless --apply is specified."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

SERVICE = "muse-connect"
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
    require(result.returncode == 0, f"Docker {args[0]} 执行失败，请核对本地日志。")
    return result.stdout.strip()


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
    require((root / '.env').is_file(), "部署目录缺少 .env。")
    files = [root / 'docker-compose.yml']
    if (root / 'docker-compose.override.yml').exists():
        files.append(root / 'docker-compose.override.yml')
    require(all(path.is_file() for path in files), "找不到旧 Compose 文件。")
    command = ["compose", "--project-directory", str(root)]
    for path in files:
        command.extend(["-f", str(path)])
    config = json.loads(docker(*command, "config", "--format", "json"))
    old = docker(*command, "ps", "-q", SERVICE)
    require(old and len(old.splitlines()) == 1, "需要唯一运行中的旧服务。")
    info = json.loads(docker("inspect", old))[0]
    require(info["State"]["Running"] and info['HostConfig']['RestartPolicy']['Name'] != 'always',
            "旧容器必须运行，重启策略不能为 always。")
    service = config["services"][SERVICE]
    env = service["environment"]
    live = dict(item.split('=', 1) for item in info["Config"]["Env"] if '=' in item)
    require(env.get('MUSE_CONNECT_DATA_DIR', TARGET) == live.get('MUSE_CONNECT_DATA_DIR', TARGET) == TARGET,
            "不支持自定义容器数据路径。")
    require(all(env.get(key) == value for key, value in live.items()
                if key.startswith(('TELEGRAM_', 'AIRPORT_', 'ACCOUNT_PROXY_', 'SINGBOX_', 'MUSE_COOKIE', 'ADMIN_TOKEN'))
                and value), "实际账号、Bot 或代理配置与 Compose 不一致。")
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
    require((data / 'console-admin.json').is_file() or 12 <= len(env.get('ADMIN_PASSWORD') or '') <= 256,
            "请先设置 ADMIN_PASSWORD（12–256 字符）。")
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
    return old, data, files, {'services': {SERVICE: service}, 'networks': networks}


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


def check_tree(data, output):
    require(not output.is_relative_to(data), "快照不能在原数据目录中。")
    size = 0
    for path in data.rglob('*'):
        require(not path.is_symlink() and (path.is_dir() or path.is_file()), "数据含软链接或特殊文件，需要人工备份。")
        size += path.stat().st_size
    require(shutil.disk_usage(output).free > size * 2 + 256 * 1024**2, "空间不足，需要两份数据副本及 256 MiB 余量。")


def candidate_config(config, stage, *, dry_run):
    candidate = stage / 'data'
    service = config['services'][SERVICE]
    for volume in service['volumes']:
        if volume['target'] == TARGET:
            volume['source'] = str(candidate)
    content = json.dumps(config, ensure_ascii=False).replace('$', '$$')
    compose = stage / 'compose.json'
    if not dry_run:
        compose.write_text(content, encoding='utf-8')
        compose.chmod(0o600)
    command = ['compose', '--project-directory', str(stage.parent if dry_run else stage), '-p', stage.name,
               '-f', '-' if dry_run else str(compose)]
    output = docker(*command, 'config', '--format', 'json', stdin=content if dry_run else None)
    resolved = json.loads(output)['services'][SERVICE]
    resolved_mounts = {item['target']: item['source'] for item in resolved['volumes']}
    require(resolved_mounts == {item['target']: item['source'] for item in service['volumes']}
            and resolved_mounts[TARGET] == str(candidate) and resolved['environment'] == service['environment']
            and resolved['image'] == service['image'], '新版 Compose 二次解析后的挂载、环境或镜像不符。')
    return command


def upgrade(root, image, output, apply):
    require(not os.getenv('DOCKER_HOST', '').startswith(('tcp:', 'ssh:')), '仅支持本机 Docker。')
    require(docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}').startswith('unix://'),
            '仅支持本机 Unix socket，禁止远程 Docker。')
    old, data, files, config = discover(root, image)
    check_tree(data, output)
    inventory(data)
    if not apply:
        candidate_config(config, output / 'muse-stage-dry-run', dry_run=True)
        print('DRY-RUN 通过。未停服、未创建快照或容器。密钥解密在正式切换前断网验证。')
        return
    require(os.name == 'posix' and os.geteuid() == 0, '正式升级需要在 NAS 本机以 root 执行。')
    import fcntl

    with (root / '.nas-upgrade.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(docker('inspect', '--format', '{{.State.Running}}', old) == 'true', '旧容器已停止。')
        switch(root, output, old, data, files, config)


def switch(root, output, old, data, files, config):
    stage = Path(tempfile.mkdtemp(prefix='muse-stage-', dir=output))
    candidate = stage / 'data'
    snapshot = stage / 'snapshot'
    snapshot.mkdir(mode=0o700)
    for path in [*files, root / '.env']:
        shutil.copy2(path, snapshot / path.name)
    service = config['services'][SERVICE]
    command = candidate_config(config, stage, dry_run=False)
    print(f'升级目录 {stage}，原容器 {old}，请妥善保存。', flush=True)
    started = False
    try:
        docker('stop', '-t', '60', old)
        require(docker('inspect', '--format', '{{.State.Running}}', old) == 'false', '旧容器未停止。')
        check_tree(data, output)
        before = inventory(data)
        shutil.copytree(data, snapshot / 'data')
        shutil.copytree(snapshot / 'data', candidate)
        for path in [candidate, *candidate.rglob('*')]:
            os.chown(path, 10001, 10001)
        docker('run', '--rm', '-i', '--network', 'none', '--pull', 'never', '--mount',
               f'type=bind,src={candidate},dst={TARGET}', '--entrypoint', 'python', service['image'], '-', stdin=MIGRATE)
        require(inventory(candidate) == before, '迁移后账号或群聊数量不符。')
        require(docker('inspect', '--format', '{{.State.Running}}', old) == 'false', '外部程序重新启动了旧容器。')
        started = True
        docker(*command, 'up', '-d', '--no-build', '--wait', '--wait-timeout', '180')
        ready = docker(*command, 'exec', '-T', SERVICE, 'curl', '--noproxy', '*', '-fsS', '--max-time', '10',
                       'http://127.0.0.1:8080/readyz')
        require(json.loads(ready).get('db') == 'ok', '新版数据库未就绪。')
        print('升级成功。请验证账号、Bot、代理及群聊。不要再启动旧项目。')
    except BaseException:
        if started:
            try:
                docker(*command, 'down', '--timeout', '60')
            except BaseException:
                raise Blocked('无法确认新版已停止，禁止双开。请手动停新版再启动原容器。') from None
        try:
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
