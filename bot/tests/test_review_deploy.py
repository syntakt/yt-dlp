"""Deployment regressions with temporary certificates and isolated Compose projects."""

import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import uuid

import pytest


BOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def compose_lab(tmp_path):
    image = os.getenv('YTDLP_DEPLOY_TEST_IMAGE')
    if not image:
        pytest.skip('Set YTDLP_DEPLOY_TEST_IMAGE to a locally available image with /bin/sh and sleep')
    docker_config = tmp_path / 'docker-config'
    docker_config.mkdir()
    env = {'PATH': os.defpath, 'DOCKER_CONFIG': str(docker_config)}
    if 'DOCKER_HOST' in os.environ:
        env['DOCKER_HOST'] = os.environ['DOCKER_HOST']
    subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', image],
                   env=env, check=True, capture_output=True)
    project = f'yt-dlp-lab-deploy-{uuid.uuid4().hex[:12]}'
    deployment = tmp_path / 'bot'
    deployment.mkdir()
    shutil.copy(BOT / 'deploy.sh', deployment)
    service = {'image': image, 'pull_policy': 'never', 'network_mode': 'none', 'stop_grace_period': '1s',
               'entrypoint': ['/bin/sh', '-c', 'exec sleep 600']}
    stacks = []

    def start(name, files, service_name):
        args = ['docker', 'compose', '-p', name, '--env-file', '/dev/null']
        for file in files:
            args.extend(['-f', str(file)])
        args.extend(['--profile', 'cloudflare'])
        stacks.append(args)
        subprocess.run([*args, 'up', '-d', '--no-deps', service_name], env=env, check=True, capture_output=True)

    try:
        yield project, deployment, service, env, start
    finally:
        for args in reversed(stacks):
            subprocess.run([*args, 'down', '--volumes'], env=env, check=True, capture_output=True)


def container_id(project, service, env):
    return subprocess.check_output(['docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}',
                                    '--filter', f'label=com.docker.compose.service={service}'],
                                   env=env, text=True).strip()


@pytest.mark.parametrize('has_dotenv', [False, True])
def test_disabled_tunnel_can_be_stopped_without_bot_credentials(compose_lab, tmp_path, has_dotenv):
    project, deployment, service, env, start = compose_lab
    prior = tmp_path / 'prior.yml'
    prior.write_text(json.dumps({'services': {'cloudflared': service}}))
    for name in ('docker-compose.yml', 'docker-compose.cloudflare.yml'):
        shutil.copy(BOT / name, deployment)
    if has_dotenv:
        (deployment / '.env').write_text('ENABLE_CLOUDFLARED=false\n')
    neighbour = f'{project}-other'
    start(project, [prior], 'cloudflared')
    start(neighbour, [prior], 'cloudflared')
    sibling_id = container_id(neighbour, 'cloudflared', env)
    assert sibling_id and container_id(project, 'cloudflared', env)
    result = subprocess.run(['bash', 'deploy.sh', 'restart', 'cloudflared'], cwd=deployment,
                            env={**env, 'COMPOSE_PROJECT_NAME': project, 'ENABLE_CLOUDFLARED': 'false'},
                            capture_output=True, text=True)
    assert container_id(neighbour, 'cloudflared', env) == sibling_id
    assert (result.returncode, bool(container_id(project, 'cloudflared', env))) == (0, False), result.stderr


@pytest.mark.parametrize('has_mount', [True, False], ids=['shared-volume', 'environment-only'])
def test_restart_drops_old_tunnel_mount_after_tunnel_was_removed(compose_lab, has_mount):
    project, deployment, service, env, start = compose_lab
    base = deployment / 'docker-compose.yml'
    base.write_text(json.dumps({'services': {'ytdlp-bot': service}}))
    overlay = deployment / 'docker-compose.cloudflare.yml'
    overlay.write_text(json.dumps({
        'services': {'ytdlp-bot': {'environment': {'ENABLE_CLOUDFLARED': 'true'},
                                   'volumes': ['cf-url:/cf-url:ro'] if has_mount else []},
                     'cloudflared': {**service, 'profiles': ['cloudflare']}},
        'volumes': {'cf-url': {}},
    }))
    start(project, [base, overlay], 'ytdlp-bot')
    template = ('{{range .Mounts}}{{if eq .Destination "/cf-url"}}mounted {{end}}{{end}}'
                '{{range .Config.Env}}{{if eq . "ENABLE_CLOUDFLARED=true"}}enabled{{end}}{{end}}')

    def previous_settings():
        cid = container_id(project, 'ytdlp-bot', env)
        assert cid
        return subprocess.check_output(['docker', 'inspect', '--format', template, cid], env=env, text=True).strip()

    assert not container_id(project, 'cloudflared', env)
    assert previous_settings() == ('mounted enabled' if has_mount else 'enabled')
    subprocess.run(['bash', 'deploy.sh', 'restart', 'ytdlp-bot'], cwd=deployment,
                   env={**env, 'COMPOSE_PROJECT_NAME': project, 'ENABLE_CLOUDFLARED': 'false'},
                   capture_output=True, check=True)
    assert previous_settings() == ''


@pytest.mark.parametrize('fault', ['missing-key', 'key-mismatch', 'nginx-check', 'nginx-reload'])
def test_failed_certificate_installation_preserves_active_certificate(tmp_path, fault, make_tls_pair):
    domain = 'downloads.example.org'
    nginx_dir = tmp_path / 'nginx'
    active = nginx_dir / 'ssl'
    lineage = tmp_path / 'le' / 'live' / domain
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    before = make_tls_pair(active, domain)
    assert before != make_tls_pair(lineage, domain)
    if fault == 'missing-key':
        (lineage / 'privkey.pem').unlink()
    if fault == 'key-mismatch':
        (lineage / 'fullchain.pem').write_bytes(make_tls_pair(tmp_path / 'another', domain))
    (binaries / 'certbot').write_text('#!/bin/sh\nexit 0\n')
    (binaries / 'nginx').write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_NGINX_CALLS"\n' + {
        'nginx-check': 'exit 1',
        'nginx-reload': 'test "$1" = -t',
    }.get(fault, 'exit 0') + '\n')
    for binary in binaries.iterdir():
        binary.chmod(0o755)
    # Remap absolute paths just as the other certificate lifecycle tests do.
    script = tmp_path / 'renew-certificate.sh'
    installer = BOT / 'nginx/install-certificate.py'
    if installer.exists():
        shutil.copy(installer, tmp_path)
    script.write_text((BOT / 'nginx/renew-certificate.sh').read_text()
                      .replace('/etc/nginx', str(nginx_dir)).replace('/etc/letsencrypt', str(tmp_path / 'le')))
    calls = tmp_path / 'calls'
    result = subprocess.run(['sh', str(script)], cwd=tmp_path,
                            env={'PATH': f'{binaries}:{Path(sys.executable).parent}:{os.defpath}',
                                 'SSLIP_DOMAIN': domain, 'TEST_NGINX_CALLS': str(calls)},
                            capture_output=True)
    assert result.returncode != 0
    assert (active / 'fullchain.pem').read_bytes() == before
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(active / 'fullchain.pem', active / 'privkey.pem')
    assert (calls.read_text().splitlines() if calls.exists() else []) == {
        'nginx-check': ['-t'], 'nginx-reload': ['-t', '-s reload'],
    }.get(fault, [])
