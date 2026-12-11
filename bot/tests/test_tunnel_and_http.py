import asyncio
from collections import OrderedDict
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import ClientSession
import pytest

import features
import fileserver


BOT_DIR = Path(__file__).resolve().parents[1]


def test_default_compose_excludes_tunnel_even_with_all_profiles():
    cli = os.environ.get('COMPOSE_TEST_BIN')
    if not cli and not shutil.which('docker'):
        pytest.skip('Docker Compose unavailable')
    base = [cli] if cli else ['docker', 'compose']
    base += ['--env-file', '/dev/null', '-f', 'docker-compose.yml']
    env = {'PATH': os.defpath, 'BOT_TOKEN': 'test', 'ADMIN_IDS': '1', 'TELEGRAM_API_ID': '1', 'TELEGRAM_API_HASH': 'test'}

    def config(extra):
        result = subprocess.check_output(base + extra + ['config', '--format', 'json'], cwd=BOT_DIR, env=env)
        return json.loads(result)

    for extra in ([], ['--profile', '*']):
        model = config(extra)
        assert 'cloudflared' not in model['services']
        assert 'cf-url' not in model.get('volumes', {})
        bot = model['services']['ytdlp-bot']
        assert all(vol['target'] != '/cf-url' for vol in bot['volumes'])
        assert 'ENABLE_CLOUDFLARED' not in bot['environment']
    env['ENABLE_CLOUDFLARED'] = 'true'
    model = config(['-f', 'docker-compose.cloudflare.yml', '--profile', 'cloudflare'])
    assert model['services']['cloudflared']['environment']['ENABLE_CLOUDFLARED'] == 'true'
    assert 'cf-url' in model['volumes']
    assert any(vol['target'] == '/cf-url' and vol['read_only'] for vol in model['services']['ytdlp-bot']['volumes'])


@pytest.mark.parametrize('switches,starts', [
    ({}, False), ({'TUNNEL_TOKEN': 'example'}, False),
    ({'ENABLE_CLOUDFLARE_QUICK_TUNNEL': 'true'}, False),
    ({'ENABLE_CLOUDFLARED': 'false', 'TUNNEL_TOKEN': 'example'}, False),
    ({'ENABLE_CLOUDFLARED': 'true', 'TUNNEL_TOKEN': 'example'}, True),
    ({'ENABLE_CLOUDFLARED': 'True', 'TUNNEL_TOKEN': 'example'}, True),
])
def test_entrypoint_requires_master_switch(tmp_path, switches, starts):
    stub = tmp_path / 'cloudflared'
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ARGS_FILE"\n')
    stub.chmod(0o755)
    capture = tmp_path / 'args'
    subprocess.run(['sh', str(BOT_DIR / 'cf-entrypoint.sh')], check=True, cwd=tmp_path,
                   env={'PATH': f'{tmp_path}:{os.defpath}', 'ARGS_FILE': str(capture), **switches})
    assert capture.exists() == starts
    if starts:
        args = capture.read_text().splitlines()
        assert args[-1] == 'run' and 'example' not in args and '--token' not in args


@pytest.mark.parametrize('old,running,action', [
    (False, False, 'up'), (True, True, 'up'), (True, False, 'restart'), (True, True, 'restart'),
])
def test_deploy_removes_only_previously_running_project_tunnel(tmp_path, old, running, action):
    shutil.copy(BOT_DIR / 'deploy.sh', tmp_path)
    stub = tmp_path / 'docker'
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n'
                    'case "$*" in *"ps --all --quiet cloudflared") echo "$OLD";; '
                    '*"ps --all --quiet ytdlp-bot") echo "$BOT";; inspect*) echo mounted;; esac\n')
    stub.chmod(0o755)
    calls = tmp_path / 'calls'
    env = {'PATH': f'{tmp_path}:{os.defpath}', 'CALLS': str(calls), 'OLD': 'old-id' if old else '',
           'ENABLE_CLOUDFLARED': 'false', 'COMPOSE_PROFILES': 'cloudflare', 'CLOUDFLARE_TUNNEL_TOKEN': 'example',
           'BOT': 'running-id' if running else ''}
    subprocess.run(['bash', str(tmp_path / 'deploy.sh'), action], check=True, env=env)
    prefix = 'compose -f docker-compose.yml -f docker-compose.cloudflare.yml --profile cloudflare'
    expected = [prefix + ' ps --all --quiet cloudflared']
    if old:
        expected += [prefix + ' rm --stop --force cloudflared']
    if action == 'restart':
        expected += ['compose ps --all --quiet ytdlp-bot']
        if running:
            expected += ['inspect --format {{range .Mounts}}{{if eq .Destination "/cf-url"}}mounted{{end}}{{end}}'
                         '{{range .Config.Env}}{{$v := split . "="}}{{if and (eq (len $v) 2) '
                         '(eq (index $v 0) "ENABLE_CLOUDFLARED")}}'
                         '{{if eq (lower (index $v 1)) "1" "true" "yes" "on"}}enabled{{end}}{{end}}{{end}} running-id',
                         'compose up -d --no-deps --force-recreate ytdlp-bot']
    assert calls.read_text().splitlines() == [*expected, 'compose up -d' if action == 'up' else 'compose restart']


@pytest.mark.parametrize('master,quick,url,want_enabled,want_url', [
    ('false', 'true', 'https://old.trycloudflare.com', False, ''),
    ('true', 'false', 'https://old.trycloudflare.com', False, ''),
    ('true', 'true', 'https://old.trycloudflare.com./', True, ''),
    ('false', 'false', 'https://files.example.org', False, 'https://files.example.org'),
])
def test_quick_url_requires_live_lease(tmp_path, master, quick, url, want_enabled, want_url):
    program = ('import json,config,runtime; from pathlib import Path; '
               'runtime.QUICK_FILE=Path("missing"); runtime.refresh_tunnel(); '
               'print(json.dumps([runtime.QUICK_TUNNEL,config.PUBLIC_BASE_URL]))')
    env = {'PYTHONPATH': str(BOT_DIR / 'telegram_bot'), 'ENABLE_CLOUDFLARED': master,
           'ENABLE_CLOUDFLARE_QUICK_TUNNEL': quick, 'PUBLIC_BASE_URL': url, 'PYTHONDONTWRITEBYTECODE': '1'}
    result = subprocess.check_output([sys.executable, '-c', program], env=env, cwd=tmp_path)
    assert json.loads(result) == [want_enabled, want_url]


def test_client_ip_separates_nginx_and_enabled_tunnel(monkeypatch):
    monkeypatch.setattr(fileserver, '_TRUSTED_PROXY_CIDRS', [ipaddress.ip_network('10.10.2.0/24')])
    headers = {'X-Real-IP': '2001:db8:0:0::1', 'CF-Connecting-IP': '192.0.2.1'}

    def client(peer):
        return fileserver._client_ip(SimpleNamespace(remote=peer, headers=headers))
    monkeypatch.setattr(fileserver, '_CLOUDFLARED_ENABLED', False)
    assert client('10.10.2.4') == '10.10.2.4'
    assert client('10.10.2.5') == '2001:db8::1'
    monkeypatch.setattr(fileserver, '_CLOUDFLARED_ENABLED', True)
    assert client('10.10.2.4') == '192.0.2.1'
    headers['CF-Connecting-IP'] = 'unknown'
    assert client('10.10.2.4') == '10.10.2.4'


def test_rate_counters_stay_bounded_and_expire(monkeypatch):
    clock = [100.]
    monkeypatch.setattr(fileserver, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(fileserver, '_MAX_RATE_KEYS', 2)
    monkeypatch.setattr(fileserver, '_RATE_LIMIT', 1)
    monkeypatch.setattr(fileserver, '_rate_counters', OrderedDict())
    assert fileserver._check_rate_limit('a') and fileserver._check_rate_limit('b')
    assert not fileserver._check_rate_limit('a')
    assert fileserver._check_rate_limit('c')
    assert list(fileserver._rate_counters) == ['a', 'c']
    clock[0] += 60
    assert fileserver._check_rate_limit('a')


def test_file_server_only_accepts_bodyless_requests():
    async def check():
        runner = await fileserver.start(host='127.0.0.1', port=0)
        try:
            url = f'http://127.0.0.1:{runner.addresses[0][1]}/health'
            async with ClientSession() as session:
                async with session.get(url) as response:
                    assert response.status == 200
                for kwargs in ({'data': b'hello'}, {'headers': {'Content-Encoding': 'identity'}}):
                    async with session.get(url, **kwargs) as response:
                        assert response.status == 400 and response.headers['Connection'] == 'close'
        finally:
            await fileserver.stop()
    asyncio.run(check())


def test_busy_search_does_not_consume_a_worker_or_block_other_handlers(monkeypatch):
    core = SimpleNamespace(require_auth=lambda handler: handler, _allow_user_action=lambda uid: True)
    feature = features.Features(core)
    app = SimpleNamespace(bot_data={}, add_handler=Mock())
    feature.install(app)
    handlers = {cmd: handler.block for (handler,), _ in app.add_handler.call_args_list
                for cmd in getattr(handler, 'commands', ())}
    assert handlers['search'] is False and handlers['queue'] is True
    search = AsyncMock()
    monkeypatch.setattr(features.worker_rpc, 'search_videos', search)
    reply = AsyncMock()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=SimpleNamespace(reply_text=reply))
    ctx = SimpleNamespace(args=['video'], bot_data={'_metadata_sem': asyncio.Semaphore(0)})
    asyncio.run(feature.search(update, ctx))
    reply.assert_awaited_once()
    search.assert_not_awaited()
