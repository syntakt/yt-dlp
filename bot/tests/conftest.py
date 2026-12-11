"""Keep persistent state isolated for every regression test."""

from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'telegram_bot'))


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    import database
    database.close_connection()
    monkeypatch.setattr(database, 'DB_PATH', tmp_path / 'state' / 'bot.db')
    database.init_db()
    yield
    database.close_connection()


@pytest.fixture
def make_tls_pair():
    def create(directory, domain='downloads.example.org'):
        directory.mkdir(parents=True, exist_ok=True)
        subprocess.run(['openssl', 'req', '-x509', '-nodes', '-days', '1', '-newkey', 'ec',
                        '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-subj', f'/CN={domain}',
                        '-addext', f'subjectAltName=DNS:{domain}',
                        '-keyout', str(directory / 'privkey.pem'), '-out', str(directory / 'fullchain.pem')],
                       check=True, capture_output=True)
        return (directory / 'fullchain.pem').read_bytes()
    return create
