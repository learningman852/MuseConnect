import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from scripts import nas_upgrade as nas

from muse_connect.store import SCHEMA_SQL


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    return make_deployment(tmp_path / 'old', monkeypatch)


def make_deployment(root, monkeypatch, *, staged=False):
    if os.name == 'posix':
        root.parent.chmod(0o700)
    data = root / 'data'
    (data / 'muse-cli').mkdir(parents=True)
    (data / 'account-proxy').mkdir()
    compose = root / ('compose.json' if staged else 'docker-compose.yml')
    compose.touch()
    if not staged:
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
    service['environment']['ADMIN_USERNAME'] = 'fixture'
    service['image'] = 'sha256:previous'
    info.update(Id='old-service', Name='/old', Image=service['image'])
    info['Config'].update(Image=service['image'], Labels={
        nas.PROJECT: root.name, nas.SERVICE_LABEL: nas.SERVICE,
        nas.PROJECT + '.working_dir': str(root), nas.PROJECT + '.config_files': str(compose),
    })
    config = {'name': root.name, 'services': {nas.SERVICE: service}, 'networks': {'default': {'name': 'old_default'}}}
    calls = []

    def docker(*args, stdin=None):
        calls.append(args)
        if args[0] == 'context':
            return 'unix:///var/run/docker.sock'
        if args[0] == 'ps':
            return '\n'.join(docker.active)
        if args[0] == 'stop':
            del docker.active[args[-1]]
        if args[0] == 'start':
            docker.active[args[-1]] = docker.original[args[-1]]
        if 'up' in args:
            name = args[-1]
            stage = Path(args[args.index('-f') + 1]).parent
            candidate = docker.candidate['services'][name]
            template = docker.original[docker.app if name == nas.SERVICE else docker.browser]
            container = docker.next_app if name == nas.SERVICE else docker.next_browser
            labels = {nas.PROJECT: stage.name, nas.SERVICE_LABEL: name,
                      nas.PROJECT + '.working_dir': str(stage), nas.PROJECT + '.config_files': str(stage / 'compose.json')}
            networks = {docker.candidate['networks'][key].get('name', stage.name + '_' + key): {'Aliases': [name]}
                        for key in candidate['networks']}
            docker.active[container] = {
                **template, 'Id': container, 'Image': candidate['image'], 'Name': '/' + stage.name + '-' + name,
                'Config': {**template['Config'], 'Labels': labels, 'Image': candidate['image'],
                           'Env': [f'{key}={value}' for key, value in candidate['environment'].items()]},
                'NetworkSettings': {'Networks': networks},
                'Mounts': [dict(Source=item['source'], Destination=item['target'], Type=item['type'],
                                RW=not item.get('read_only')) for item in candidate['volumes']],
            }
        if 'config' in args and '-p' in args and (stdin or Path(args[args.index('-f') + 1]).parent != docker.root):
            if stdin:
                assert args[args.index('-f') + 1] == '-'
                resolved = json.loads(stdin)
            else:
                with open(args[args.index('-f') + 1], encoding='utf-8') as compose:
                    resolved = json.load(compose)
            if docker.fail == 'config':
                resolved['services'][nas.SERVICE]['volumes'][0]['source'] = str(data)
            if docker.fail == 'profile-drift':
                resolved['services'][nas.BROWSER]['volumes'][0]['source'] = str(data)
            if docker.fail == 'readonly':
                resolved['services'][nas.SERVICE]['volumes'][0]['read_only'] = True
            docker.candidate = resolved
            return json.dumps(resolved)
        if 'config' in args:
            if docker.app != 'old-service':
                current = json.loads((docker.root / 'compose.json').read_text(encoding='utf-8'))
                current['name'] = docker.root.name
                for key, network in current['networks'].items():
                    network.setdefault('name', docker.root.name + '_' + key)
                return json.dumps(current)
            return json.dumps(config)
        if 'ps' in args:
            if '-p' in args and args[args.index('-p') + 1] != docker.root.name:
                if args[-1] == '-q':
                    return '\n'.join(key for key in docker.active if key in (docker.next_app, docker.next_browser))
                return docker.next_app if args[-1] == nas.SERVICE else docker.next_browser
            return docker.app
        if args[0] == 'inspect':
            if '--format' in args:
                return str(args[-1] in docker.active).lower()
            return json.dumps([docker.active[key] for key in args[1:]])
        if args[0] == 'image':
            return 'sha256:previous' if args[-1] == service['image'] else 'sha256:fixture'
        if args[0] == 'run':
            assert 'none' in args
            directory = Path(docker.candidate['services'][nas.SERVICE]['volumes'][0]['source'])
            code = stdin.replace("Path('/app/data')", f"Path({str(directory)!r})")
            subprocess.run([sys.executable, '-c', code], check=True, capture_output=True)
        if args[0] == 'exec':
            if 'id' in args:
                return '1200' if args[-1] == '-u' else '1201'
            if 'test' in args:
                if docker.fail == 'permissions':
                    raise nas.Blocked('permissions')
                return ''
            return json.dumps({'value': {'ready': True, 'nodes': [{'slots': [{'session': docker.session}]}]}})
        if 'exec' in args and docker.fail:
            raise nas.Blocked('readiness failed')
        if 'exec' in args:
            return json.dumps({'ok': True, 'db': 'ok'})
        if 'down' in args and docker.fail == 'down':
            raise nas.Blocked('down failed')
        if 'down' in args:
            docker.active.pop(docker.next_app, None)
            if docker.fail != 'leftover':
                docker.active.pop(docker.next_browser, None)
        return ''

    docker.fail = False
    docker.root = root
    docker.app, docker.browser = 'old-service', 'browser'
    docker.next_app, docker.next_browser = 'new-service', 'new-browser'
    docker.session = None
    docker.config = config
    docker.original = {'old-service': info}
    docker.active = docker.original.copy()
    monkeypatch.setattr(nas, 'docker', docker)
    monkeypatch.setattr(nas.os, 'chown', Mock(), raising=False)
    return root, data, info, calls, docker, service


def test_docker_failure_identifies_operation_without_exposing_details(monkeypatch):
    result = subprocess.CompletedProcess([], 17, stderr='private-sentinel')
    monkeypatch.setattr(nas.subprocess, 'run', Mock(return_value=result))
    with pytest.raises(nas.Blocked, match='compose up.*17') as failure:
        nas.docker('compose', '-f', 'private-sentinel', 'up', '-d')
    assert 'private-sentinel' not in str(failure.value)


def test_private_output_permissions():
    nas.check_output_mode(0o40700)
    for mode in (0o755, 0o770, 0o777, 0o500, 0o000):
        with pytest.raises(nas.Blocked, match='700'):
            nas.check_output_mode(mode)


def test_dry_run_no_mutation_and_reject_wrong_mount(deployment, capsys):
    root, data, info, calls, _, _ = deployment
    nas.main(['--root', str(root), '--dry-run', '--image', 'local'])
    assert 'private-sentinel' not in capsys.readouterr().out
    assert not list(root.parent.glob('muse-stage-*'))
    assert all(call[0] in ('context', 'compose', 'inspect', 'image', 'ps') and 'up' not in call for call in calls)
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
    old, _, files, config, _ = nas.discover(root, 'local')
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
    old, original, files, config, _ = nas.discover(root, 'local')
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
            assert any('down' in call for call in calls) == (failure == 'ready')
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


@pytest.fixture
def stage_deployment(tmp_path, monkeypatch):
    root, data, info, calls, docker, service = make_deployment(tmp_path / 'muse-stage-tower', monkeypatch, staged=True)
    info['Config']['Env'] = [f'{key}={value}' for key, value in service['environment'].items()]
    profiles = data / nas.PROFILES
    profiles.mkdir()
    (profiles / 'fixture').write_bytes(b'private-sentinel')
    browser = {
        'Id': 'browser', 'Name': '/muse-browser', 'Image': 'sha256:selenium',
        'NetworkSettings': info['NetworkSettings'],
        'HostConfig': {'RestartPolicy': {'Name': 'unless-stopped'}, 'ShmSize': 2**31, 'Memory': 2**30},
        'Config': {'User': '1200', 'Image': 'selenium/standalone-chromium:fixture',
                   'Env': ['SE_START_NO_VNC=false', 'SE_VNC_NO_PASSWORD=true', 'SE_SCREEN_WIDTH=1024',
                           'SE_SCREEN_HEIGHT=768', 'SE_NODE_MAX_SESSIONS=1', 'SE_ENABLE_TRACING=false',
                           'SE_NODE_SESSION_TIMEOUT=320', 'SE_SESSION_REQUEST_TIMEOUT=20']},
        'Mounts': [{'Source': str(profiles), 'Destination': nas.PROFILE_TARGET, 'Type': 'bind', 'RW': True}],
    }
    docker.original['browser'] = docker.active['browser'] = browser
    return root, data, info, calls, docker, service


def test_stage_cli_reuses_actual_project_and_previews_profiles(stage_deployment, capsys):
    root, data, _, calls, docker, _ = stage_deployment
    nas.main(['--root', str(root), '--image', 'local', '--dry-run'])
    assert not any(call[0] in ('start', 'stop', 'run') or 'up' in call or 'down' in call for call in calls)
    assert not (root.parent / 'muse-stage-dry-run').exists()
    assert not (root / '.env').exists()
    assert 'private-sentinel' not in capsys.readouterr().out
    candidate = docker.candidate['services']
    assert candidate[nas.SERVICE]['environment']['MUSE_BROWSER_LOGIN'] == 'embedded'
    assert candidate[nas.BROWSER]['image'] == 'sha256:selenium'
    assert candidate[nas.BROWSER]['volumes'][0]['source'] == str(root.parent / 'muse-stage-dry-run' / 'data' / nas.PROFILES)
    assert (data / nas.PROFILES / 'fixture').exists()


@pytest.mark.parametrize('failure', [False, 'permissions', 'ready', 'down', 'leftover'])
def test_stage_upgrade_and_browser_rollback(stage_deployment, failure):
    root, data, _, calls, docker, _ = stage_deployment
    docker.fail = failure
    args = nas.discover(root, 'local')
    if failure:
        with pytest.raises(nas.Blocked):
            nas.switch(root, root.parent, *args)
        if failure in ('down', 'leftover'):
            assert not any(call[0] == 'start' for call in calls)
        else:
            assert list(docker.active) == ['browser', 'old-service']
            assert all(str(root / 'compose.json') not in call for call in calls if 'down' in call)
        if failure == 'permissions':
            assert not any('up' in call and call[-1] == nas.SERVICE for call in calls)
    else:
        nas.switch(root, root.parent, *args)
        assert list(docker.active) == ['new-browser', 'new-service']
    stage = next(path for path in root.parent.glob('muse-stage-*') if path != root)
    assert (stage / 'snapshot' / 'compose.json').exists()
    assert json.loads((stage / 'rollback.json').read_text())['browser_id'] == 'browser'
    assert nas.inventory(stage / 'data') == nas.inventory(data)
    for directory in (data, stage / 'data', stage / 'snapshot' / 'data'):
        assert (directory / nas.PROFILES / 'fixture').read_bytes() == b'private-sentinel'
    nas.os.chown.assert_any_call(stage / 'data' / nas.PROFILES, 1200, 1201)
    nas.os.chown.assert_any_call(stage / 'data' / nas.PROFILES / 'fixture', 1200, 1201)
    nas.os.chown.assert_any_call(stage / 'data' / nas.DB, 10001, 10001)
    assert all(call.args[0].is_relative_to(stage / 'data') for call in nas.os.chown.call_args_list)
    if os.name == 'posix':
        assert (stage / 'data' / nas.PROFILES).stat().st_mode & 0o777 == 0o700
        assert (stage / 'data' / nas.PROFILES / 'fixture').stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('failure', [False, 'ready'])
def test_second_upgrade_uses_first_generation_and_preserves_profiles(stage_deployment, failure):
    root, data, _, calls, docker, _ = stage_deployment
    nas.switch(root, root.parent, *nas.discover(root, 'local'))
    first = next(path for path in root.parent.glob('muse-stage-*') if path != root)
    (first / 'data' / nas.PROFILES / 'fixture').write_bytes(b'first-generation')
    docker.root = first
    docker.original = docker.active.copy()
    docker.app, docker.browser = docker.next_app, docker.next_browser
    docker.next_app, docker.next_browser = 'second-service', 'second-browser'
    calls.clear()
    nas.main(['--root', str(first), '--image', 'local', '--dry-run'])
    assert not any(call[0] == 'stop' for call in calls)
    assert docker.candidate['networks'][nas.LOGIN_NETWORK] == {}
    docker.fail = failure
    args = nas.discover(first, 'local')
    if failure:
        with pytest.raises(nas.Blocked, match='readiness'):
            nas.switch(first, first.parent, *args)
        assert list(docker.active) == [docker.browser, docker.app]
        assert [call for call in calls if call[0] == 'start'] == [('start', docker.browser), ('start', docker.app)]
    else:
        nas.switch(first, first.parent, *args)
        assert list(docker.active) == [docker.next_browser, docker.next_app]
    second = next(path for path in root.parent.glob('muse-stage-*') if path not in (root, first))
    rollback = json.loads((second / 'rollback.json').read_text())
    assert rollback['previous_root'] == str(first) and rollback['app_id'] == docker.app
    for directory in (first, second, second / 'snapshot'):
        assert (directory / 'data' / nas.PROFILES / 'fixture').read_bytes() == b'first-generation'
    assert (data / nas.PROFILES / 'fixture').read_bytes() == b'private-sentinel'


@pytest.mark.parametrize('relation', ['same', 'parent', 'child', 'file', 'readonly', 'sibling'])
def test_preflight_detects_shared_data_writers(stage_deployment, relation):
    root, data, _, calls, docker, _ = stage_deployment
    source = {'parent': root, 'child': data / nas.PROFILES, 'file': data / nas.DB,
              'sibling': root / 'data-other'}.get(relation, data)
    docker.active['writer'] = {
        'Id': 'writer', 'Name': '/unrelated', 'Config': {'Image': 'other', 'Env': []},
        'Mounts': [{'Source': str(source), 'RW': relation != 'readonly'}],
        'NetworkSettings': {'Networks': {}},
    }
    if relation in ('readonly', 'sibling'):
        nas.upgrade(root, 'local', root.parent, False)
    else:
        with pytest.raises(nas.Blocked, match='共享挂载'):
            nas.upgrade(root, 'local', root.parent, False)
    assert not any(call[0] == 'stop' for call in calls)


@pytest.mark.parametrize('drift', ['path', 'readonly', 'missing'])
def test_preflight_rejects_changed_browser_compose_mount(stage_deployment, drift):
    root, data, _, calls, docker, _ = stage_deployment
    docker.active['browser']['Config']['Labels'] = {nas.PROJECT: root.name, nas.SERVICE_LABEL: nas.BROWSER}
    volume = {'type': 'bind', 'source': str(data if drift == 'path' else data / nas.PROFILES),
              'target': nas.PROFILE_TARGET, 'read_only': drift == 'readonly'}
    docker.config['services'][nas.BROWSER] = {'volumes': [] if drift == 'missing' else [volume]}
    with pytest.raises(nas.Blocked, match='浏览器实际挂载'):
        nas.upgrade(root, 'local', root.parent, False)
    assert not any(call[0] == 'stop' for call in calls)


def test_writer_appearing_after_stop_aborts_before_data_copy(stage_deployment, monkeypatch):
    root, data, _, calls, docker, _ = stage_deployment
    args = nas.discover(root, 'local')

    def late_writer(*command, stdin=None):
        result = docker(*command, stdin=stdin)
        if command[0] == 'stop' and command[-1] == docker.browser:
            docker.active['writer'] = {
                'Id': 'writer', 'Name': '/other', 'Config': {'Image': 'other', 'Env': []},
                'Mounts': [{'Source': str(data.parent), 'RW': True}],
            }
        return result

    monkeypatch.setattr(nas, 'docker', late_writer)
    with pytest.raises(nas.Blocked, match='父目录'):
        nas.switch(root, root.parent, *args)
    assert not any(call[0] == 'run' or 'up' in call for call in calls)
    assert [call for call in calls if call[0] == 'start'] == [('start', docker.browser), ('start', docker.app)]
    stage = next(path for path in root.parent.glob('muse-stage-*') if path != root)
    assert not (stage / 'snapshot' / 'data').exists() and not (stage / 'data').exists()


@pytest.mark.parametrize('failure', ['busy', 'second', 'watchtower', 'path', 'profile-drift', 'config-file',
                                     'credentials', 'readonly', 'foreign-browser'])
def test_unsafe_stage_is_rejected_without_stopping(stage_deployment, failure):
    root, _, info, calls, docker, service = stage_deployment
    if failure == 'busy':
        docker.session = {'id': 'active'}
    elif failure == 'second':
        docker.active['other'] = {**info, 'Id': 'other'}
    elif failure == 'watchtower':
        docker.active['other'] = {**info, 'Name': '/watchtower', 'Id': 'other'}
    elif failure == 'path':
        docker.active['browser']['Mounts'][0]['Source'] = str(root)
    elif failure == 'foreign-browser':
        docker.active['browser']['Config']['Labels'] = {nas.PROJECT: 'unrelated'}
    elif failure == 'config-file':
        info['Config']['Labels'][nas.PROJECT + '.config_files'] = str(root / 'snapshot' / 'compose.json')
    elif failure == 'credentials':
        service['environment'].pop('ADMIN_USERNAME')
    else:
        docker.fail = failure
    with pytest.raises(nas.Blocked):
        nas.upgrade(root, 'local', root.parent, False)
    assert not any(call[0] == 'stop' for call in calls)
