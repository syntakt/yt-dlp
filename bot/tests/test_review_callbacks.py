"""User-visible callback and retry behavior with isolated Telegram and media workers."""

import asyncio
from contextlib import suppress
from types import SimpleNamespace
from unittest import mock

import pytest
from telegram import Bot, Update
from telegram.error import NetworkError
from telegram.ext import CallbackQueryHandler

import bot
import config
import database as db
import downloader
import feature_store
import features
import fileserver
from test_user_workflows import URL, context, info


async def dispatch(handler, update, ctx):
    def create_task(coro, *, update, name):
        return asyncio.create_task(coro, name=name)

    ctx.application = SimpleNamespace(create_task=create_task)
    await handler(update, ctx)
    await asyncio.gather(*ctx.bot_data.get('_update_tasks', ()))


def group_callback(api, user_id, dl_id):
    data = f'deliver:{dl_id}:tg'
    return Update.de_json({'update_id': user_id, 'callback_query': {
        'id': str(user_id), 'chat_instance': 'group', 'data': data,
        'from': {'id': user_id, 'is_bot': False, 'first_name': 'Participant'},
        'message': {'message_id': 10, 'date': 1, 'text': 'Выберите доставку',
                    'chat': {'id': -100123, 'type': 'supergroup', 'title': 'Group'},
                    'from': {'id': 300, 'is_bot': True, 'first_name': 'Bot'},
                    'reply_markup': {'inline_keyboard': [[{'text': 'Telegram', 'callback_data': data}]]}},
    }}, api)


def test_group_delivery_preserves_owner_menu_and_answers_once(tmp_path, monkeypatch):
    async def run():
        owner, participant = 101, 202
        for user_id in (owner, participant):
            db.upsert_user(user_id, '', '')
            db.approve_user(user_id, 0)
        dl_id = db.add_download(owner, URL)
        db.update_download(dl_id, title='Example', status='ready')
        source = tmp_path / 'example.mp4'
        source.write_bytes(b'media')
        fileserver.move_and_register(source, download_id=dl_id)
        delivery = mock.AsyncMock(return_value=None)
        monkeypatch.setattr(bot, '_deliver_file_with_progress', delivery)

        async def press(user_id):
            api = mock.Mock(spec=Bot)
            update = group_callback(api, user_id, dl_id)
            assert CallbackQueryHandler(bot.handle_callback).check_update(update)
            ctx = SimpleNamespace(bot=api, user_data={}, bot_data={}, chat_data={})
            await dispatch(bot.handle_callback, update, ctx)
            return api

        other_api = await press(participant)
        delivery.assert_not_awaited()
        assert db.get_delivery(dl_id, owner) and not db.get_delivery(dl_id, participant)
        owner_api = await press(owner)
        delivery.assert_awaited_once()
        assert delivery.await_args.args[0] == -100123
        assert db.get_user_history(owner)[0]['status'] == 'done'
        owner_api.answer_callback_query.assert_awaited_once()
        other_api.edit_message_text.assert_not_awaited()
        other_api.edit_message_reply_markup.assert_not_awaited()
        other_api.delete_message.assert_not_awaited()
        other_api.answer_callback_query.assert_awaited_once()
        answered_with_text = bool(other_api.answer_callback_query.await_args.kwargs.get('text'))
        assert int(answered_with_text) + other_api.send_message.await_count == 1

    monkeypatch.setattr(config, 'DOWNLOAD_DIR', tmp_path)
    monkeypatch.setattr(config, 'AUTO_DELETE_SECONDS', 0)
    monkeypatch.setattr(config, 'TRANSIENT_DELETE_SECONDS', 0)
    monkeypatch.setattr(bot, '_USER_ACTIONS', {})
    monkeypatch.setattr(fileserver, '_registry', {})
    asyncio.run(run())


@pytest.mark.parametrize(('failure', 'expected_status'), [('status-message', 'error'), ('shutdown', 'cancelled')],
                         ids=['status-message', 'shutdown'])
def test_interrupted_torrent_finalizes_history_and_source(tmp_path, monkeypatch, failure, expected_status):
    async def run():
        query, ctx, _ = context()
        source = tmp_path / 'example.torrent'
        source.write_bytes(b'fixture')
        meta = downloader.TorrentMeta(name='Example', total_size=5, files=['example.mp4'], source=str(source))
        bot._remember_torrent_session(ctx, 'example', meta)
        worker = mock.AsyncMock(side_effect=asyncio.CancelledError())
        monkeypatch.setattr(bot, 'download_torrent', worker)
        if failure == 'status-message':
            query.message.edit_text.side_effect = NetworkError('offline')
            ctx.bot.send_message.side_effect = NetworkError('offline')
            with suppress(NetworkError):
                await bot._handle_torrent_callback(query, ctx, 'example')
            worker.assert_not_awaited()
        else:
            with pytest.raises(asyncio.CancelledError):
                await bot._handle_torrent_callback(query, ctx, 'example')
            worker.assert_awaited_once()
        row, = db.get_user_history(query.from_user.id)
        assert (row['status'], bool(row['finished_at']), source.exists()) == (expected_status, True, False)
        assert not ctx.user_data.get('_cancel_flags')

    monkeypatch.setattr(config, 'ALLOW_TORRENTS', True)
    monkeypatch.setattr(config, 'DOWNLOAD_DIR', tmp_path)
    monkeypatch.setattr(bot, 'disk_has_capacity', lambda *args: True)
    asyncio.run(run())


def test_torrent_cancel_after_delivery_keeps_completed_history(tmp_path, monkeypatch):
    async def run():
        query, ctx, _ = context()
        source = tmp_path / 'example.torrent'
        source.write_bytes(b'fixture')
        meta = downloader.TorrentMeta('Example', 5, files=['example.mp4'], source=str(source))
        bot._remember_torrent_session(ctx, 'example', meta)

        async def download(*, output_dir, **kwargs):
            output_dir.mkdir(parents=True)
            media = output_dir / 'example.mp4'
            media.write_bytes(b'media')
            return [downloader.DownloadResult(True, media, file_size=5)]

        async def edit_status(*args, **kwargs):
            if ctx.bot.send_document.await_count:
                raise asyncio.CancelledError
            return query.message

        monkeypatch.setattr(bot, 'download_torrent', download)
        query.message.edit_text.side_effect = edit_status
        with pytest.raises(asyncio.CancelledError):
            await bot._handle_torrent_callback(query, ctx, 'example')
        ctx.bot.send_document.assert_awaited_once()
        row, = db.get_user_history(query.from_user.id)
        assert row['status'] == 'done' and row['finished_at']
        assert not db.get_delivery(row['id'], query.from_user.id)
        assert not source.exists()

    monkeypatch.setattr(config, 'ALLOW_TORRENTS', True)
    monkeypatch.setattr(config, 'DOWNLOAD_DIR', tmp_path)
    monkeypatch.setattr(config, 'LOCAL_API_SERVER', '')
    monkeypatch.setattr(bot, 'disk_has_capacity', lambda *args: True)
    monkeypatch.setattr(bot, '_has_fileserver', lambda: False)
    monkeypatch.setattr(fileserver, '_registry', {})
    asyncio.run(run())


@pytest.mark.parametrize('allowed', [False, True], ids=['disabled', 'enabled'])
def test_retry_saved_clip_obeys_current_setting(tmp_path, monkeypatch, allowed):
    async def run():
        _, ctx, update = context()
        user_id = update.effective_user.id
        original = db.add_download(user_id, URL)
        feature_store.save_job(original, user_id, URL, {
            'data': 'dl:v:best', 'options': feature_store.preferences(user_id), 'clip_range': [1, 4],
        })
        db.update_download(original, status='done')
        ctx.args = [str(original)]
        worker = mock.AsyncMock(return_value=downloader.DownloadResult(False, error='fixture'))
        monkeypatch.setattr(bot, 'download_video', worker)
        monkeypatch.setattr(features.worker_rpc, 'get_video_info', mock.AsyncMock(return_value=info()))
        await dispatch(features.Features(bot).retry, update, ctx)
        if allowed:
            worker.assert_awaited_once()
            assert tuple(worker.await_args.kwargs['clip_range']) == (1, 4)
        else:
            worker.assert_not_awaited()

    monkeypatch.setattr(config, 'ALLOW_CLIPS', allowed)
    monkeypatch.setattr(config, 'TRUST_EXTERNAL_NETWORK_FOR_SSRF', True)
    monkeypatch.setattr(config, 'DOWNLOAD_DIR', tmp_path)
    monkeypatch.setattr(bot, '_USER_ACTIONS', {})
    monkeypatch.setattr(bot, 'disk_has_capacity', lambda *args: True)
    asyncio.run(run())
