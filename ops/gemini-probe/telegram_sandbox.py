"""Test-bot webhook and disposable receipt ledger. No production integrations."""

import hashlib
import hmac
import http.client
import json
import os
import queue
import re
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit


MAX_PHOTO_BYTES = 5 * 1024 * 1024
TEST_HOST = 'gido-gemini-oregon-probe.onrender.com'
TEST_BOT_USERNAME = 'gidobaocao_bot'
REVIEW_REMINDER = 'Đối chiếu thông tin trước khi xác nhận.'


class SandboxError(RuntimeError):
    """Public-safe error for the test bot."""


def _receipt_text(value, max_length):
    if not isinstance(value, str):
        return ''
    text = ' '.join(value.split())
    if len(text) > max_length or not text.isprintable():
        return ''
    return text


def validate_receipt(data):
    if not isinstance(data, dict):
        raise ValueError('not a receipt object')
    amount = data.get('amount_vnd')
    day = data.get('transaction_date')
    direction = data.get('direction')
    if type(amount) is not int or not 0 < amount <= 10**15 or direction not in ('THU', 'CHI'):
        raise ValueError('invalid amount or direction')
    if not isinstance(day, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        raise ValueError('invalid date format')
    recipient_name = _receipt_text(data.get('recipient_name'), max_length=160)
    transfer_note = _receipt_text(data.get('transfer_note'), max_length=1000)
    return amount, date.fromisoformat(day).isoformat(), direction, recipient_name, transfer_note


class TestLedger:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('''CREATE TABLE IF NOT EXISTS trial_receipts (
                id INTEGER PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                amount INTEGER NOT NULL,
                transaction_date TEXT NOT NULL,
                direction TEXT NOT NULL,
                confirmed_at TEXT,
                recipient_name TEXT,
                transfer_note TEXT,
                confirmation_token TEXT
            )''')
            columns = {row[1] for row in conn.execute('PRAGMA table_info(trial_receipts)')}
            for column in ('recipient_name', 'transfer_note'):
                if column not in columns:
                    conn.execute(f'ALTER TABLE trial_receipts ADD COLUMN {column} TEXT')
            if 'confirmation_token' not in columns:
                conn.execute('ALTER TABLE trial_receipts ADD COLUMN confirmation_token TEXT')
                conn.execute('UPDATE trial_receipts SET confirmation_token = lower(hex(randomblob(12)))')

    def find(self, fingerprint):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute('''SELECT id, amount, transaction_date, direction, confirmed_at,
                                          recipient_name, transfer_note, confirmation_token
                                   FROM trial_receipts WHERE fingerprint = ?''', (fingerprint,)).fetchone()

    def add_pending(self, fingerprint, receipt):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('''INSERT INTO trial_receipts
                                (fingerprint, amount, transaction_date, direction,
                                 recipient_name, transfer_note, confirmation_token)
                            VALUES (?, ?, ?, ?, ?, ?, lower(hex(randomblob(12))))
                            ON CONFLICT(fingerprint) DO UPDATE SET
                                recipient_name = excluded.recipient_name, transfer_note = excluded.transfer_note
                            WHERE confirmed_at IS NULL AND recipient_name IS NULL AND transfer_note IS NULL''',
                         (fingerprint, *receipt))
        return self.find(fingerprint)

    def confirm(self, receipt_id, confirmation_token):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            identity = (receipt_id, confirmation_token)
            updated = conn.execute('''UPDATE trial_receipts SET confirmed_at = CURRENT_TIMESTAMP
                                      WHERE id = ? AND confirmation_token = ? AND confirmed_at IS NULL''', identity)
            if updated.rowcount:
                return 'recorded'
            row = conn.execute('SELECT 1 FROM trial_receipts WHERE id = ? AND confirmation_token = ?',
                               identity).fetchone()
            return 'already_recorded' if row else 'expired'


def _photo_mime(data):
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    raise SandboxError('Chỉ nhận ảnh JPEG, PNG hoặc WebP trong luồng thử.')


class TestBot:
    def __init__(self, token, chat_id, webhook, read_receipt, ledger):
        self._token = token
        self.chat_id = chat_id
        self.webhook = webhook
        self._secret = hmac.new(token.encode(), webhook.encode(), hashlib.sha256).hexdigest()
        self.read_receipt = read_receipt
        self.ledger = ledger
        self.active = False
        self.updates = queue.Queue(maxsize=12)

    @classmethod
    def from_env(cls, read_receipt):
        token = os.environ.get('GIDO_TEST_TELEGRAM_BOT_TOKEN', '').strip()
        chat_id = os.environ.get('GIDO_TEST_TELEGRAM_CHAT_ID', '').strip()
        base = urlsplit(os.environ.get('RENDER_EXTERNAL_URL', ''))
        if not re.fullmatch(r'\d{5,20}:[A-Za-z0-9_-]{20,}', token):
            raise SandboxError('cần token BotFather dành riêng cho bot thử')
        if not re.fullmatch(r'[1-9]\d{3,17}', chat_id):
            raise SandboxError('cần ID cuộc trò chuyện riêng với bot thử')
        if base.scheme != 'https' or base.netloc != TEST_HOST or base.path not in ('', '/') or base.query or base.fragment:
            raise SandboxError('webhook chỉ được đăng ký trên service Oregon thử nghiệm')
        ledger = TestLedger(Path(tempfile.gettempdir()) / f'gido-oregon-test-{chat_id}.sqlite3')
        return cls(token, int(chat_id), f'https://{TEST_HOST}/telegram-test-webhook', read_receipt, ledger)

    def authorizes(self, secret):
        return hmac.compare_digest(secret.encode(), self._secret.encode())

    def _request(self, method, path, payload, max_bytes):
        conn = http.client.HTTPSConnection('api.telegram.org', timeout=12)
        try:
            data = json.dumps(payload) if payload is not None else None
            conn.request(method, path, data, {'Content-Type': 'application/json'} if data is not None else {})
            response = conn.getresponse()
            if response.status != 200:
                raise SandboxError(f'Telegram từ chối yêu cầu (HTTP {response.status}).')
            data = response.read(max_bytes + 1)
        except (OSError, http.client.HTTPException):
            raise SandboxError('Telegram chưa phản hồi. Hãy thử lại.') from None
        finally:
            conn.close()
        if len(data) > max_bytes:
            raise SandboxError('Tệp vượt quá giới hạn 5 MB của bot thử.')
        return data

    def api(self, method, **payload):
        data = self._request('POST', f'/bot{self._token}/{method}', payload, 65536)
        try:
            response = json.loads(data)
            if response['ok'] is True:
                return response['result']
        except (KeyError, TypeError, ValueError):
            pass
        raise SandboxError('Telegram không trả kết quả hợp lệ cho bot thử.')

    def start(self):
        try:
            identity = self.api('getMe')
            username = str(identity.get('username', '')).lower()
            if identity.get('is_bot') is not True or username != TEST_BOT_USERNAME:
                raise SandboxError(f'webhook thử chỉ dành cho @{TEST_BOT_USERNAME}')
            existing_url = self.api('getWebhookInfo').get('url')
            if existing_url not in ('', self.webhook):
                raise SandboxError('bot thử đã có webhook khác')
            self.api('setWebhook', url=self.webhook, secret_token=self._secret,
                     allowed_updates=['message', 'callback_query'])
        except (AttributeError, SandboxError) as exc:
            reason = str(exc) if isinstance(exc, SandboxError) else 'Telegram trả danh tính không hợp lệ'
            print('GIDO_TELEGRAM_TEST ' + json.dumps({'state': 'disabled', 'reason': reason}), flush=True)
            return
        self.active = True
        print(f'GIDO_TELEGRAM_TEST active=1 username=@{username}', flush=True)
        threading.Thread(target=self._process_updates, daemon=True).start()

    def enqueue(self, update):
        try:
            self.updates.put_nowait(update)
            return True
        except queue.Full:
            return False

    def _process_updates(self):
        while True:
            try:
                self.handle(self.updates.get())
            except Exception as exc:
                print(f'GIDO_TELEGRAM_TEST handler_error={type(exc).__name__}', flush=True)
            finally:
                self.updates.task_done()

    def _allowed(self, chat, sender):
        return chat.get('type') == 'private' and chat.get('id') == self.chat_id and sender.get('id') == self.chat_id

    def send(self, text, **fields):
        self.api('sendMessage', chat_id=self.chat_id, text=text, **fields)

    def _confirm_receipt(self, callback):
        message = callback.get('message') or {}
        if not self._allowed(message.get('chat') or {}, callback.get('from') or {}):
            return

        data = callback.get('data') or ''
        match = re.fullmatch(r'confirm-test:([1-9]\d{0,12}):([a-f0-9]{24})', data)
        if match:
            status = self.ledger.confirm(int(match[1]), match[2])
        elif re.fullmatch(r'confirm-test:[1-9]\d{0,12}', data):
            status = 'expired'
        else:
            return

        reply = {
            'recorded': 'Đã ghi sổ thử.',
            'already_recorded': 'Biên lai này đã được ghi sổ thử.',
            'expired': 'Nút xác nhận đã hết hạn. Gửi lại ảnh để tạo bản xem trước mới.',
        }[status]
        print(f'GIDO_TELEGRAM_TEST confirmed={int(status == "recorded")} status={status}', flush=True)
        self.api('answerCallbackQuery', callback_query_id=callback['id'], text=reply)
        if status == 'recorded' and message.get('message_id') and message.get('text'):
            receipt_text = message['text'].removesuffix('\n' + REVIEW_REMINDER)
            self.api('editMessageText', chat_id=self.chat_id, message_id=message['message_id'],
                     text=f'{receipt_text}\n✅ {reply}', reply_markup={'inline_keyboard': []},
                     link_preview_options={'is_disabled': True})

    def handle(self, update):
        callback = update.get('callback_query')
        if callback:
            self._confirm_receipt(callback)
            return

        message = update.get('message') or {}
        if not self._allowed(message.get('chat') or {}, message.get('from') or {}):
            return
        photo = (message.get('photo') or [None])[-1] or message.get('document')
        if not photo:
            self.send('Bot thử Oregon. Gửi một ảnh biên lai mẫu đã che thông tin để kiểm tra đọc ảnh. Sổ thử được tách riêng.')
            return
        try:
            if not photo.get('file_id') or (photo.get('file_size') or 0) > MAX_PHOTO_BYTES:
                raise SandboxError('Cần một tệp ảnh nhỏ hơn 5 MB.')
            file = self.api('getFile', file_id=photo['file_id'])
            path = file.get('file_path') or ''
            if not re.fullmatch(r'[A-Za-z0-9_/-]+(?:\.[A-Za-z0-9]+)?', path):
                raise SandboxError('Telegram không trả đường dẫn ảnh hợp lệ.')
            image = self._request('GET', f'/file/bot{self._token}/{path}', None, MAX_PHOTO_BYTES)
            mime = _photo_mime(image)
            fingerprint = hashlib.sha256(image).hexdigest()
            row = self.ledger.find(fingerprint)
            legacy_preview = row is not None and (
                row['confirmed_at'] is None and row['recipient_name'] is None and row['transfer_note'] is None
            )
            if row is None or legacy_preview:
                row = self.ledger.add_pending(fingerprint, self.read_receipt(image, mime))
        except SandboxError as exc:
            self.send(str(exc))
            return
        receipt_id, amount, transaction_date, direction, confirmed, recipient_name, transfer_note, token = row
        if confirmed:
            self.send(f'Ảnh này đã ghi sổ thử ở dòng #{receipt_id}. Không tạo dòng mới.')
            print('GIDO_TELEGRAM_TEST duplicate=1', flush=True)
            return
        amount_label = f'{amount:,}'.replace(',', '.')
        recipient_name = recipient_name or 'Không đọc được'
        transfer_note = transfer_note or 'Không đọc được'
        self.send(f'BIÊN LAI THỬ #{receipt_id}\n{direction} {amount_label} đ\nNgày {transaction_date}\n'
                  f'Người nhận: {recipient_name}\nNội dung chuyển khoản: {transfer_note}\n{REVIEW_REMINDER}',
                  link_preview_options={'is_disabled': True},
                  reply_markup={'inline_keyboard': [[
                      {'text': 'Xác nhận ghi sổ thử', 'callback_data': f'confirm-test:{receipt_id}:{token}'}
                  ]]})
        print('GIDO_TELEGRAM_TEST preview=1', flush=True)
