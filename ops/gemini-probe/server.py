"""One synthetic Gemini vision call on startup. No Telegram, Sheets, or database."""

import base64
import http.client
import json
import os
import re
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


MODEL = 'gemini-3.5-flash'
FALLBACK_MODEL = 'gemini-3.5-flash-lite'
HOST = 'generativelanguage.googleapis.com'


def red_png():
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    size = 64
    header = struct.pack('>IIBBBBB', size, size, 8, 2, 0, 0, 0)
    scanline = b'\0' + b'\xff\0\0' * size
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(scanline * size)) + chunk(b'IEND', b'')


def call_gemini(key, model):
    image = base64.b64encode(red_png()).decode('ascii')
    payload = {'contents': [{'parts': [
        {'text': 'What is the dominant color of this image? Answer with only the English color name.'},
        {'inline_data': {'mime_type': 'image/png', 'data': image}},
    ]}], 'generationConfig': {'maxOutputTokens': 256}}
    result = {'model': model}
    connection = http.client.HTTPSConnection(HOST, timeout=35)
    try:
        connection.request('POST', f'/v1beta/models/{model}:generateContent', json.dumps(payload), {
            'Content-Type': 'application/json',
            'x-goog-api-key': key,
        })
        response = connection.getresponse()
        result['http'] = response.status
        body = json.loads(response.read(262144))
        if response.status == 200:
            parts = body['candidates'][0]['content']['parts']
            reply = ''.join(part.get('text', '') for part in parts if not part.get('thought'))
            result['read_sample_correctly'] = bool(re.search(r'\bred\b', reply, re.IGNORECASE))
        else:
            error = body.get('error') or {}
            status = error.get('status', '')
            if isinstance(status, str) and re.fullmatch(r'[A-Z_]{3,40}', status):
                result['status'] = status
            result['location_error'] = 'user location is not supported' in error.get('message', '').lower()
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        result['error_type'] = type(exc).__name__
    finally:
        connection.close()
    return result


def probe():
    key = os.environ.get('GEMINI_API_KEY', '').strip()
    if not key:
        print('GEMINI_PROBE ' + json.dumps({'state': 'missing_key'}), flush=True)
        return

    for attempt, model in enumerate((MODEL, MODEL, FALLBACK_MODEL), start=1):
        result = call_gemini(key, model)
        print('GEMINI_PROBE ' + json.dumps({'attempt': attempt, **result}), flush=True)
        if result.get('http') not in (500, 502, 503, 504):
            return
        if attempt < 3:
            time.sleep(attempt * 2)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._health(send_body=True)

    def do_HEAD(self):
        self._health(send_body=False)

    def _health(self, send_body):
        if self.path.split('?', 1)[0] not in ('/', '/healthz'):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.end_headers()
        if send_body:
            self.wfile.write(b'probe service ready\n')

    def log_message(self, _format, *_args):
        pass


if __name__ == '__main__':
    with ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '10000'))), HealthHandler) as server:
        threading.Thread(target=probe, daemon=True).start()
        server.serve_forever()
