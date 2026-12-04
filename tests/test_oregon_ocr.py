import base64
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

from app.models import CashAdvanceBillMedia, CashAdvanceMonthly, CashAdvanceTransaction, CashflowReceiptState
from app.services import cashflow_bot_service as bot


OREGON_DIR = str(Path(__file__).resolve().parent.parent / 'ops' / 'gemini-probe')
if OREGON_DIR not in sys.path:
    sys.path.insert(0, OREGON_DIR)

import ocr_service  # noqa: E402
from server import HealthHandler, red_png  # noqa: E402


@pytest.fixture
def oregon_server(monkeypatch):
    monkeypatch.setenv('OCR_SERVICE_TOKEN', 'test-oregon-bearer-secret')
    monkeypatch.setenv('GEMINI_API_KEY', 'test-gemini-key')
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), HealthHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv('OCR_SERVICE_URL', f'http://127.0.0.1:{port}')
    monkeypatch.setenv('OCR_SERVICE_TIMEOUT', '10')
    try:
        yield f'http://127.0.0.1:{port}'
    finally:
        httpd.shutdown()
        httpd.server_close()


def _gemini_json_response(payload):
    return (200, {
        'candidates': [{
            'finishReason': 'STOP',
            'content': {
                'parts': [
                    {'text': 'internal reasoning', 'thought': True},
                    {'text': json.dumps(payload, ensure_ascii=False)},
                ]
            },
        }]
    })


def _setup_telegram_mocks(monkeypatch, image_bytes=None):
    sent_messages = []
    sent_photos = []
    answered_callbacks = []
    deleted_messages = []
    edited_markups = []

    if image_bytes is None:
        image_bytes = red_png()

    def fake_send(chat_id, text, reply_markup=None, reply_to_message_id=None):
        msg_id = 1000 + len(sent_messages)
        sent_messages.append({
            'chat_id': str(chat_id),
            'text': text,
            'reply_markup': reply_markup,
            'reply_to_message_id': reply_to_message_id,
            'message_id': msg_id,
        })
        return {'ok': True, 'result': {'message_id': msg_id}}

    def fake_send_photo(chat_id, photo_bytes, caption=None, reply_to_message_id=None):
        sent_photos.append({'chat_id': str(chat_id), 'bytes': photo_bytes, 'caption': caption})
        return {'ok': True}

    def fake_answer(cq_id, text=None):
        answered_callbacks.append({'cq_id': cq_id, 'text': text})

    def fake_delete(chat_id, message_id):
        deleted_messages.append((str(chat_id), message_id))

    def fake_edit_markup(chat_id, message_id):
        edited_markups.append((str(chat_id), message_id))

    def fake_get(url, *args, **kwargs):
        if 'getFile' in url:
            return Mock(status_code=200, json=Mock(return_value={'ok': True, 'result': {'file_path': 'photos/receipt.png'}}))
        if '/file/bot' in url:
            return Mock(status_code=200, content=image_bytes)
        raise AssertionError(f'Unexpected GET URL: {url}')

    monkeypatch.setattr(bot, 'ALLOWED_CHAT_IDS', ['-5294577893'])
    monkeypatch.setattr(bot, 'get_cashflow_bot_token', lambda: 'test-bot-token')
    monkeypatch.setattr(bot, 'send_telegram_message', fake_send)
    monkeypatch.setattr(bot, 'send_telegram_photo', fake_send_photo)
    monkeypatch.setattr(bot, 'answer_callback_query', fake_answer)
    monkeypatch.setattr(bot, 'delete_telegram_message', fake_delete)
    monkeypatch.setattr(bot, 'edit_message_reply_markup', fake_edit_markup)
    monkeypatch.setattr(bot, 'get_google_access_token', lambda: None)
    monkeypatch.setattr(bot.requests, 'get', fake_get)

    return {
        'sent_messages': sent_messages,
        'sent_photos': sent_photos,
        'answered_callbacks': answered_callbacks,
        'deleted_messages': deleted_messages,
        'edited_markups': edited_markups,
    }


def test_webhook_to_oregon_ocr_to_sheet_and_dedup(client, app, oregon_server, monkeypatch):
    bot._pending_confirmations.clear()
    monkeypatch.setenv('TELEGRAM_SECRET_TOKEN', 'tg-webhook-secret-test')
    tg = _setup_telegram_mocks(monkeypatch, image_bytes=red_png() + b'-sample-1')

    sheet_writes = []

    def fake_append(data, public_url):
        sheet_writes.append((data, public_url))
        return ('Tháng 12-2026', 7, 12, 2026)

    def fake_sync(month, year):
        m = CashAdvanceMonthly.query.filter_by(month=month, year=year).first()
        if not m:
            m = CashAdvanceMonthly(month=month, year=year)
            bot.db.session.add(m)
            bot.db.session.flush()
        ext_id = sheet_writes[-1][1].split('/bill/')[-1]
        if not CashAdvanceTransaction.query.filter_by(external_id=ext_id).first():
            bot.db.session.add(CashAdvanceTransaction(
                monthly_id=m.id, month=month, year=year, row_index=7,
                external_id=ext_id, content=sheet_writes[-1][0]['noi_dung'],
                tuan_chi=-float(sheet_writes[-1][0]['so_tien']),
                partner_amount=float(sheet_writes[-1][0]['so_tien']),
            ))
            bot.db.session.commit()
        return m, None

    monkeypatch.setattr(bot, 'append_transaction_to_sheet', fake_append)
    monkeypatch.setattr(bot, 'sync_month_from_google', fake_sync)

    gemini_payload = _gemini_json_response({
        'is_qr_request': False,
        'loai': 'CHI',
        'so_tien': 2500000,
        'nguoi_giao_dich': 'NHA XE MINH ANH',
        'noi_dung': 'gido tt cuoc xe Lang Son',
        'nhan_vien': 'ĐỐI TÁC KHÁC',
        'nguon_thu': None,
        'ngay_giao_dich': '4-Dec',
    })

    photo_update = {
        'update_id': 900001,
        'message': {
            'message_id': 501,
            'chat': {'id': -1005294577893, 'type': 'supergroup'},
            'photo': [{'file_id': 'photo-id-1'}],
        },
    }

    with patch.object(ocr_service, 'generate_gemini_content', return_value=gemini_payload) as mock_gemini:
        # 1. First webhook delivery -> Oregon OCR -> preview message (no ledger write yet)
        res1 = client.post(
            '/advances/bot-webhook',
            headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'},
            json=photo_update,
        )
        assert res1.status_code == 200
        assert mock_gemini.call_count == 1
        assert len(sheet_writes) == 0

        preview_msgs = [m for m in tg['sent_messages'] if m.get('reply_markup')]
        assert len(preview_msgs) == 1
        cb_data = preview_msgs[0]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        assert cb_data.startswith('confirmtx_gido_')
        confirm_id = cb_data.split('confirmtx_', 1)[1]

        # 2. Telegram retries exact same update_id -> completely skipped (no extra OCR, no extra preview)
        res_replay = client.post(
            '/advances/bot-webhook',
            headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'},
            json=photo_update,
        )
        assert res_replay.status_code == 200
        assert mock_gemini.call_count == 1
        assert len([m for m in tg['sent_messages'] if m.get('reply_markup')]) == 1

        # 3. User re-sends exact same image in a new message while pending -> reuses same confirm_id, no re-OCR
        photo_resend_pending = {
            'update_id': 900002,
            'message': {
                'message_id': 502,
                'chat': {'id': -1005294577893, 'type': 'supergroup'},
                'photo': [{'file_id': 'photo-id-1'}],
            },
        }
        res_pending = client.post(
            '/advances/bot-webhook',
            headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'},
            json=photo_resend_pending,
        )
        assert res_pending.status_code == 200
        assert mock_gemini.call_count == 1
        assert tg['sent_messages'][-1]['reply_markup']['inline_keyboard'][0][0]['callback_data'] == cb_data

        # 4. User clicks Confirm -> writes 1 row to Google Sheet and syncs DB
        confirm_update = {
            'update_id': 900003,
            'callback_query': {
                'id': 'cq-confirm-1',
                'message': {'message_id': preview_msgs[0]['message_id'], 'chat': {'id': -1005294577893, 'type': 'supergroup'}},
                'data': cb_data,
            },
        }
        res_confirm = client.post(
            '/advances/bot-webhook',
            headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'},
            json=confirm_update,
        )
        assert res_confirm.status_code == 200
        assert len(sheet_writes) == 1
        assert sheet_writes[0][0]['so_tien'] == 2500000
        assert sheet_writes[0][0]['nhan_vien'] == 'ĐỐI TÁC KHÁC'

        # 5. User clicks Confirm a second time (new update_id) -> blocked, still 1 row
        confirm_repeat = {
            'update_id': 900004,
            'callback_query': {
                'id': 'cq-confirm-2',
                'message': {'message_id': preview_msgs[0]['message_id'], 'chat': {'id': -1005294577893, 'type': 'supergroup'}},
                'data': cb_data,
            },
        }
        res_confirm2 = client.post(
            '/advances/bot-webhook',
            headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'},
            json=confirm_repeat,
        )
        assert res_confirm2.status_code == 200
        assert len(sheet_writes) == 1
        assert any('đã được ghi sổ' in (a['text'] or '') for a in tg['answered_callbacks'])

        # 6. Auto-recovery must NOT revive an already-recorded confirmation
        with app.app_context():
            assert bot._get_pending_tx(confirm_id) is None
            state = bot.db.session.get(CashflowReceiptState, confirm_id)
            assert state.status == 'recorded'
            assert CashAdvanceBillMedia.query.count() == 1
            assert CashAdvanceTransaction.query.count() == 1

        # 7. User re-sends exact same photo after recording -> warns duplicate, 0 new OCR or rows
        photo_resend_after = {
            'update_id': 900005,
            'message': {
                'message_id': 503,
                'chat': {'id': -1005294577893, 'type': 'supergroup'},
                'photo': [{'file_id': 'photo-id-1'}],
            },
        }
        res_after = client.post(
            '/advances/bot-webhook',
            headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'},
            json=photo_resend_after,
        )
        assert res_after.status_code == 200
        assert mock_gemini.call_count == 1
        assert len(sheet_writes) == 1
        assert 'đã được ghi vào Sổ quỹ trước đó' in tg['sent_messages'][-1]['text']


def test_ocr_timeout_and_error_report_clearly_without_writing_ledger(client, app, oregon_server, monkeypatch):
    bot._pending_confirmations.clear()
    monkeypatch.setenv('TELEGRAM_SECRET_TOKEN', 'tg-webhook-secret-test')
    tg = _setup_telegram_mocks(monkeypatch, image_bytes=red_png() + b'-timeout-test')
    ledger_mock = Mock()
    monkeypatch.setattr(bot, 'append_transaction_to_sheet', ledger_mock)

    update = {
        'update_id': 900100,
        'message': {
            'message_id': 601,
            'chat': {'id': -1005294577893, 'type': 'supergroup'},
            'photo': [{'file_id': 'photo-timeout'}],
        },
    }

    with patch.object(ocr_service, 'generate_gemini_content', side_effect=TimeoutError('slow upstream')):
        res = client.post(
            '/advances/bot-webhook',
            headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'},
            json=update,
        )
    assert res.status_code == 200
    ledger_mock.assert_not_called()
    assert 'Hết thời gian chờ' in tg['sent_messages'][-1]['text']
    with app.app_context():
        assert CashAdvanceBillMedia.query.count() == 0
        assert CashflowReceiptState.query.count() == 0


def test_oregon_ocr_client_timeout_sanitizes_secrets(monkeypatch):
    monkeypatch.setenv('OCR_SERVICE_URL', 'https://gido-gemini-oregon-probe.onrender.com')
    monkeypatch.setenv('OCR_SERVICE_TOKEN', 'super-secret-bearer-xyz')

    def raise_timeout(*args, **kwargs):
        raise requests.Timeout('https://gido-gemini-oregon-probe.onrender.com super-secret-bearer-xyz')

    monkeypatch.setattr(bot.requests, 'post', raise_timeout)
    with pytest.raises(bot.OcrClientError) as exc_info:
        bot.extract_receipt_with_gemini('ZmFrZQ==', 'image/png')
    assert 'Hết thời gian chờ' in str(exc_info.value)
    assert 'super-secret-bearer-xyz' not in str(exc_info.value)


def test_oregon_qr_text_route_via_oregon_service(oregon_server):
    gemini_qr = _gemini_json_response({'amount': 5000000, 'add_info': 'gido ung lam hang'})
    with patch.object(ocr_service, 'generate_gemini_content', return_value=gemini_qr):
        parsed = bot.parse_qr_text_with_gemini('5tr ung lam hang')
    assert parsed == {'amount': 5000000, 'add_info': 'gido ung lam hang'}


def test_cancelled_receipt_allows_resubmission(client, app, oregon_server, monkeypatch):
    bot._pending_confirmations.clear()
    monkeypatch.setenv('TELEGRAM_SECRET_TOKEN', 'tg-webhook-secret-test')
    tg = _setup_telegram_mocks(monkeypatch, image_bytes=red_png() + b'-cancel-retry')
    gemini_payload = _gemini_json_response({
        'is_qr_request': False,
        'loai': 'THU',
        'so_tien': 10000000,
        'nguoi_giao_dich': 'CTY CP DVTM XUYEN BIEN GIOI GIC',
        'noi_dung': 'tam ung chi phi',
        'nhan_vien': None,
        'nguon_thu': 'CÔNG TY',
        'ngay_giao_dich': '4-Dec',
    })

    with patch.object(ocr_service, 'generate_gemini_content', return_value=gemini_payload) as mock_gemini:
        client.post('/advances/bot-webhook', headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'}, json={
            'update_id': 900201,
            'message': {'message_id': 701, 'chat': {'id': -1005294577893, 'type': 'supergroup'}, 'photo': [{'file_id': 'f1'}]},
        })
        cb_data = tg['sent_messages'][-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        confirm_id = cb_data.split('confirmtx_', 1)[1]

        client.post('/advances/bot-webhook', headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'}, json={
            'update_id': 900202,
            'callback_query': {
                'id': 'cq-cancel',
                'message': {'message_id': tg['sent_messages'][-1]['message_id'], 'chat': {'id': -1005294577893, 'type': 'supergroup'}},
                'data': f'canceltx_{confirm_id}',
            },
        })

        # Clicking old Confirm after cancel must NOT work
        client.post('/advances/bot-webhook', headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'}, json={
            'update_id': 900203,
            'callback_query': {
                'id': 'cq-old-confirm',
                'message': {'message_id': tg['sent_messages'][-2]['message_id'], 'chat': {'id': -1005294577893, 'type': 'supergroup'}},
                'data': cb_data,
            },
        })
        assert 'hết hạn' in tg['sent_messages'][-1]['text']

        # Re-sending the cancelled photo IS allowed and generates a new preview
        client.post('/advances/bot-webhook', headers={'X-Telegram-Bot-Api-Secret-Token': 'tg-webhook-secret-test'}, json={
            'update_id': 900204,
            'message': {'message_id': 702, 'chat': {'id': -1005294577893, 'type': 'supergroup'}, 'photo': [{'file_id': 'f1'}]},
        })
        assert mock_gemini.call_count == 2
        new_cb = tg['sent_messages'][-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        assert new_cb != cb_data
