"""Publication, revocation and expiry must survive a bot restart."""

import asyncio
from pathlib import Path
import uuid

import pytest

import config
import database as db
import fileserver


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path / 'downloads'
    root.mkdir()
    monkeypatch.setattr(config, 'DOWNLOAD_DIR', root)
    monkeypatch.setattr(fileserver, '_registry', {})
    return root


@pytest.fixture
def publication(storage):
    fileserver._restore_registry()
    db.upsert_user(1, '', 'test')
    download_id = db.add_download(1, 'https://example.com/video')
    db.update_download(download_id, status='ready')
    source = storage / 'media.bin'
    source.write_bytes(b'synthetic media')
    return fileserver.move_and_register(source, download_id=download_id), download_id


def restart():
    fileserver._registry.clear()
    db.close_connection()
    fileserver._restore_registry()


@pytest.mark.parametrize('delete_file', [False, True], ids=['keep-file', 'interrupted-cleanup'])
def test_revocation_survives_restart(publication, monkeypatch, delete_file):
    token, _ = publication
    path = fileserver.get_entry(token).path
    if delete_file:
        # Telegram has accepted the upload. Simulate shutdown just before
        # removing its local copy, as opposed to a failed Telegram transfer.
        class InterruptedCleanup(BaseException):
            pass

        def interrupt(_entry):
            raise InterruptedCleanup

        with monkeypatch.context() as patch:
            patch.setattr(fileserver, '_delete_entry_file', interrupt)
            with pytest.raises(InterruptedCleanup):
                fileserver.unregister(token, delete_file=True)
    else:
        fileserver.unregister(token)
        assert path.is_file()
    restart()
    assert fileserver.get_entry(token) is None


def test_expiry_during_downtime_finishes_history(publication, monkeypatch):
    token, download_id = publication
    entry = fileserver.get_entry(token)
    monkeypatch.setattr(fileserver.time, 'time', lambda: entry.expires_at + 60)
    restart()
    assert not entry.path.exists()
    assert fileserver.get_entry(token) is None
    assert db.get_delivery(download_id, 1) is None
    row = db.get_user_history(1)[0]
    assert row['status'] == 'error'
    assert row['finished_at'] is not None


@pytest.mark.parametrize('whole_volume', [False, True], ids=['delivery-dir', 'file-volume'])
def test_revocation_survives_temporarily_missing_storage(publication, storage, whole_volume):
    token, _ = publication
    directory = fileserver.get_entry(token).path.parent
    if whole_volume:
        directory = directory.parent
    fileserver.unregister(token, delete_file=False)
    offline = storage / 'offline'
    directory.rename(offline)
    restart()
    offline.rename(directory)
    restart()
    assert fileserver.get_entry(token) is None


def test_revoke_with_unmounted_volume(publication, storage):
    token, _ = publication
    volume = fileserver.get_entry(token).path.parent.parent
    offline = storage / 'offline'
    volume.rename(offline)
    fileserver.unregister(token, delete_file=True)
    restart()
    offline.rename(volume)
    restart()
    assert fileserver.get_entry(token) is None
    assert not tuple(volume.glob('*/*'))


def test_active_delivery_recovers_ownership_and_limits_after_remount(publication, storage):
    token, download_id = publication
    entry = fileserver.get_entry(token)
    entry.attempts = 1
    entry.bytes_sent = 2
    entry.ranges = [[0, 2]]
    fileserver._persist(token[:32], entry)
    volume = entry.path.parent.parent
    offline = storage / 'offline'
    volume.rename(offline)
    restart()
    assert fileserver.get_entry(token) is None
    offline.rename(volume)
    restart()
    restored = fileserver.get_entry(token)
    assert restored is not None
    assert (restored.download_id, restored.attempts, restored.bytes_sent, restored.ranges) == (
        download_id, 1, 2, [[0, 2]],
    )
    assert db.get_user_history(1)[0]['status'] == 'ready'


def cleanup_once(monkeypatch):
    iterations = iter([True])

    async def advance(_delay):
        if not next(iterations, False):
            raise asyncio.CancelledError

    monkeypatch.setattr(fileserver.asyncio, 'sleep', advance)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fileserver._cleanup_loop())


def test_cleanup_expires_retained_file_without_restart(publication, monkeypatch):
    token, _ = publication
    entry = fileserver.get_entry(token)
    fileserver.unregister(token, delete_file=False)
    assert entry.path.is_file()
    monkeypatch.setattr(fileserver.time, 'time', lambda: entry.expires_at + 1)
    cleanup_once(monkeypatch)
    assert not entry.path.exists()


def test_revocation_retries_after_temporary_storage_error(publication, monkeypatch):
    token, _ = publication
    path = fileserver.get_entry(token).path
    unlink = Path.unlink

    def temporarily_read_only(target, *args, **kwargs):
        if target == path:
            raise PermissionError('test volume is read-only')
        return unlink(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', temporarily_read_only)
        fileserver.unregister(token, delete_file=True)
        restart()
        assert fileserver.get_entry(token) is None
        assert path.exists()
    cleanup_once(monkeypatch)
    assert not path.exists()
    assert fileserver.get_entry(token) is None


def test_restore_preserves_registered_file_when_sidecar_sorts_first(publication, monkeypatch):
    token, download_id = publication
    entry = fileserver.get_entry(token)
    entry.attempts = 1
    entry.bytes_sent = 2
    entry.ranges = [[0, 2]]
    fileserver._persist(token[:32], entry)
    sidecar = entry.path.with_name('extra.txt')
    sidecar.write_bytes(b'synthetic sidecar')
    original_iterdir = Path.iterdir

    def sidecar_first(path):
        children = original_iterdir(path)
        if path == entry.path.parent:
            return iter(sorted(children, key=lambda child: child != sidecar))
        return children

    monkeypatch.setattr(Path, 'iterdir', sidecar_first)
    restart()
    restored = fileserver.get_entry(token)
    assert restored is not None
    assert restored.path == entry.path
    assert restored.path.read_bytes() == b'synthetic media'
    assert (restored.download_id, restored.attempts, restored.bytes_sent, restored.ranges) == (
        download_id, 1, 2, [[0, 2]],
    )


def test_restore_legacy_file_without_database_record(storage):
    key = uuid.uuid4().hex
    directory = storage / 'fileserver' / key
    directory.mkdir(parents=True)
    path = directory / 'legacy.bin'
    path.write_bytes(b'synthetic legacy media')
    assert key not in db.list_deliveries()
    restart()
    restored = fileserver.get_entry(fileserver.token_for_key(key))
    assert restored is not None
    assert restored.path == path
    assert restored.path.read_bytes() == b'synthetic legacy media'
