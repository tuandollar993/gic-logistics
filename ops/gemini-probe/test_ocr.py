import base64
import http.client
import json
import os
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import ocr_service
from server import HealthHandler, red_png


class OregonOcrEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(('127.0.0.1', 0), HealthHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _post(self, path, payload, token=None, trace_id='trace-test-1'):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        headers = {'Content-Type': 'application/json', 'X-Trace-Id': trace_id}
        if token is not None:
            headers['Authorization'] = f'Bearer {token}'
        try:
            conn.request('POST', path, json.dumps(payload), headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode('utf-8'))
        finally:
            conn.close()

    def test_requires_configured_token_and_valid_bearer(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('OCR_SERVICE_TOKEN', None)
            status, body = self._post('/ocr/receipt', {'image_b64': base64.b64encode(red_png()).decode()}, token='abc')
            self.assertEqual(status, 503)
            self.assertEqual(body['error_code'], 'OCR_NOT_CONFIGURED')

        with patch.dict(os.environ, {'OCR_SERVICE_TOKEN': 'secret-ocr-token'}):
            status, body = self._post('/ocr/receipt', {'image_b64': base64.b64encode(red_png()).decode()})
            self.assertEqual(status, 401)
            self.assertEqual(body['error_code'], 'UNAUTHORIZED')

            status, body = self._post('/ocr/receipt', {'image_b64': base64.b64encode(red_png()).decode()}, token='wrong')
            self.assertEqual(status, 401)
            self.assertEqual(body['error_code'], 'UNAUTHORIZED')

    def test_receipt_ocr_returns_production_schema_and_normalizes_fields(self):
        gemini_resp = {
            'candidates': [{
                'finishReason': 'STOP',
                'content': {
                    'parts': [
                        {'text': 'thinking...', 'thought': True},
                        {'text': json.dumps({
                            'is_qr_request': False,
                            'loai': 'chi',
                            'so_tien': 1500000,
                            'nguoi_giao_dich': 'TRAN VAN A',
                            'noi_dung': 'gido tt cuoc xe',
                            'nhan_vien': 'DOI TAC KHAC',
                            'nguon_thu': None,
                            'ngay_giao_dich': '2026-12-04',
                        })},
                    ]
                },
            }]
        }
        img_b64 = base64.b64encode(red_png()).decode('ascii')
        with patch.dict(os.environ, {'OCR_SERVICE_TOKEN': 'secret-ocr-token', 'GEMINI_API_KEY': 'fake-gemini-key'}), \
             patch.object(ocr_service, 'generate_gemini_content', return_value=(200, gemini_resp)) as mock_gemini:
            status, body = self._post('/ocr/receipt', {
                'image_b64': img_b64,
                'mime_type': 'image/png',
                'caption_text': 'chi cuoc xe',
                'trace_id': 'trace-receipt-01',
            }, token='secret-ocr-token')

        self.assertEqual(status, 200)
        self.assertTrue(body['ok'])
        self.assertEqual(body['trace_id'], 'trace-receipt-01')
        self.assertEqual(body['model'], 'gemini-3.5-flash')
        self.assertEqual(body['data'], {
            'is_qr_request': False,
            'bank_name': '',
            'account_no': '',
            'account_name': '',
            'qr_amount': 0,
            'qr_add_info': '',
            'loai': 'CHI',
            'so_tien': 1500000,
            'nguoi_giao_dich': 'TRAN VAN A',
            'noi_dung': 'gido tt cuoc xe',
            'nhan_vien': 'ĐỐI TÁC KHÁC',
            'nguon_thu': None,
            'ngay_giao_dich': '4-Dec',
        })
        self.assertIn('chi cuoc xe', mock_gemini.call_args.args[2]['contents'][0]['parts'][0]['text'])

    def test_receipt_ocr_preserves_vietqr_response(self):
        gemini_resp = {
            'candidates': [{
                'finishReason': 'STOP',
                'content': {'parts': [{'text': json.dumps({
                    'is_qr_request': True,
                    'bank_name': 'MB Bank',
                    'account_no': '0987 654 321',
                    'account_name': 'NGUYEN VAN B',
                    'qr_amount': 5000000,
                    'qr_add_info': 'gido ung lam hang',
                })}]},
            }]
        }
        img_b64 = base64.b64encode(red_png()).decode('ascii')
        with patch.dict(os.environ, {'OCR_SERVICE_TOKEN': 'secret-ocr-token', 'GEMINI_API_KEY': 'fake-gemini-key'}), \
             patch.object(ocr_service, 'generate_gemini_content', return_value=(200, gemini_resp)):
            status, body = self._post('/ocr/receipt', {'image_b64': img_b64, 'mime_type': 'image/png'}, token='secret-ocr-token')

        self.assertEqual(status, 200)
        self.assertTrue(body['data']['is_qr_request'])
        self.assertEqual(body['data']['account_no'], '0987654321')
        self.assertEqual(body['data']['qr_amount'], 5000000)

    def test_timeout_and_unreadable_receipt_return_clean_errors(self):
        img_b64 = base64.b64encode(red_png()).decode('ascii')
        with patch.dict(os.environ, {'OCR_SERVICE_TOKEN': 'secret-ocr-token', 'GEMINI_API_KEY': 'fake-gemini-key'}), \
             patch.object(ocr_service, 'generate_gemini_content', side_effect=TimeoutError('timed out')):
            status, body = self._post('/ocr/receipt', {'image_b64': img_b64, 'mime_type': 'image/png'}, token='secret-ocr-token')
            self.assertEqual(status, 504)
            self.assertFalse(body['ok'])
            self.assertEqual(body['error_code'], 'UPSTREAM_TIMEOUT')

        bad_resp = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': '{"loai":"CHI","so_tien":0}'}]}}]}
        with patch.dict(os.environ, {'OCR_SERVICE_TOKEN': 'secret-ocr-token', 'GEMINI_API_KEY': 'fake-gemini-key'}), \
             patch.object(ocr_service, 'generate_gemini_content', return_value=(200, bad_resp)):
            status, body = self._post('/ocr/receipt', {'image_b64': img_b64, 'mime_type': 'image/png'}, token='secret-ocr-token')
            self.assertEqual(status, 422)
            self.assertFalse(body['ok'])
            self.assertEqual(body['error_code'], 'OCR_UNREADABLE')

    def test_qr_text_endpoint(self):
        gemini_resp = {
            'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': '{"amount": 2500000, "add_info": "gido tt phi nang ha"}'}]}}]
        }
        with patch.dict(os.environ, {'OCR_SERVICE_TOKEN': 'secret-ocr-token', 'GEMINI_API_KEY': 'fake-gemini-key'}), \
             patch.object(ocr_service, 'generate_gemini_content', return_value=(200, gemini_resp)):
            status, body = self._post('/ocr/qr-text', {'text': '2tr5 tt phi nang ha'}, token='secret-ocr-token')
        self.assertEqual(status, 200)
        self.assertEqual(body['data'], {'amount': 2500000, 'add_info': 'gido tt phi nang ha'})


if __name__ == '__main__':
    unittest.main()
