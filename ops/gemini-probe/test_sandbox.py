import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, call, patch

from server import read_receipt, red_png
from telegram_sandbox import SandboxError, TestBot, TestLedger, validate_receipt


class TelegramSandboxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ledger = TestLedger(Path(temporary.name) / 'ledger.sqlite3')
        self.parser = Mock(return_value=(2_000_000, '2026-12-03', 'CHI', 'NGUYEN VAN MAU', 'Thanh toán mẫu'))
        self.bot = TestBot('99999:fake-fixture-not-a-real-token', 12345,
                           'https://gido-gemini-oregon-probe.onrender.com/telegram-test-webhook', self.parser, self.ledger)
        self.bot.api = Mock(return_value={'file_path': 'photos/file_1.png'})
        self.bot._request = Mock(return_value=red_png())
        self.bot.send = Mock()
        self.chat = {'id': 12345, 'type': 'private'}
        self.photo = {'message': {'chat': self.chat, 'from': {'id': 12345}, 'photo': [{'file_id': 'fixture-file'}]}}

    def test_preview_confirmation_and_photo_replay(self):
        self.bot.handle(self.photo)
        self.assertIn('2.000.000 đ', self.bot.send.call_args.args[0])
        self.assertIn('2026-12-03', self.bot.send.call_args.args[0])
        self.assertIn('Người nhận: NGUYEN VAN MAU', self.bot.send.call_args.args[0])
        self.assertIn('Nội dung chuyển khoản: Thanh toán mẫu', self.bot.send.call_args.args[0])
        preview = self.bot.send.call_args.args[0]
        button = self.bot.send.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.assertRegex(button, r'^confirm-test:1:[a-f0-9]{24}$')

        self.bot.handle(self.photo)
        self.assertEqual(self.parser.call_count, 1)
        callback = {'callback_query': {'id': 'fixture-click', 'data': button, 'from': {'id': 12345},
                                       'message': {'chat': self.chat, 'message_id': 100, 'text': preview}}}
        self.bot.handle(callback)
        answer, edit = self.bot.api.call_args_list[-2:]
        self.assertEqual(answer, call('answerCallbackQuery', callback_query_id='fixture-click',
                                      text='Đã ghi sổ thử.'))
        self.assertEqual(edit.args, ('editMessageText',))
        self.assertEqual(edit.kwargs['reply_markup'], {'inline_keyboard': []})
        self.assertIn('✅ Đã ghi sổ thử.', edit.kwargs['text'])
        self.assertIn('Nội dung chuyển khoản: Thanh toán mẫu', edit.kwargs['text'])
        self.bot.handle(callback)
        self.assertEqual(self.bot.api.call_args.kwargs['text'], 'Biên lai này đã được ghi sổ thử.')
        self.bot.handle(self.photo)
        self.assertIn('dòng #1', self.bot.send.call_args.args[0])
        self.assertEqual(self.parser.call_count, 1)

    def test_old_buttons_cannot_confirm_a_different_receipt_with_the_same_row_number(self):
        self.bot.handle(self.photo)
        old_button = self.bot.send.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.bot.ledger = TestLedger(self.ledger.path.with_name('fresh-ledger.sqlite3'))
        new_image = red_png() + b'new image fixture'
        self.bot._request.return_value = new_image
        self.bot.handle(self.photo)
        new_button = self.bot.send.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]['callback_data']
        self.assertRegex(new_button, r'^confirm-test:1:[a-f0-9]{24}$')
        self.assertNotEqual(old_button, new_button)
        fingerprint = hashlib.sha256(new_image).hexdigest()

        callback = {'callback_query': {'id': 'fixture-click', 'from': {'id': 12345},
                                       'message': {'chat': self.chat}}}
        for button in (old_button, 'confirm-test:1'):
            callback['callback_query']['data'] = button
            self.bot.handle(callback)
            self.assertIn('đã hết hạn', self.bot.api.call_args.kwargs['text'])
            self.assertIsNone(self.bot.ledger.find(fingerprint)['confirmed_at'])

        callback['callback_query']['data'] = new_button
        self.bot.handle(callback)
        self.assertEqual(self.bot.api.call_args.kwargs['text'], 'Đã ghi sổ thử.')
        self.assertIsNotNone(self.bot.ledger.find(fingerprint)['confirmed_at'])

    def test_missing_details_leave_receipt_available_for_confirmation(self):
        self.parser.return_value = validate_receipt({
            'amount_vnd': 2_000_000, 'transaction_date': '2026-12-03', 'direction': 'CHI',
            'recipient_name': None, 'transfer_note': ['unexpected structure'],
        })
        self.bot.handle(self.photo)
        self.assertIn('Người nhận: Không đọc được', self.bot.send.call_args.args[0])
        self.assertIn('Nội dung chuyển khoản: Không đọc được', self.bot.send.call_args.args[0])
        self.assertIn('inline_keyboard', self.bot.send.call_args.kwargs['reply_markup'])
        self.bot.handle(self.photo)
        self.assertEqual(self.parser.call_count, 1)

    def test_legacy_pending_receipt_gets_details_without_creating_another_entry(self):
        path = self.ledger.path.with_name('legacy.sqlite3')
        fingerprint = hashlib.sha256(red_png()).hexdigest()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute('''CREATE TABLE trial_receipts (
                id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, amount INTEGER NOT NULL,
                transaction_date TEXT NOT NULL, direction TEXT NOT NULL, confirmed_at TEXT
            )''')
            conn.execute('INSERT INTO trial_receipts VALUES (17, ?, 1750000, ?, ?, NULL)',
                         (fingerprint, '2026-12-03', 'CHI'))
        self.bot.ledger = TestLedger(path)
        self.bot.handle(self.photo)
        entry = self.bot.ledger.find(fingerprint)
        self.assertEqual((entry['id'], entry['amount'], entry['recipient_name'], entry['transfer_note']),
                         (17, 1_750_000, 'NGUYEN VAN MAU', 'Thanh toán mẫu'))
        self.assertRegex(entry['confirmation_token'], r'^[a-f0-9]{24}$')
        self.assertIn('1.750.000 đ', self.bot.send.call_args.args[0])
        self.assertIn('Nội dung chuyển khoản: Thanh toán mẫu', self.bot.send.call_args.args[0])

    def test_unapproved_chat_does_not_download_or_parse(self):
        self.photo['message']['chat'] = {'id': 67890, 'type': 'private'}
        self.bot.handle(self.photo)
        self.bot.api.assert_not_called()
        self.bot._request.assert_not_called()
        self.parser.assert_not_called()

    def test_production_bot_token_cannot_register(self):
        self.bot.api.return_value = {'username': 'gidotien_bot', 'is_bot': True}
        self.bot.start()
        self.bot.api.assert_called_once_with('getMe')
        self.assertFalse(self.bot.active)

    def test_approved_bot_registers_only_with_no_conflicting_webhook(self):
        for existing_url in ('', self.bot.webhook, 'https://another-service.example/webhook'):
            with self.subTest(existing_url=existing_url), patch('telegram_sandbox.threading.Thread') as worker:
                self.bot.active = False
                self.bot.api.reset_mock()
                self.bot.api.side_effect = [
                    {'username': 'gidobaocao_bot', 'is_bot': True},
                    {'url': existing_url},
                    True,
                ]
                self.bot.start()
                expected_calls = [call('getMe'), call('getWebhookInfo')]
                if existing_url in ('', self.bot.webhook):
                    expected_calls.append(call('setWebhook', url=self.bot.webhook, secret_token=self.bot._secret,
                                               allowed_updates=['message', 'callback_query']))
                    worker.return_value.start.assert_called_once()
                    self.assertTrue(self.bot.active)
                else:
                    worker.assert_not_called()
                    self.assertFalse(self.bot.active)
                self.assertEqual(self.bot.api.call_args_list, expected_calls)

    def test_invalid_image_data_is_rejected_without_confirmation(self):
        self.parser.side_effect = SandboxError('Ảnh chưa đủ rõ.')
        self.bot.handle(self.photo)
        self.bot.send.assert_called_once_with('Ảnh chưa đủ rõ.')

    def test_receipt_validator_rejects_uncertain_amount_or_date(self):
        for invalid_amount, invalid_date in [(0, '2026-12-03'), (True, '2026-12-03'), (50, '2026-02-30'), (50, '3-Dec')]:
            with self.subTest(invalid_amount=invalid_amount, invalid_date=invalid_date):
                with self.assertRaises(ValueError):
                    validate_receipt({'amount_vnd': invalid_amount, 'transaction_date': invalid_date, 'direction': 'CHI'})

    def test_receipt_generation_uses_alternate_model_on_503(self):
        response = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [
            {'text': '{"amount_vnd":2000000,"transaction_date":"2026-12-03","direction":"CHI",'
                     '"recipient_name":"NGUYEN VAN MAU","transfer_note":"Thanh toán mẫu"}'},
        ]}}]}
        with patch.dict('os.environ', {'GEMINI_API_KEY': 'fake-key'}), \
             patch('server.generate_content', side_effect=[(503, {}), (200, response)]) as gemini:
            self.assertEqual(read_receipt(red_png(), 'image/png'),
                             (2_000_000, '2026-12-03', 'CHI', 'NGUYEN VAN MAU', 'Thanh toán mẫu'))
        self.assertEqual([c.args[1] for c in gemini.call_args_list], ['gemini-3.5-flash', 'gemini-3.5-flash-lite'])


if __name__ == '__main__':
    unittest.main()
