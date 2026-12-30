import json
import sqlite3
import subprocess
import sys
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from scripts import nas_upgrade as nas

from muse_connect.store import SCHEMA_SQL


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    root = tmp_path / 'old'
    data = root / 'data'
    (data / 'muse-cli').mkdir(parents=True)
    (data / 'account-proxy').mkdir()
    (root / 'docker-compose.yml').touch()
    (root / '.env').write_text('private-sentinel')
    key = Fernet.generate_key()
    (data / nas.KEY).write_bytes(key)
    (data / nas.SOURCE).write_bytes(Fernet(key).encrypt(b'{}'))
    records = {'default': {}, 'a' * 32: {'credential': Fernet(key).encrypt(b'fixture').decode()}}
    database = sqlite3.connect(data / nas.DB)
    database.executescript(SCHEMA_SQL)
    database.execute('PRAGMA user_version=1')
    database.execute("INSERT INTO kv_state VALUES('console:muse_profiles:v1',?,'time')", (json.dumps(records),))
    database.execute("INSERT INTO group_chats(group_id,name,created_at,updated_at) VALUES('g','name','1','1')")
    database.execute("INSERT INTO group_messages(group_id,sender_type,sender_name,text,created_at) "
                     "VALUES('g','user','name','private-sentinel','1')")
    database.commit()
    database.close()
    binary = root / 'sing-box'
    binary.touch()
    mounts = [(data, nas.TARGET), (root, '/app/src'), (binary, '/usr/local/bin/sing-box')]
    info = {'State': {'Running': True}, 'HostConfig': {'RestartPolicy': {'Name': 'unless-stopped'}},
            'Config': {'Env': []}, 'NetworkSettings': {'Networks': {'old_default': {}}},
            'Mounts': [dict(Source=str(path), Destination=target, Type='bind', RW=path == data)
                       for path, target in mounts]}
    service = {'command': None, 'entrypoint': None, 'environment': {'ADMIN_PASSWORD': 'private-sentinel'}, 'networks': {'default': {}},
               'volumes': [dict(source=str(path), target=target, type='bind', read_only=path != data)
                           for path, target in mounts]}
    config = {'services': {nas.SERVICE: service}, 'networks': {'default': {'name': 'old_default'}}}
    calls = []

    def docker(*args, stdin=None):
        calls.append(args)
        if args[0] == 'context':
            return 'unix:///var/run/docker.sock'
        if 'config' in args and '-p' in args:
            if stdin:
                assert args[args.index('-f') + 1] == '-'
                resolved = json.loads(stdin)
            else:
                with open(args[args.index('-f') + 1], encoding='utf-8') as compose:
                    resolved = json.load(compose)
            if docker.fail == 'config':
                resolved['services'][nas.SERVICE]['volumes'][0]['source'] = str(data)
            return json.dumps(resolved)
        if 'config' in args:
            return json.dumps(config)
        if 'ps' in args:
            return 'old-service'
        if args[0] == 'inspect':
            return 'false' if '--format' in args else json.dumps([info])
        if args[0] == 'image':
            return 'sha256:fixture'
        if args[0] == 'run':
            assert 'none' in args
            directory = next(tmp_path.glob('muse-stage-*')) / 'data'
            code = stdin.replace("Path('/app/data')", f"Path({str(directory)!r})")
            subprocess.run([sys.executable, '-c', code], check=True, capture_output=True)
        if 'exec' in args and docker.fail:
            raise nas.Blocked('readiness failed')
        if 'exec' in args:
            return json.dumps({'db': 'ok'})
        if 'down' in args and docker.fail == 'down':
            raise nas.Blocked('down failed')
        return ''

    docker.fail = False
    monkeypatch.setattr(nas, 'docker', docker)
    monkeypatch.setattr(nas.os, 'chown', Mock(), raising=False)
    return root, data, info, calls, docker, service


def test_dry_run_no_mutation_and_reject_wrong_mount(deployment, capsys):
    root, data, info, calls, _, _ = deployment
    nas.main(['--root', str(root), '--dry-run', '--image', 'local'])
    assert 'private-sentinel' not in capsys.readouterr().out
    assert not list(root.parent.glob('muse-stage-*'))
    assert all(call[0] in ('context', 'compose', 'inspect', 'image') and 'up' not in call for call in calls)
    info['Mounts'][0]['Source'] = str(root)
    with pytest.raises(nas.Blocked, match='挂载'):
        nas.discover(root, 'local')
    (data / nas.KEY).unlink()
    with pytest.raises(nas.Blocked, match='profiles.key'):
        nas.inventory(data)


def test_config_drift_blocks_stop(deployment):
    root, data, _, calls, docker, _ = deployment
    docker.fail = 'config'
    with pytest.raises(SystemExit) as failure:
        nas.main(['--root', str(root), '--dry-run', '--image', 'local'])
    assert failure.value.code == 1 and not list(root.parent.glob('muse-stage-*'))
    old, _, files, config = nas.discover(root, 'local')
    with pytest.raises(nas.Blocked, match='Compose'):
        nas.switch(root, root.parent, old, data, files, config)
    assert not any(call[0] == 'stop' for call in calls)


def test_offline_cli(deployment):
    root = deployment[0]
    result = subprocess.run([sys.executable, nas.__file__, '--root', str(root), '--dry-run', '--offline'],
                            capture_output=True, check=True)
    assert b'DRY-RUN' in result.stdout and b'private-sentinel' not in result.stdout


@pytest.mark.parametrize('failure', [False, 'ready', 'key', 'down'])
def test_switch_migrates_copy_and_rolls_back(deployment, failure):
    root, data, _, calls, docker, _ = deployment
    old, original, files, config = nas.discover(root, 'local')
    if failure == 'key':
        (data / nas.KEY).write_bytes(Fernet.generate_key())
    original_bytes = {path.relative_to(data): path.read_bytes() for path in data.rglob('*') if path.is_file()}
    docker.fail = failure
    if failure:
        with pytest.raises(subprocess.CalledProcessError if failure == 'key' else nas.Blocked):
            nas.switch(root, root.parent, old, original, files, config)
        if failure == 'down':
            assert 'down' in calls[-1] and ('start', old) not in calls
        else:
            assert calls[-1] == ('start', old)
            assert ('down' in calls[-2]) == (failure == 'ready')
    else:
        nas.switch(root, root.parent, old, original, files, config)
        assert 'exec' in calls[-1]
    stage = next(root.parent.glob('muse-stage-*'))
    for name, content in original_bytes.items():
        assert (stage / 'snapshot' / 'data' / name).read_bytes() == (data / name).read_bytes() == content
    assert (stage / 'data' / nas.KEY).read_bytes() == (data / nas.KEY).read_bytes()
    candidate = sqlite3.connect(stage / 'data' / nas.DB)
    assert candidate.execute('PRAGMA user_version').fetchone() == (2,)
    assert candidate.execute('SELECT text FROM group_messages').fetchone() == ('private-sentinel',)
    candidate.close()
    service = json.loads((stage / 'compose.json').read_text(encoding='utf-8'))['services'][nas.SERVICE]
    assert {item['target'] for item in service['volumes']} == {nas.TARGET, '/usr/local/bin/sing-box'}
    assert service['environment']['MUSE_RECOVERY_OWNER'] == 'external'


@pytest.mark.parametrize('key,value', [('command', ['sleep', '1']), ('entrypoint', '/bin/sh'),
                                       ('network_mode', 'host'), ('user', '0'), ('deploy', {'replicas': 2})])
def test_custom_service_fields_still_block(deployment, key, value):
    root, service = deployment[0], deployment[5]
    service[key] = value
    with pytest.raises(nas.Blocked, match='人工核对'):
        nas.discover(root, 'local')
