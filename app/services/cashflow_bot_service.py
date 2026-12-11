import os
import re
import json
import time
import html
import uuid
import hashlib
import threading
import urllib.parse
import requests
import unicodedata
from datetime import datetime
from flask import has_app_context
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (
    CashAdvanceMonthly,
    CashAdvanceTransaction,
    CashAdvanceBillMedia,
    CashflowBotProcessedUpdate,
    CashflowReceiptState,
)
from app.services.advance_service import (
    GIDO_SPREADSHEET_ID,
    get_google_access_token,
    save_bill_media,
    sync_month_from_google,
    clean_amount
)

def get_cashflow_bot_token():
    tok = os.environ.get('CASHFLOW_BOT_TOKEN')
    if not tok:
        try:
            from flask import current_app
            tok = current_app.config.get('CASHFLOW_BOT_TOKEN', '')
        except Exception:
            pass
    return (tok or '').strip()

CASHFLOW_BOT_TOKEN = os.environ.get('CASHFLOW_BOT_TOKEN', '')
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')

def get_gemini_api_key():
    key = os.environ.get('GEMINI_API_KEY') or GEMINI_API_KEY
    if not key:
        from flask import current_app
        try:
            key = current_app.config.get('GEMINI_API_KEY', '')
        except Exception:
            pass
    return key


def get_ocr_service_url():
    url = os.environ.get('OCR_SERVICE_URL')
    if not url:
        try:
            from flask import current_app
            url = current_app.config.get('OCR_SERVICE_URL', '')
        except Exception:
            pass
    return (url or '').strip()


def get_ocr_service_token():
    tok = os.environ.get('OCR_SERVICE_TOKEN')
    if not tok:
        try:
            from flask import current_app
            tok = current_app.config.get('OCR_SERVICE_TOKEN', '')
        except Exception:
            pass
    return (tok or '').strip()


def get_ocr_service_timeout():
    raw = os.environ.get('OCR_SERVICE_TIMEOUT')
    if not raw:
        try:
            from flask import current_app
            raw = current_app.config.get('OCR_SERVICE_TIMEOUT', 60)
        except Exception:
            raw = 60
    try:
        val = int(raw)
        return max(5, min(val, 90))
    except Exception:
        return 60


class OcrClientError(RuntimeError):
    """Sanitized OCR client error safe to surface in logs and Telegram replies."""

ALLOWED_CHAT_IDS = [
    cid.strip() for cid in (os.environ.get('ALLOWED_CHAT_IDS') or os.environ.get('ALLOWED_CHAT_ID', '')).split(',')
    if cid.strip()
]

def get_allowed_chat_ids():
    import app.services.cashflow_bot_service as cbs
    if getattr(cbs, 'ALLOWED_CHAT_IDS', None):
        return [str(c).strip() for c in cbs.ALLOWED_CHAT_IDS if str(c).strip()]
    raw = os.environ.get('ALLOWED_CHAT_IDS') or os.environ.get('ALLOWED_CHAT_ID', '')
    if not raw:
        from flask import current_app
        try:
            raw = current_app.config.get('ALLOWED_CHAT_IDS', '') or current_app.config.get('ALLOWED_CHAT_ID', '')
        except Exception:
            pass
    if isinstance(raw, list):
        return [str(c).strip() for c in raw if str(c).strip()]
    return [c.strip() for c in str(raw).split(',') if c.strip()]

def is_chat_authorized(c_id, allowed_chats=None):
    if allowed_chats is None:
        allowed_chats = get_allowed_chat_ids()
    if not allowed_chats:
        return True
    s = str(c_id).strip()
    if s in allowed_chats:
        return True
    if s.startswith('-100') and ('-' + s[4:]) in allowed_chats:
        return True
    if s.startswith('-') and not s.startswith('-100') and ('-100' + s[1:]) in allowed_chats:
        return True
    return False

def are_chats_matching(c1, c2):
    if not c1 or not c2:
        return True
    s1, s2 = str(c1).strip(), str(c2).strip()
    if s1 == s2:
        return True
    if s1.startswith('-100') and ('-' + s1[4:]) == s2:
        return True
    if s2.startswith('-100') and ('-' + s2[4:]) == s1:
        return True
    return False

# Cache lưu trữ các giao dịch đang chờ bấm nút Xác nhận
_pending_confirmations = {}
_state_lock = threading.Lock()
_in_flight_confirms = set()


def _is_prod_runtime():
    return (
        os.getenv('FLASK_ENV') == 'production'
        or os.getenv('ENVIRONMENT') == 'production'
        or bool(os.getenv('RENDER'))
    )


def _generate_short_id():
    return f"gido_{hex(int(time.time() * 1000))[2:]}_{uuid.uuid4().hex[:6]}"


def _save_pending_tx(confirm_id, pending_data):
    _pending_confirmations[confirm_id] = pending_data
    try:
        import tempfile
        tmp_path = os.path.join(tempfile.gettempdir(), f"pending_tx_{confirm_id}.json")
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(pending_data, f, ensure_ascii=False)
    except Exception:
        pass


def _is_tx_already_finalized(confirm_id):
    if not has_app_context():
        return False
    try:
        existing_tx = CashAdvanceTransaction.query.filter_by(
            external_id=confirm_id, is_deleted=False
        ).first()
        if existing_tx:
            return True
        state = db.session.get(CashflowReceiptState, confirm_id)
        if state and state.status in ('recorded', 'cancelled', 'failed', 'processing'):
            return True
        media = db.session.get(CashAdvanceBillMedia, confirm_id)
        if media and media.transaction_id:
            return True
    except Exception:
        pass
    return False


def _get_pending_tx(confirm_id):
    if _is_tx_already_finalized(confirm_id):
        return None
    if confirm_id in _pending_confirmations:
        return _pending_confirmations[confirm_id]
    try:
        import tempfile
        tmp_path = os.path.join(tempfile.gettempdir(), f"pending_tx_{confirm_id}.json")
        if os.path.exists(tmp_path):
            with open(tmp_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                _pending_confirmations[confirm_id] = data
                return data
    except Exception:
        pass
    if has_app_context():
        try:
            state = db.session.get(CashflowReceiptState, confirm_id)
            if state and state.status == 'pending' and state.payload_json:
                data = json.loads(state.payload_json)
                _pending_confirmations[confirm_id] = data
                return data
        except Exception:
            pass
    # Phục hồi từ Supabase / PostgreSQL nếu server vừa restart (chỉ khi chưa ghi sổ/chưa hủy)
    if has_app_context():
        try:
            media = db.session.get(CashAdvanceBillMedia, confirm_id)
            if media and media.data_base64 and not media.transaction_id:
                ai_data = extract_receipt_with_gemini(media.data_base64, media.mime_type)
                render_host = os.environ.get('RENDER_EXTERNAL_URL') or 'https://gic-logistics.onrender.com'
                rec = {
                    'data': ai_data,
                    'media_id': confirm_id,
                    'public_url': f"{render_host.rstrip('/')}/advances/bill/{confirm_id}",
                    'chat_id': None
                }
                _pending_confirmations[confirm_id] = rec
                return rec
        except Exception as rec_err:
            print(f"[CashflowBot] Auto-recovery error: {rec_err}")
    return None


def _pop_pending_tx(confirm_id):
    _pending_confirmations.pop(confirm_id, None)
    try:
        import tempfile
        tmp_path = os.path.join(tempfile.gettempdir(), f"pending_tx_{confirm_id}.json")
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    except Exception:
        pass


def _claim_telegram_update(update):
    """Return True if update should be processed, False if update_id was already seen."""
    update_id = update.get('update_id')
    if update_id is None or isinstance(update_id, bool) or not isinstance(update_id, int):
        return True
    if not has_app_context():
        return True

    update_type = 'callback_query' if 'callback_query' in update else ('message' if 'message' in update else 'other')
    chat_id = None
    if 'message' in update and isinstance(update['message'], dict):
        chat_id = str((update['message'].get('chat') or {}).get('id') or '')
    elif 'callback_query' in update and isinstance(update['callback_query'], dict):
        cb_msg = update['callback_query'].get('message') or {}
        chat_id = str((cb_msg.get('chat') or {}).get('id') or '')

    try:
        row = CashflowBotProcessedUpdate(
            update_id=update_id,
            update_type=update_type,
            chat_id=chat_id or None,
        )
        db.session.add(row)
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        print(f"[CashflowBot] Duplicate update_id={update_id} skipped", flush=True)
        return False
    except Exception as exc:
        db.session.rollback()
        print(f"[CashflowBot] Update dedup check skipped: {type(exc).__name__}", flush=True)
        return True


def _find_receipt_state_by_sha256(image_sha256, chat_id):
    if not image_sha256 or not has_app_context():
        return None
    try:
        rows = (
            CashflowReceiptState.query
            .filter_by(image_sha256=image_sha256)
            .order_by(CashflowReceiptState.created_at.desc())
            .all()
        )
        for row in rows:
            if row.status in ('recorded', 'processing', 'pending') and are_chats_matching(row.chat_id, chat_id):
                return row
    except Exception as exc:
        print(f"[CashflowBot] Receipt dedup lookup error: {type(exc).__name__}", flush=True)
    return None


def _save_receipt_state_pending(media_id, image_sha256, chat_id, pending_data):
    if not has_app_context():
        return
    try:
        payload_str = json.dumps(pending_data, ensure_ascii=False)
        existing = db.session.get(CashflowReceiptState, media_id)
        if existing:
            existing.image_sha256 = image_sha256
            existing.chat_id = str(chat_id)
            existing.status = 'pending'
            existing.payload_json = payload_str
        else:
            db.session.add(CashflowReceiptState(
                media_id=media_id,
                image_sha256=image_sha256,
                chat_id=str(chat_id),
                status='pending',
                payload_json=payload_str,
            ))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print(f"[CashflowBot] Save receipt state error: {type(exc).__name__}", flush=True)


def _finalize_receipt_state(confirm_id, status, sheet_name=None, row_index=None):
    if not has_app_context():
        return
    try:
        row = db.session.get(CashflowReceiptState, confirm_id)
        if row:
            row.status = status
            if sheet_name is not None:
                row.sheet_name = str(sheet_name)
            if row_index is not None:
                row.row_index = int(row_index)
            if status == 'recorded':
                row.confirmed_at = datetime.utcnow()
            db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print(f"[CashflowBot] Finalize receipt state error: {type(exc).__name__}", flush=True)


def _claim_confirm_tx(confirm_id, chat_id):
    """
    Atomically claim a pending confirmation for execution.
    Returns (outcome, pending_dict):
      outcome in {'claimed', 'already_recorded', 'processing', 'expired', 'forbidden'}
    """
    with _state_lock:
        if confirm_id in _in_flight_confirms:
            return 'processing', None
        _in_flight_confirms.add(confirm_id)

    claimed_ok = False
    try:
        if has_app_context():
            existing_tx = CashAdvanceTransaction.query.filter_by(
                external_id=confirm_id, is_deleted=False
            ).first()
            if existing_tx:
                _finalize_receipt_state(confirm_id, 'recorded', row_index=existing_tx.row_index)
                _pop_pending_tx(confirm_id)
                return 'already_recorded', None

            state = db.session.get(CashflowReceiptState, confirm_id)
            if state:
                if state.chat_id and not are_chats_matching(state.chat_id, chat_id):
                    return 'forbidden', None
                updated = (
                    CashflowReceiptState.query
                    .filter_by(media_id=confirm_id, status='pending')
                    .update({'status': 'processing', 'updated_at': datetime.utcnow()}, synchronize_session=False)
                )
                db.session.commit()
                if updated == 0:
                    db.session.refresh(state)
                    if state.status == 'recorded':
                        _pop_pending_tx(confirm_id)
                        return 'already_recorded', None
                    if state.status == 'processing':
                        return 'processing', None
                    _pop_pending_tx(confirm_id)
                    return 'expired', None

                pending = _pending_confirmations.get(confirm_id)
                if not pending and state.payload_json:
                    try:
                        pending = json.loads(state.payload_json)
                    except Exception:
                        pending = None
                if not pending:
                    _finalize_receipt_state(confirm_id, 'expired')
                    return 'expired', None
                claimed_ok = True
                return 'claimed', pending

        pending = _get_pending_tx(confirm_id)
        if not pending:
            return 'expired', None
        if pending.get('chat_id') and not are_chats_matching(pending.get('chat_id'), chat_id):
            return 'forbidden', None
        claimed_ok = True
        return 'claimed', pending
    finally:
        if not claimed_ok:
            with _state_lock:
                _in_flight_confirms.discard(confirm_id)


def _release_in_flight_confirm(confirm_id):
    with _state_lock:
        _in_flight_confirms.discard(confirm_id)

def normalize_string(text):
    if not text:
        return ''
    text = unicodedata.normalize('NFD', str(text))
    text = re.sub(r'[\u0300-\u036f]', '', text)
    return text.replace('đ', 'd').replace('Đ', 'D').lower().strip()

def is_total_label(text):
    if not text:
        return False
    norm = normalize_string(str(text)).strip().rstrip(':-').strip()
    return norm.startswith('tong') or norm.startswith('tong cong') or norm in ('tong', 'tong cong', 'tong tam tinh')


def format_money_vn(val):
    try:
        n = float(val)
        return f"{n:,.0f}".replace(',', '.')
    except Exception:
        return '0'

def send_telegram_message(chat_id, text, reply_markup=None, reply_to_message_id=None):
    token = get_cashflow_bot_token()
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        'chat_id': str(chat_id),
        'text': text,
        'parse_mode': 'HTML'
    }
    if reply_markup:
        payload['reply_markup'] = reply_markup
    if reply_to_message_id:
        payload['reply_to_message_id'] = reply_to_message_id
    try:
        r = requests.post(url, json=payload, timeout=10)
        res = r.json()
        if not res.get('ok'):
            print(f"[CashflowBot] HTML send failed: {res}, retrying with plain text...")
            payload.pop('parse_mode', None)
            clean_text = re.sub(r'<[^>]+>', '', text)
            payload['text'] = clean_text
            r2 = requests.post(url, json=payload, timeout=10)
            return r2.json()
        return res
    except Exception as e:
        print(f"[CashflowBot] Error sending Telegram message: {e}")
        return None


def send_telegram_photo(chat_id, photo_bytes, caption=None, reply_to_message_id=None):
    token = get_cashflow_bot_token()
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    data = {'chat_id': str(chat_id), 'parse_mode': 'HTML'}
    if caption:
        data['caption'] = caption
    if reply_to_message_id:
        data['reply_to_message_id'] = reply_to_message_id
    try:
        r = requests.post(
            url,
            data=data,
            files={'photo': ('vietqr.png', photo_bytes, 'image/png')},
            timeout=15
        )
        return r.json()
    except Exception as e:
        print(f"[CashflowBot] Error sending Telegram photo: {e}")
        return None


_qr_context_cache = {}


def _qr_ctx_path(chat_id, kind):
    import tempfile
    safe_cid = re.sub(r'[^0-9A-Za-z_-]', '_', str(chat_id))
    return os.path.join(tempfile.gettempdir(), f"cashflow_qr_{kind}_{safe_cid}.json")


def _save_qr_context(chat_id, kind, payload):
    entry = {'ts': time.time(), 'data': payload}
    _qr_context_cache[(str(chat_id), kind)] = entry
    try:
        with open(_qr_ctx_path(chat_id, kind), 'w', encoding='utf-8') as f:
            json.dump(entry, f, ensure_ascii=False)
    except Exception:
        pass


def _get_qr_context(chat_id, kind, ttl_seconds=300):
    entry = _qr_context_cache.get((str(chat_id), kind))
    if not entry:
        try:
            p = _qr_ctx_path(chat_id, kind)
            if os.path.exists(p):
                with open(p, 'r', encoding='utf-8') as f:
                    entry = json.load(f)
        except Exception:
            entry = None
    if not entry:
        return None
    if time.time() - entry.get('ts', 0) > ttl_seconds:
        _pop_qr_context(chat_id, kind)
        return None
    return entry.get('data')


def _pop_qr_context(chat_id, kind):
    _qr_context_cache.pop((str(chat_id), kind), None)
    try:
        p = _qr_ctx_path(chat_id, kind)
        if os.path.exists(p):
            os.remove(p)
    except Exception:
        pass


VIETQR_BANK_BINS = {
    'vietinbank': '970415', 'ctg': '970415', 'icb': '970415', 'cong thuong': '970415',
    'vietcombank': '970436', 'vcb': '970436', 'ngoai thuong': '970436',
    'mb': '970422', 'mbbank': '970422', 'quan doi': '970422',
    'techcombank': '970407', 'tcb': '970407', 'ky thuong': '970407',
    'bidv': '970418', 'dau tu': '970418',
    'agribank': '970405', 'vba': '970405', 'nong nghiep': '970405',
    'acb': '970416', 'a chau': '970416',
    'vpbank': '970432', 'vietnam thinh vuong': '970432',
    'tpbank': '970423', 'tien phong': '970423',
    'sacombank': '970403', 'stb': '970403', 'sai gon thuong tin': '970403',
    'vib': '970441', 'quoc te': '970441',
    'hdbank': '970437', 'phat trien': '970437',
    'msb': '970426', 'maritime': '970426', 'hang hai': '970426',
    'ocb': '970448', 'phuong dong': '970448',
    'shb': '970443', 'sai gon ha noi': '970443',
    'seabank': '970440', 'dong nam a': '970440',
    'eximbank': '970431', 'xuat nhap khau': '970431',
    'lpbank': '970449', 'lienviet': '970449', 'loc phat': '970449',
    'namabank': '970428', 'nam a': '970428',
    'bvbank': '970454', 'ban viet': '970454', 'vietcapital': '970454',
    'cake': '546034', 'ubank': '546035', 'timo': '963388',
    'pvcombank': '970412', 'bacabank': '970409', 'abbank': '970425', 'abb': '970425',
    'vietbank': '970433', 'kienlongbank': '970452', 'ncb': '970419',
}


def resolve_bank_bin(bank_name):
    norm = normalize_string(bank_name or '')
    if not norm:
        return None
    for key, bin_code in VIETQR_BANK_BINS.items():
        if key in norm:
            return bin_code
    return None


def generate_vietqr_png(bank_bin, account_no, account_name, amount, add_info):
    import base64
    clean_acc = re.sub(r'\s+', '', str(account_no or ''))
    clean_info = normalize_string(add_info or '')
    # Keep uppercase/original case without accents for bank transfer clarity
    raw_no_accent = unicodedata.normalize('NFD', str(add_info or ''))
    raw_no_accent = re.sub(r'[\u0300-\u036f]', '', raw_no_accent).replace('đ', 'd').replace('Đ', 'D')
    raw_no_accent = re.sub(r'[^0-9A-Za-z\s.-]', ' ', raw_no_accent)
    raw_no_accent = re.sub(r'\s+', ' ', raw_no_accent).strip()[:50]

    payload = {
        'accountNo': clean_acc,
        'accountName': str(account_name or '').strip(),
        'acqId': int(bank_bin),
        'amount': int(round(float(amount or 0))),
        'addInfo': raw_no_accent or clean_info[:50],
        'template': 'compact2',
    }
    resp = requests.post('https://api.vietqr.io/v2/generate', json=payload, timeout=12)
    j = resp.json()
    qr_data_url = (j.get('data') or {}).get('qrDataURL', '')
    if not qr_data_url or ',' not in qr_data_url:
        raise Exception(f"VietQR lỗi: {j.get('desc') or resp.status_code}")
    b64_part = qr_data_url.split(',', 1)[1]
    return base64.b64decode(b64_part), payload['addInfo']


def _resolve_ocr_endpoint(endpoint_path):
    raw_url = get_ocr_service_url()
    if not raw_url:
        return None
    parsed = urllib.parse.urlparse(raw_url)
    hostname = (parsed.hostname or '').lower()
    if parsed.scheme != 'https':
        is_local = parsed.scheme == 'http' and hostname in ('127.0.0.1', 'localhost')
        if not is_local or _is_prod_runtime():
            raise OcrClientError("Cấu hình OCR_SERVICE_URL phải dùng HTTPS hợp lệ.")

    base_path = parsed.path.rstrip('/')
    for known_suffix in ('/ocr/receipt', '/ocr/qr-text'):
        if base_path.endswith(known_suffix):
            base_path = base_path[:-len(known_suffix)]
            break
    target_path = f"{base_path}{endpoint_path}"
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, target_path, '', '', ''))


def _wake_oregon_service(target_url, timeout=60):
    """Ping root of Oregon service to wake it from Render free-tier sleep."""
    try:
        parsed = urllib.parse.urlparse(target_url)
        root = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, '/', '', '', ''))
        requests.get(root, timeout=timeout, allow_redirects=False)
        return True
    except Exception:
        return False


def _call_oregon_ocr(endpoint_path, payload, trace_id=None, max_attempts=2):
    """Call Oregon OCR with one automatic retry on timeout / cold start / 502 / 504."""
    target_url = _resolve_ocr_endpoint(endpoint_path)
    if not target_url:
        return None
    trace_id = trace_id or f"cf-{uuid.uuid4().hex[:12]}"
    _wake_oregon_service(target_url)
    last_err = None
    for attempt in range(1, max_attempts + 1):
        try:
            return _call_oregon_ocr_once(endpoint_path, payload, trace_id=trace_id)
        except OcrClientError as e:
            last_err = e
            msg = str(e)
            retryable = ('Hết thời gian' in msg) or ('Không thể kết nối' in msg) or ('UPSTREAM' in msg) or ('HTTP_502' in msg)
            if not retryable or attempt >= max_attempts:
                raise
            print(f"[CashflowBot] OCR_CLIENT trace_id={trace_id} retry attempt={attempt + 1}", flush=True)
            _wake_oregon_service(target_url, timeout=30)
            time.sleep(2)
    raise last_err


def _call_oregon_ocr_once(endpoint_path, payload, trace_id=None):
    target_url = _resolve_ocr_endpoint(endpoint_path)
    if not target_url:
        return None
    token = get_ocr_service_token()
    if not token:
        raise OcrClientError("OCR_SERVICE_TOKEN chưa được cấu hình trên máy chủ.")

    trace_id = trace_id or f"cf-{uuid.uuid4().hex[:12]}"
    timeout = get_ocr_service_timeout()
    headers = {
        'Authorization': f'Bearer {token}',
        'X-Trace-Id': trace_id,
    }
    body_payload = dict(payload)
    body_payload['trace_id'] = trace_id

    try:
        resp = requests.post(
            target_url,
            json=body_payload,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.Timeout:
        print(f"[CashflowBot] OCR_CLIENT trace_id={trace_id} endpoint={endpoint_path} status=timeout error_code=CLIENT_TIMEOUT", flush=True)
        raise OcrClientError(f"Hết thời gian chờ đọc biên lai từ OCR Oregon (mã theo dõi: {trace_id}). Vui lòng thử lại sau.")
    except requests.RequestException:
        print(f"[CashflowBot] OCR_CLIENT trace_id={trace_id} endpoint={endpoint_path} status=conn_error error_code=CONNECTION_ERROR", flush=True)
        raise OcrClientError(f"Không thể kết nối dịch vụ OCR Oregon (mã theo dõi: {trace_id}). Vui lòng thử lại sau.")

    try:
        res_json = resp.json()
    except Exception:
        res_json = {}

    error_code = str(res_json.get('error_code') or ('NONE' if resp.status_code == 200 else f'HTTP_{resp.status_code}'))
    print(f"[CashflowBot] OCR_CLIENT trace_id={trace_id} endpoint={endpoint_path} status={resp.status_code} error_code={error_code}", flush=True)

    if resp.status_code == 200 and isinstance(res_json, dict) and res_json.get('ok') is True and isinstance(res_json.get('data'), dict):
        return res_json['data']

    if resp.status_code in (401, 403, 503):
        raise OcrClientError(f"Dịch vụ OCR từ chối hoặc chưa sẵn sàng ({error_code}, mã theo dõi: {trace_id}).")
    if resp.status_code == 422:
        raise OcrClientError(f"Ảnh chưa đủ rõ hoặc không phải biên lai/QR hợp lệ (mã theo dõi: {trace_id}).")
    if resp.status_code == 504:
        raise OcrClientError(f"Hết thời gian chờ AI đọc ảnh trên Oregon (mã theo dõi: {trace_id}). Vui lòng thử lại sau.")
    raise OcrClientError(f"Dịch vụ OCR gặp lỗi ({error_code}, mã theo dõi: {trace_id}). Vui lòng thử lại sau.")


def _validate_ocr_receipt_data(data):
    if not isinstance(data, dict):
        raise OcrClientError("Kết quả OCR không hợp lệ.")
    if data.get('is_qr_request'):
        return data
    loai = str(data.get('loai') or '').strip().upper()
    so_tien = data.get('so_tien')
    valid_amount = (
        not isinstance(so_tien, bool)
        and isinstance(so_tien, (int, float))
        and so_tien > 0
    )
    if loai not in ('THU', 'CHI') or not valid_amount:
        raise OcrClientError("Ảnh chưa đủ rõ để xác định loại giao dịch THU/CHI và số tiền hợp lệ.")
    data['loai'] = loai
    return data


def parse_qr_text_with_gemini(request_text):
    if not request_text:
        return None
    if get_ocr_service_url():
        try:
            return _call_oregon_ocr('/ocr/qr-text', {'text': request_text})
        except OcrClientError:
            return None

    api_key = get_gemini_api_key()
    if not api_key:
        return None
    prompt = f"""
Phân tích tin nhắn xin ứng/thanh toán tiền của nhân viên GIDO Logistics sau đây:
\"\"\"{request_text}\"\"\"
Trả về CHUẨN JSON:
{{
  "amount": <số tiền VNĐ dạng số nguyên, ví dụ "5tr" -> 5000000, "500k" -> 500000, nếu không có số tiền thì 0>,
  "add_info": "<nội dung chuyển khoản tiếng Việt KHÔNG DẤU, ngắn gọn tối đa 50 ký tự, bắt đầu bằng 'gido ', ví dụ: 'gido ung chi phi lam hang Tan Thanh Dong Nai'>"
}}
"""
    for model in ['gemini-3.5-flash', 'gemini-3.5-flash-lite', 'gemini-2.5-flash']:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            r = requests.post(
                url,
                json={'contents': [{'parts': [{'text': prompt}]}], 'generationConfig': {'response_mime_type': 'application/json'}},
                timeout=15
            )
            if r.status_code == 200:
                parts = r.json()['candidates'][0]['content']['parts']
                txt = ''.join(p.get('text', '') for p in parts if not p.get('thought')).strip()
                txt = re.sub(r'^```json\s*', '', txt)
                txt = re.sub(r'\s*```$', '', txt)
                return json.loads(txt)
        except Exception:
            continue
    return None

def answer_callback_query(callback_query_id, text=None):
    token = get_cashflow_bot_token()
    url = f"https://api.telegram.org/bot{token}/answerCallbackQuery"
    payload = {'callback_query_id': callback_query_id}
    if text:
        payload['text'] = text
    try:
        requests.post(url, json=payload, timeout=8)
    except Exception:
        pass

def delete_telegram_message(chat_id, message_id):
    token = get_cashflow_bot_token()
    url = f"https://api.telegram.org/bot{token}/deleteMessage"
    try:
        requests.post(url, json={'chat_id': str(chat_id), 'message_id': message_id}, timeout=8)
    except Exception:
        pass

def edit_message_reply_markup(chat_id, message_id):
    token = get_cashflow_bot_token()
    url = f"https://api.telegram.org/bot{token}/editMessageReplyMarkup"
    try:
        requests.post(url, json={'chat_id': str(chat_id), 'message_id': message_id, 'reply_markup': {'inline_keyboard': []}}, timeout=8)
    except Exception:
        pass

def get_monthly_sheet_name(date_text=None, now=None):
    if now is None:
        now = datetime.now()
    month_aliases = {
        'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
        'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12
    }
    month = now.month
    year = now.year
    text = (date_text or '').strip().lower()
    named_m = re.search(r'(?:^|[-\/\s])(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)(?:[-\/\s]|$)', text)
    num_m = re.search(r'\b\d{1,2}[\/-](\d{1,2})(?:[\/-](\d{4}))?\b', text)
    if named_m:
        month = month_aliases.get(named_m.group(1), month)
    elif num_m:
        try:
            month = int(num_m.group(1))
            if num_m.group(2):
                year = int(num_m.group(2))
        except Exception:
            pass
    explicit_year = re.search(r'\b(20\d{2})\b', text)
    if explicit_year:
        year = int(explicit_year.group(1))

    return f"Tháng {month:02d}-{year}", month, year

def extract_receipt_with_gemini(image_b64, mime_type='image/jpeg', caption_text=''):
    """Gọi dịch vụ OCR Oregon (nếu cấu hình) hoặc Gemini Flash để bóc tách biên lai / yêu cầu VietQR"""
    if get_ocr_service_url():
        oregon_data = _call_oregon_ocr('/ocr/receipt', {
            'image_b64': image_b64,
            'mime_type': mime_type,
            'caption_text': caption_text or '',
        })
        return _validate_ocr_receipt_data(oregon_data)

    extra_caption = f'\nTin nhắn / caption đi kèm ảnh:\n"""{caption_text}"""\n' if caption_text else ''
    prompt = f"""
Bạn là Kế toán AI của GIDO Logistics. Phân tích hình ảnh này (và tin nhắn đi kèm nếu có).{extra_caption}
Trước tiên, phân biệt loại ảnh:
- Nếu ảnh là MÃ QR CHUYỂN KHOẢN / THÔNG TIN TÀI KHOẢN NGÂN HÀNG nhận tiền (chưa chuyển tiền, không có chữ "Chuyển tiền thành công" / "Giao dịch thành công") -> đặt "is_qr_request": true.
- Nếu ảnh là BIÊN LAI ĐÃ CHUYỂN TIỀN THÀNH CÔNG -> đặt "is_qr_request": false.

Trích xuất thông tin trả về CHUẨN JSON như sau:
{{
  "is_qr_request": false,
  "bank_name": "<tên ngân hàng nếu là QR request, ví dụ VietinBank, MB, VCB, Techcombank...>",
  "account_no": "<số tài khoản ngân hàng nếu là QR request>",
  "account_name": "<tên chủ tài khoản IN HOA KHÔNG DẤU nếu là QR request>",
  "qr_amount": <số tiền yêu cầu chuyển trong tin nhắn đi kèm hoặc trên ảnh (vd "5tr" -> 5000000), nếu không có thì 0>,
  "qr_add_info": "<nội dung chuyển khoản KHÔNG DẤU ngắn gọn tối đa 50 ký tự bắt đầu bằng 'gido ', ví dụ 'gido ung chi phi lam hang Tan Thanh Dong Nai'>",
  "loai": "THU" hoặc "CHI",
  "so_tien": <số tiền nguyên dương, ví dụ: 15000000>,
  "nguoi_giao_dich": "<tên người gửi nếu THU, nhận nếu CHI>",
  "noi_dung": "<nội dung chuyển khoản>",
  "nhan_vien": "<LƯƠNG hoặc XUYÊN hoặc TRƯỜNG hoặc ĐỐI TÁC KHÁC hoặc null>",
  "nguon_thu": "<CÔNG TY hoặc HẢI BÂN hoặc THU KHÁC>",
  "ngay_giao_dich": "<ngày giao dịch trên bill, format d-MMM ví dụ: 17-May. Nếu không đọc được thì null>"
}}
Lưu ý RẤT QUAN TRỌNG:
- Báo cáo này là dòng tiền của sếp NGUYỄN SƠN TUẤN.
- Nếu người NHẬN tiền là Nguyễn Sơn Tuấn (hoặc Tuấn), thì loại giao dịch bắt buộc là "THU".
- Nếu người GỬI tiền là Nguyễn Sơn Tuấn, thì loại giao dịch là "CHI".
- Về "nhan_vien": Nếu nhắc tới "Lương", "Xuyên", "Trường", điền tên tương ứng IN HOA. Nếu nhắc tới đối tác ngoài (nhà xe, mua đồ...), điền "ĐỐI TÁC KHÁC".
- Về "nguon_thu": (Chỉ dùng nếu là THU). Xác định tiền từ CÔNG TY, hay HẢI BÂN. (Nếu người gửi là "CTY CP DVTM XUYEN BIEN GIOI GIC" hoặc có chữ "GIC", đó chính là CÔNG TY).
- Về "ngay_giao_dich": Đọc ngày giao dịch trên bill (thường là ngày chuyển khoản). Format: d-MMM (ví dụ: 5-May, 31-Aug).
- KHÔNG BAO GỒM mã markdown, chỉ trả về JSON thuần.
"""
    api_key = get_gemini_api_key()
    if not api_key:
        raise Exception("GEMINI_API_KEY chưa được cấu hình")

    models_to_try = ['gemini-3.5-flash', 'gemini-3.5-flash-lite', 'gemini-flash-latest']
    last_err = None

    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {
                    "inline_data": {
                        "mime_type": mime_type,
                        "data": image_b64
                    }
                }
            ]
        }]
    }

    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        try:
            resp = requests.post(url, json=payload, timeout=25)
            if resp.status_code == 200:
                parts = resp.json()['candidates'][0]['content']['parts']
                raw_text = ''.join(p.get('text', '') for p in parts if not p.get('thought'))
                cleaned = raw_text.replace('```json', '').replace('```', '').strip()
                return _validate_ocr_receipt_data(json.loads(cleaned))
            else:
                last_err = f"HTTP {resp.status_code}"
                print(f"[CashflowBot] Model {model} failed: {last_err}, trying next...")
        except Exception as e:
            last_err = type(e).__name__
            print(f"[CashflowBot] Model {model} error: {last_err}, trying next...")

    raise Exception(f"Gemini API lỗi trên tất cả các models: {last_err}")

def detect_columns(token, sheet_name):
    # Cấu hình mặc định chuẩn trên toàn bộ các sheet Tháng của GIDO
    default_cols = {
        'ngay': 0,           # Col A: NGÀY
        'noi_dung': 1,       # Col B: NỘI DUNG
        'tuan_start': 2,     # Col C: TUẤN
        'tuan_ton': 2,       # Col C: Tồn
        'thu_cty': 3,        # Col D: Thu từ Công ty
        'thu_hb': 4,         # Col E: Thu từ Hải Bân
        'thu_khac': 5,       # Col F: Thu khác
        'chi_hb': 6,         # Col G: Chi tiền Hải Bân về công ty
        'tuan_chi': 7,       # Col H: Chi (của Tuấn)
        'xuyen': 8,          # Col I: XUYÊN
        'luong_start': 9,    # Col J: LƯƠNG
        'luong_thu': 9,      # Col J: Lương Thu
        'luong_chi': 10,     # Col K: Lương Chi
        'truong': 11,        # Col L: TRƯỜNG
        'doi_tac': 12,       # Col M: Đối tác
        'hoa_don': 13,       # Col N: Hóa đơn đối tác
        'link_bill': 14,     # Col O: Link Bill ck
        'hoan_ung': 15,      # Col P: Hoàn ứng
        'ke_toan': 16,       # Col Q: Đã được kế toán thanh toán
        'ext_id': 17,        # Col R: External ID / UUID
        'max_col': 18
    }
    cols = dict(default_cols)
    try:
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{GIDO_SPREADSHEET_ID}/values/{sheet_name}!A5:R6"
        resp = requests.get(url, headers={'Authorization': f'Bearer {token}'}, timeout=10)
        rows = resp.json().get('values', [])
        if len(rows) >= 1:
            header = rows[0]
            sub_header = rows[1] if len(rows) > 1 else []
            norm_headers = [normalize_string(h) for h in header]
            if any('chi den' in nh for nh in norm_headers) or any(nh == 'note' for nh in norm_headers):
                return {
                    'ngay': 0,
                    'noi_dung': 1,
                    'tuan_start': 2,
                    'tuan_ton': 2,
                    'thu_cty': 3,
                    'tuan_chi': 4,
                    'chi_den': 5,
                    'note': 6,
                    'hoa_don': 7,
                    'link_bill': 8,
                    'hoan_ung': 9,
                    'ke_toan': 10,
                    'ext_id': 11,
                    'max_col': 12,
                    'is_simplified': True,
                }
            for j, h in enumerate(header):
                nh = normalize_string(h)
                if 'ngay' in nh: cols['ngay'] = j
                if 'thang' in nh: cols['thang'] = j
                if 'noi dung' in nh: cols['noi_dung'] = j
                if 'tuan' in nh and 'tuan_start' not in cols: cols['tuan_start'] = j
                if 'xuyen' in nh: cols['xuyen'] = j
                if 'luong' in nh: cols['luong_start'] = j
                if 'truong' in nh: cols['truong'] = j
                if ('doi tac' in nh or 'doi tac khac' in nh) and 'hoa don' not in nh: cols['doi_tac'] = j
                if 'hoa don' in nh: cols['hoa_don'] = j
                if 'link bill' in nh or 'bill' in nh: cols['link_bill'] = j

            if sub_header:
                for j, sh in enumerate(sub_header):
                    nsh = normalize_string(sh)
                    if 'thu' in nsh and 'cong ty' in nsh: cols['thu_cty'] = j
                    elif 'thu' in nsh and 'hai ban' in nsh: cols['thu_hb'] = j
                    elif 'thu khac' in nsh: cols['thu_khac'] = j
                    elif 'chi' in nsh and 'hai ban' in nsh: cols['chi_hb'] = j
                    elif nsh == 'chi' and j < cols.get('xuyen', 8): cols['tuan_chi'] = j
                    elif 'thu' in nsh and j >= cols.get('luong_start', 9): cols['luong_thu'] = j
                    elif nsh == 'chi' and j >= cols.get('luong_start', 9) and j < cols.get('truong', 11): cols['luong_chi'] = j
    except Exception as e:
        print(f"[CashflowBot] Error detecting columns dynamically, fallback to standard defaults: {e}")

    # Đảm bảo tuan_chi luôn có giá trị chuẩn (cột H = 7)
    if 'tuan_chi' not in cols:
        cols['tuan_chi'] = 7
    return cols

def _insert_row_before_total(token, spreadsheet_id, sheet_name):
    """
    Tìm vị trí dòng trống tiếp theo để chèn giao dịch:
    - Row 1-4: Tiêu đề
    - Row 5: Header chính (NGÀY, NỘI DUNG, TUẤN, ...)
    - Row 6: Sub-header (Tồn, Thu từ Công ty, ..., Chi)
    - Row 7 trở đi: Giao dịch phát sinh (bắt buộc >= dòng 7)
    - Row TỔNG: Tìm dòng có tiêu đề TỔNG / TỔNG CỘNG.
    
    Quy tắc an toàn tuyệt đối không bao giờ làm nhảy dòng:
    1. Giao dịch luôn bắt đầu từ Dòng 7 trở đi (1-indexed >= 7). Tuyệt đối không chạm vào dòng 5, 6.
    2. Quét các dòng từ Dòng 7 đến trước dòng TỔNG:
       - Tìm dòng giao dịch cuối cùng đã có dữ liệu (Col A hoặc Col B có nội dung).
       - Dòng cần ghi = last_tx_row + 1 (hoặc dòng 7 nếu chưa có giao dịch nào).
    3. Nếu dòng cần ghi vẫn nằm trước dòng TỔNG:
       - Ghi trực tiếp vào dòng đó mà không cần gọi insertDimension (không làm xô lệch cấu trúc và công thức sheet).
    4. Nếu dòng cần ghi đã chạm vào hoặc vượt quá dòng TỔNG (hết dòng trống có sẵn trong template):
       - Gọi batchUpdate chèn 1 dòng mới ngay trước dòng TỔNG (insertDimension tại vị trí TỔNG).
       - Trả về vị trí dòng mới (1-indexed).
    """
    meta_url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}?fields=sheets.properties"
    m_resp = requests.get(meta_url, headers={'Authorization': f'Bearer {token}'}, timeout=10)
    sheets_list = m_resp.json().get('sheets', [])
    target = next((s['properties'] for s in sheets_list if s['properties']['title'] == sheet_name), None)
    if not target:
        raise Exception(f"Không tìm thấy sheet '{sheet_name}' trong Google Sheet.")

    v_resp = requests.get(f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{sheet_name}!A:B",
                          headers={'Authorization': f'Bearer {token}'}, timeout=10)
    rows = v_resp.json().get('values', [])
    
    # Tìm dòng TỔNG (bắt đầu tìm từ dòng 7 trở đi)
    tong_index = -1
    for i in range(6, len(rows)):
        r = rows[i]
        cA = r[0] if len(r) > 0 else ''
        cB = r[1] if len(r) > 1 else ''
        if is_total_label(cA) or is_total_label(cB):
            tong_index = i
            break
            
    if tong_index == -1:
        tong_index = len(rows)

    # Quét tìm dòng giao dịch cuối cùng đã điền trong khoảng từ dòng 7 (index 6) đến trước TỔNG
    last_tx_index = -1
    search_limit = min(tong_index, len(rows))
    for i in range(6, search_limit):
        r = rows[i]
        cA = (r[0] if len(r) > 0 else '').strip()
        cB = (r[1] if len(r) > 1 else '').strip()
        if cA != '' or cB != '':
            last_tx_index = i

    if last_tx_index == -1:
        # Chưa có giao dịch nào trong tháng: Dòng ghi đầu tiên luôn là Dòng 7 (index 6)
        target_index = 6
    else:
        target_index = last_tx_index + 1

    # Nếu target_index < tong_index: Dòng này đã có sẵn trong bảng và đang trống -> Ghi trực tiếp
    if target_index < tong_index:
        return target_index + 1

    # Nếu target_index chạm vào dòng TỔNG: Cần chèn thêm 1 dòng trống ngay trước dòng TỔNG
    batch_url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}:batchUpdate"
    body = {
        "requests": [{
            "insertDimension": {
                "range": {
                    "sheetId": target['sheetId'],
                    "dimension": "ROWS",
                    "startIndex": tong_index,
                    "endIndex": tong_index + 1
                },
                "inheritFromBefore": True
            }
        }]
    }
    requests.post(batch_url, json=body, headers={'Authorization': f'Bearer {token}'}, timeout=10)
    return tong_index + 1

def append_transaction_to_sheet(data, public_img_url):
    """Chèn dòng mới vào Google Sheet và cập nhật giá trị"""
    token = get_google_access_token()
    if not token:
        raise Exception("Không thể kết nối Google Sheets (Thiếu token)")

    sheet_name, month, year = get_monthly_sheet_name(data.get('ngay_giao_dich'))
    row_a1 = _insert_row_before_total(token, GIDO_SPREADSHEET_ID, sheet_name)

    # Xác định các cột và chuẩn bị dữ liệu
    cols = detect_columns(token, sheet_name) or {}
    is_simplified = bool(cols.get('is_simplified'))
    max_c = cols.get('max_col', 12 if is_simplified else 18)
    if not is_simplified:
        max_c = max(max_c, 18)
    row_data = [""] * max_c

    now = datetime.now()
    fallback_date = now.strftime('%d-%b')
    date_str = data.get('ngay_giao_dich') or fallback_date
    thang_str = f"Tháng {month:02d}/{year}"

    idx_ngay = cols.get('ngay', 0)
    idx_thang = cols.get('thang', -1)
    idx_noi_dung = cols.get('noi_dung', 1)

    row_data[idx_ngay] = date_str
    if idx_thang != -1:
        row_data[idx_thang] = thang_str
    row_data[idx_noi_dung] = f"{data.get('noi_dung', '')} - {data.get('nguoi_giao_dich', '')}"

    so_tien = float(data.get('so_tien', 0))
    loai = data.get('loai', 'CHI')
    nhan_vien = data.get('nhan_vien')
    nguon_thu = data.get('nguon_thu')

    nguoi_gd = str(data.get('nguoi_giao_dich') or '').strip()
    if is_simplified:
        if loai == 'THU':
            row_data[cols.get('thu_cty', 3)] = so_tien
            if nhan_vien:
                row_data[cols.get('chi_den', 5)] = -so_tien
                row_data[cols.get('note', 6)] = f"{nhan_vien} - {nguoi_gd}" if nguoi_gd else str(nhan_vien)
        else:
            row_data[cols.get('tuan_chi', 4)] = -so_tien
            row_data[cols.get('chi_den', 5)] = so_tien
            nv_norm = normalize_string(str(nhan_vien or ''))
            if 'luong' in nv_norm:
                nv_label = 'Lương'
            elif 'xuyen' in nv_norm:
                nv_label = 'Xuyên'
            elif 'truong' in nv_norm:
                nv_label = 'Trường'
            else:
                nv_label = 'Đối tác'
            row_data[cols.get('note', 6)] = f"{nv_label} - {nguoi_gd}" if nguoi_gd else nv_label
    elif loai == 'THU':
        if nguon_thu == 'CÔNG TY' and 'thu_cty' in cols: row_data[cols['thu_cty']] = so_tien
        elif nguon_thu == 'HẢI BÂN' and 'thu_hb' in cols: row_data[cols['thu_hb']] = so_tien
        elif 'thu_khac' in cols: row_data[cols['thu_khac']] = so_tien
        
        nv_norm = normalize_string(str(nhan_vien or ''))
        if 'luong' in nv_norm and 'luong_thu' in cols: row_data[cols['luong_thu']] = -so_tien
        elif 'xuyen' in nv_norm and 'xuyen' in cols: row_data[cols['xuyen']] = -so_tien
        elif 'truong' in nv_norm and 'truong' in cols: row_data[cols['truong']] = -so_tien
        elif 'doi_tac' in cols: row_data[cols['doi_tac']] = -so_tien
    else: # loai == 'CHI'
        # 1. Tuấn Chi: Luôn ghi số âm (-so_tien) vào cột tuan_chi (cột H)
        tuan_chi_idx = cols.get('tuan_chi', 7)
        row_data[tuan_chi_idx] = -so_tien

        # 2. Phân bổ người nhận / đối tượng chi:
        nv_norm = normalize_string(str(nhan_vien or ''))
        if 'luong' in nv_norm and 'luong_thu' in cols:
            row_data[cols['luong_thu']] = so_tien
        elif 'xuyen' in nv_norm and 'xuyen' in cols:
            row_data[cols['xuyen']] = so_tien
        elif 'truong' in nv_norm and 'truong' in cols:
            row_data[cols['truong']] = so_tien
        else:
            # Mọi khoản chi khác ngoài Lương, Xuyên, Trường đều ghi vào cột Đối tác
            doi_tac_idx = cols.get('doi_tac', 12)
            row_data[doi_tac_idx] = so_tien

    idx_bill = cols.get('link_bill', 8 if is_simplified else 14)
    if idx_bill < len(row_data):
        row_data[idx_bill] = public_img_url

    # Ghi External ID (UUID / short_id) để hệ thống đồng bộ nhận diện chuẩn xác
    short_id = ''
    if '/bill/' in public_img_url:
        short_id = public_img_url.split('/bill/')[-1].split('?')[0]
    elif 'start=' in public_img_url:
        short_id = public_img_url.split('start=')[-1].split('&')[0]
    if not short_id:
        short_id = 'gido_' + hex(int(time.time() * 1000))[2:]

    idx_ext = cols.get('ext_id', 11 if is_simplified else 17)
    if idx_ext < len(row_data):
        row_data[idx_ext] = short_id

    # Ghi dòng dữ liệu
    col_letter = 'R' if len(row_data) >= 18 else chr(64 + len(row_data))
    update_url = f"https://sheets.googleapis.com/v4/spreadsheets/{GIDO_SPREADSHEET_ID}/values/{sheet_name}!A{row_a1}:{col_letter}{row_a1}?valueInputOption=USER_ENTERED"
    requests.put(update_url, json={'values': [row_data]}, headers={'Authorization': f'Bearer {token}'}, timeout=10)

    # Ghi Audit Log vào sheet Nhật ký
    try:
        log_time = datetime.now().strftime('%H:%M:%S %d/%m/%Y')
        log_row = [log_time, 'Thêm Giao Dịch', loai, str(int(so_tien)), data.get('nguoi_giao_dich', ''), public_img_url]
        requests.post(
            f"https://sheets.googleapis.com/v4/spreadsheets/{GIDO_SPREADSHEET_ID}/values/Nhật ký!A:F:append?valueInputOption=USER_ENTERED",
            json={'values': [log_row]},
            headers={'Authorization': f'Bearer {token}'},
            timeout=8
        )
    except Exception as e:
        print(f"[CashflowBot] Error writing audit log: {e}")

    # Đồng bộ sang Sổ Lương nếu nhân viên là LƯƠNG và loại CHI
    if nhan_vien == 'LƯƠNG' and loai == 'CHI':
        try:
            append_transaction_to_luong_sheet(token, data, public_img_url, date_str)
        except Exception as e:
            print(f"[CashflowBot] Error syncing to Luong sheet: {e}")

    return sheet_name, row_a1, month, year

def append_transaction_to_luong_sheet(token, data, public_img_url, date_str):
    spreadsheet_id = '1u4mYe_3vWDXlNPABZpy9doLmWX06r1dHNSnXXbKbwNA'
    try:
        row_a1 = _insert_row_before_total(token, spreadsheet_id, 'Lương')
    except Exception:
        return

    row_data = [""] * 11
    row_data[0] = date_str
    row_data[1] = f"{data.get('noi_dung', '')} - {data.get('nguoi_giao_dich', '')}"
    row_data[3] = float(data.get('so_tien', 0))
    row_data[5] = float(data.get('so_tien', 0))
    row_data[10] = public_img_url

    update_url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/Lương!A{row_a1}:K{row_a1}?valueInputOption=USER_ENTERED"
    requests.put(update_url, json={'values': [row_data]}, headers={'Authorization': f'Bearer {token}'}, timeout=10)

def _build_receipt_preview(ai_data, confirm_id):
    date_label = html.escape(str(ai_data.get('ngay_giao_dich') or 'Hôm nay'))
    so_tien_label = format_money_vn(ai_data.get('so_tien', 0))
    loai_label = html.escape(str(ai_data.get('loai') or 'CHI'))
    nguoi_label = html.escape(str(ai_data.get('nguoi_giao_dich') or 'Không rõ'))
    category_label = html.escape(str(ai_data.get('nhan_vien') or ai_data.get('nguon_thu') or 'Chi phí ngoài'))
    noi_dung_label = html.escape(str(ai_data.get('noi_dung') or ''))

    summary_text = (
        f"🔍 <b>AI đã đọc biên lai:</b>\n\n"
        f"📅 <b>Ngày:</b> {date_label}\n"
        f"💳 <b>Loại:</b> {loai_label}\n"
        f"💰 <b>Số tiền:</b> {so_tien_label} VNĐ\n"
        f"👤 <b>Giao dịch:</b> {nguoi_label}\n"
        f"🕵️ <b>Phân loại:</b> {category_label}\n"
        f"📝 <b>Nội dung:</b> {noi_dung_label}\n\n"
        f"👇 <i>Xác nhận ghi vào Sổ quỹ & Google Sheet?</i>"
    )
    reply_markup = {
        'inline_keyboard': [
            [{'text': '✅ Xác nhận ghi sổ', 'callback_data': f'confirmtx_{confirm_id}'}],
            [{'text': '❌ Hủy bỏ', 'callback_data': f'canceltx_{confirm_id}'}]
        ]
    }
    return summary_text, reply_markup


def handle_telegram_update(update):
    """
    Xử lý webhook update gửi tới từ Telegram:
    - Nhận diện tin nhắn gửi ảnh/file biên lai
    - Phân tích bằng Gemini AI / Oregon OCR
    - Xử lý các callback nút bấm xác nhận/hủy bỏ với chống trùng lặp
    """
    if not update:
        return {'ok': True}

    if not _claim_telegram_update(update):
        return {'ok': True, 'duplicate_update': True}

    # 1. Xử lý Callback Query (khi người dùng bấm nút Xác nhận / Hủy)
    if 'callback_query' in update:
        cq = update['callback_query']
        cq_id = cq['id']
        chat_id = str(cq['message']['chat']['id'])
        msg_id = cq['message']['message_id']
        cb_data = cq.get('data', '')

        # Kiểm tra danh sách chat được phép
        allowed_chats = get_allowed_chat_ids()
        is_prod = _is_prod_runtime()
        if is_prod and not allowed_chats:
            answer_callback_query(cq_id, "Lỗi bảo mật: ALLOWED_CHAT_IDS chưa được cấu hình.")
            return {'ok': True}
        if allowed_chats and not is_chat_authorized(chat_id, allowed_chats):
            answer_callback_query(cq_id, "Bạn không có quyền thực hiện thao tác này.")
            return {'ok': True}

        if cb_data.startswith('confirmtx_'):
            confirm_id = cb_data.split('confirmtx_')[1]
            outcome, pending = _claim_confirm_tx(confirm_id, chat_id)

            if outcome == 'forbidden':
                answer_callback_query(cq_id, "Bạn không có quyền xác nhận giao dịch này.")
                send_telegram_message(chat_id, "❌ Lỗi bảo mật: Bạn không có quyền xác nhận giao dịch khởi tạo từ cuộc trò chuyện khác.")
                return {'ok': True}
            if outcome == 'already_recorded':
                answer_callback_query(cq_id, "Biên lai này đã được ghi sổ trước đó.")
                edit_message_reply_markup(chat_id, msg_id)
                send_telegram_message(chat_id, "ℹ️ Giao dịch này đã được ghi vào Sổ quỹ trước đó. Không tạo dòng mới.")
                return {'ok': True, 'duplicate_confirm': True}
            if outcome == 'processing':
                answer_callback_query(cq_id, "Giao dịch đang được ghi sổ, vui lòng đợi.")
                return {'ok': True, 'duplicate_confirm': True}
            if outcome != 'claimed' or not pending:
                answer_callback_query(cq_id, "Phiên xác nhận đã hết hạn hoặc đã hủy.")
                edit_message_reply_markup(chat_id, msg_id)
                send_telegram_message(chat_id, "⏳ Phiên xác nhận đã hết hạn hoặc dữ liệu chưa sẵn sàng. Vui lòng gửi lại ảnh hóa đơn.")
                return {'ok': True}

            answer_callback_query(cq_id)
            edit_message_reply_markup(chat_id, msg_id)
            load_msg = send_telegram_message(chat_id, "⏳ Đang lưu ảnh lên Supabase và ghi vào Sổ quỹ...")
            try:
                # Ghi vào Google Sheet
                sheet_name, row_a1, month, year = append_transaction_to_sheet(pending['data'], pending['public_url'])
                _finalize_receipt_state(confirm_id, 'recorded', sheet_name=sheet_name, row_index=row_a1)

                # Tự động đồng bộ tháng vừa cập nhật vào cơ sở dữ liệu Supabase của Render
                try:
                    sync_month_from_google(month, year)
                    # Gán transaction_id cho media nếu có
                    med_id = pending.get('media_id')
                    if med_id:
                        tx = CashAdvanceTransaction.query.filter_by(external_id=med_id).first()
                        if tx:
                            m = db.session.get(CashAdvanceBillMedia, med_id)
                            if m and not m.transaction_id:
                                m.transaction_id = tx.id
                                db.session.commit()
                except Exception as sync_err:
                    print(f"[CashflowBot] Auto-sync error: {sync_err}")

                d = pending['data']
                text_ok = (
                    f"✅ <b>ĐÃ GHI THÀNH CÔNG VÀO SỔ QUỸ & SUPABASE!</b>\n\n"
                    f"💳 <b>Loại:</b> {html.escape(str(d.get('loai') or ''))}\n"
                    f"💰 <b>Số tiền:</b> {format_money_vn(d.get('so_tien'))} VNĐ\n"
                    f"👤 <b>Giao dịch:</b> {html.escape(str(d.get('nguoi_giao_dich') or ''))}\n"
                    f"📁 <b>Sheet:</b> {html.escape(str(sheet_name))} (Dòng {row_a1})\n"
                    f"📸 <b>Ảnh bill:</b> Đã lưu an toàn lên Supabase"
                )
                send_telegram_message(chat_id, text_ok)
            except Exception as e:
                _finalize_receipt_state(confirm_id, 'failed')
                send_telegram_message(chat_id, f"❌ Lỗi ghi sổ: {html.escape(str(e))}")
            finally:
                _pop_pending_tx(confirm_id)
                _release_in_flight_confirm(confirm_id)
                if load_msg and 'result' in load_msg:
                    delete_telegram_message(chat_id, load_msg['result']['message_id'])

        elif cb_data.startswith('canceltx_'):
            confirm_id = cb_data.split('canceltx_')[1]
            pending = _get_pending_tx(confirm_id)
            if pending and pending.get('chat_id') and not are_chats_matching(pending.get('chat_id'), chat_id):
                answer_callback_query(cq_id, "Bạn không có quyền hủy giao dịch này.")
                send_telegram_message(chat_id, "❌ Lỗi bảo mật: Bạn không có quyền hủy giao dịch từ cuộc trò chuyện khác.")
                return {'ok': True}
            answer_callback_query(cq_id)
            edit_message_reply_markup(chat_id, msg_id)
            _finalize_receipt_state(confirm_id, 'cancelled')
            _pop_pending_tx(confirm_id)
            send_telegram_message(chat_id, "🚫 Đã hủy. Giao dịch KHÔNG được ghi vào Sổ quỹ.")
        else:
            answer_callback_query(cq_id)

        return {'ok': True}

    # 2. Xử lý Message
    if 'message' in update:
        msg = update['message']
        chat_id = str(msg['chat']['id'])
        msg_id = msg['message_id']
        text = (msg.get('text') or '').strip()
        chat_type = msg.get('chat', {}).get('type', 'private')
        print(f"[CashflowBot] Nhận tin nhắn từ chat_id={chat_id} ({chat_type}), text={text[:50] if text else ''}")

        # /id is a safe discovery command and must remain available before
        # whitelist enforcement, so an administrator can add a new chat ID.
        # It only returns Telegram metadata and performs no financial action.
        command = text.split(maxsplit=1)[0].lower() if text else ''
        if command == '/id' or command.startswith('/id@'):
            send_telegram_message(
                chat_id,
                f"Chat ID hiện tại: <code>{html.escape(chat_id)}</code>\n"
                f"Chat type: <code>{html.escape(str(chat_type))}</code>",
                reply_to_message_id=msg_id
            )
            return {'ok': True}

        # Kiểm tra phân quyền chat: Bắt buộc trong production hoặc khi ALLOWED_CHAT_IDS được cấu hình
        allowed_chats = get_allowed_chat_ids()
        is_prod = os.getenv('FLASK_ENV') == 'production' or os.getenv('ENVIRONMENT') == 'production' or bool(os.getenv('RENDER'))
        if is_prod and not allowed_chats:
            print("[CashflowBot Security] Bỏ qua: Production yêu cầu ALLOWED_CHAT_IDS nhưng danh sách đang rỗng.")
            return {'ok': True}

        if allowed_chats and not is_chat_authorized(chat_id, allowed_chats) and not is_chat_authorized(msg.get('chat', {}).get('id'), allowed_chats):
            print(f"[CashflowBot Security] Bỏ qua tin nhắn từ chat không nằm trong ALLOWED_CHAT_IDS: {chat_id}")
            return {'ok': True}

        # Nếu là lệnh báo cáo
        if text.lower() in ('/bc', 'báo cáo', 'bc', '📊 nhận báo cáo tiền gido'):
            now = datetime.now()
            sheet_name, m, y = get_monthly_sheet_name()
            # Đọc dòng tổng từ Google Sheet hoặc database
            monthly = CashAdvanceMonthly.query.filter_by(month=m, year=y).first()
            if monthly:
                report_text = (
                    f"📊 <b>BÁO CÁO DÒNG TIỀN GIDO ({html.escape(str(sheet_name))})</b>\n"
                    f"📅 Ngày: {now.strftime('%d/%m/%Y %H:%M')}\n\n"
                    f"💰 <b>TỒN QUỸ HIỆN TẠI:</b> {format_money_vn(monthly.closing_balance)} VNĐ\n\n"
                    f"📥 <b>Tổng thu:</b> +{format_money_vn(monthly.total_company_receipts + monthly.total_haiban_receipts + monthly.total_other_receipts)} VNĐ\n"
                    f"📤 <b>Tổng chi:</b> -{format_money_vn(monthly.total_advances_spent + monthly.total_haiban_to_company)} VNĐ\n\n"
                    f"👥 <b>TIỀN NHÂN VIÊN ĐANG GIỮ:</b>\n"
                    f"• Lương: {format_money_vn(monthly.total_luong_thu - monthly.total_luong_chi)} VNĐ\n"
                    f"• Xuyên: {format_money_vn(monthly.total_xuyen)} VNĐ\n"
                    f"• Trường: {format_money_vn(monthly.total_truong)} VNĐ\n"
                    f"• Đối tác khác: {format_money_vn(monthly.total_partner)} VNĐ\n\n"
                    f"👉 <i>Xem chi tiết và ảnh biên lai tại Dashboard GIC Logistics</i>"
                )
            else:
                report_text = f"📊 Chưa có dữ liệu tổng kết cho {html.escape(str(sheet_name))}. Vui lòng đồng bộ trên Dashboard."
            send_telegram_message(chat_id, report_text, reply_to_message_id=msg_id)
            return {'ok': True}

        # Nếu là gửi ảnh hoặc file tài liệu (biên lai chuyển khoản)
        file_id = None
        file_name = 'receipt.jpg'
        mime_type = 'image/jpeg'

        if msg.get('photo'):
            # Lấy ảnh độ phân giải cao nhất
            photo_arr = msg['photo']
            file_id = photo_arr[-1]['file_id']
        elif msg.get('document'):
            doc = msg['document']
            doc_mime = doc.get('mime_type', '')
            doc_name = doc.get('file_name', '')
            if doc_mime.startswith('image/') or doc_name.lower().endswith(('.jpg', '.jpeg', '.png', '.pdf')):
                file_id = doc['file_id']
                file_name = doc_name or 'receipt.pdf'
                mime_type = doc_mime or ('application/pdf' if file_name.endswith('.pdf') else 'image/jpeg')

        if file_id:
            caption = (msg.get('caption') or '').strip()
            reply_text = ((msg.get('reply_to_message') or {}).get('text') or (msg.get('reply_to_message') or {}).get('caption') or '').strip()
            pending_qr_text = _get_qr_context(chat_id, 'text') or ''
            effective_caption = caption or reply_text or pending_qr_text

            load_msg = send_telegram_message(chat_id, "⏳ Mắt thần AI đang đọc ảnh, sếp đợi 5 giây...", reply_to_message_id=msg_id)
            try:
                # 1. Tải file từ Telegram API
                bot_token = get_cashflow_bot_token()
                get_f_res = requests.get(f"https://api.telegram.org/bot{bot_token}/getFile?file_id={file_id}", timeout=10).json()
                if not get_f_res.get('ok'):
                    raise Exception("Không thể lấy đường dẫn file từ Telegram.")

                f_path = get_f_res['result']['file_path']
                f_url = f"https://api.telegram.org/file/bot{bot_token}/{f_path}"
                dl_res = requests.get(f_url, timeout=20)
                if dl_res.status_code != 200:
                    raise Exception("Không thể tải file nhị phân từ Telegram.")

                image_bytes = dl_res.content
                image_sha256 = hashlib.sha256(image_bytes).hexdigest()

                existing_state = _find_receipt_state_by_sha256(image_sha256, chat_id)
                if existing_state:
                    if existing_state.status == 'recorded':
                        sheet_info = f" ({html.escape(str(existing_state.sheet_name or ''))}, dòng {existing_state.row_index or '?'})" if existing_state.sheet_name else ''
                        send_telegram_message(
                            chat_id,
                            f"⚠️ Biên lai này đã được ghi vào Sổ quỹ trước đó{sheet_info}. Không tạo dòng mới.",
                            reply_to_message_id=msg_id,
                        )
                        return {'ok': True, 'duplicate_receipt': True}
                    if existing_state.status == 'processing':
                        send_telegram_message(
                            chat_id,
                            "⏳ Biên lai này đang được ghi sổ, vui lòng đợi trong giây lát.",
                            reply_to_message_id=msg_id,
                        )
                        return {'ok': True, 'duplicate_receipt': True}
                    if existing_state.status == 'pending' and existing_state.payload_json:
                        pending_payload = json.loads(existing_state.payload_json)
                        _save_pending_tx(existing_state.media_id, pending_payload)
                        summary_text, reply_markup = _build_receipt_preview(pending_payload['data'], existing_state.media_id)
                        send_telegram_message(chat_id, summary_text, reply_markup=reply_markup, reply_to_message_id=msg_id)
                        return {'ok': True, 'duplicate_receipt': True}

                import base64
                image_b64 = base64.b64encode(image_bytes).decode('utf-8')

                # 2. Phân tích với Gemini AI / Oregon OCR
                if effective_caption:
                    ai_data = extract_receipt_with_gemini(image_b64, mime_type, effective_caption)
                else:
                    ai_data = extract_receipt_with_gemini(image_b64, mime_type)

                if ai_data and ai_data.get('is_qr_request'):
                    bank_name = ai_data.get('bank_name') or ''
                    bank_bin = resolve_bank_bin(bank_name)
                    account_no = re.sub(r'\s+', '', str(ai_data.get('account_no') or ''))
                    account_name = str(ai_data.get('account_name') or '').strip()
                    qr_amount = float(ai_data.get('qr_amount') or 0)
                    qr_add_info = str(ai_data.get('qr_add_info') or '').strip()

                    if load_msg and 'result' in load_msg:
                        delete_telegram_message(chat_id, load_msg['result']['message_id'])

                    if not bank_bin or not account_no:
                        send_telegram_message(
                            chat_id,
                            "❌ Không nhận diện được ngân hàng hoặc số tài khoản từ ảnh QR này. Sếp gửi rõ hơn giúp em nhé.",
                            reply_to_message_id=msg_id
                        )
                        return {'ok': True}

                    if qr_amount <= 0:
                        _save_qr_context(chat_id, 'bank', {
                            'bank_name': bank_name,
                            'bank_bin': bank_bin,
                            'account_no': account_no,
                            'account_name': account_name,
                        })
                        send_telegram_message(
                            chat_id,
                            f"📷 Đã nhận QR của <b>{html.escape(account_name or account_no)}</b> ({html.escape(bank_name)} - <code>{html.escape(account_no)}</code>).\n"
                            f"👉 Sếp nhắn <b>số tiền + nội dung</b> (VD: <code>5tr ung lam hang Tan Thanh Dong Nai</code>) để em sinh mã QR chuyển khoản ngay nhé!",
                            reply_to_message_id=msg_id
                        )
                        return {'ok': True}

                    png_bytes, clean_note = generate_vietqr_png(bank_bin, account_no, account_name, qr_amount, qr_add_info)
                    _pop_qr_context(chat_id, 'text')
                    _pop_qr_context(chat_id, 'bank')
                    qr_caption = (
                        f"📲 <b>MÃ QR CHUYỂN KHOẢN SẴN SỐ TIỀN</b>\n\n"
                        f"🏦 <b>Ngân hàng:</b> {html.escape(bank_name)}\n"
                        f"💳 <b>STK:</b> <code>{html.escape(account_no)}</code> — <b>{html.escape(account_name)}</b>\n"
                        f"💰 <b>Số tiền:</b> <b>{format_money_vn(qr_amount)} VNĐ</b>\n"
                        f"📝 <b>Nội dung CK:</b> <code>{html.escape(clean_note)}</code>\n\n"
                        f"<i>Quét mã xong sếp gửi ảnh bill thành công vào đây để bot tự vào sổ nhé!</i>"
                    )
                    send_telegram_photo(chat_id, png_bytes, caption=qr_caption, reply_to_message_id=msg_id)
                    return {'ok': True}

                # 3. Tạo mã định danh và lưu trữ ảnh ngay lập tức vào Supabase / PostgreSQL
                short_id = _generate_short_id()
                media = save_bill_media(short_id, image_bytes, file_name, mime_type, file_id)

                # Ghi dự phòng mã file và telegram file_id vào Google Sheet tab FileDB
                try:
                    g_tok = get_google_access_token()
                    if g_tok:
                        fdb_url = f"https://sheets.googleapis.com/v4/spreadsheets/{GIDO_SPREADSHEET_ID}/values/FileDB!A:C:append?valueInputOption=USER_ENTERED"
                        requests.post(
                            fdb_url,
                            headers={'Authorization': f'Bearer {g_tok}'},
                            json={'values': [[short_id, file_id, file_name]]},
                            timeout=6
                        )
                except Exception as fdb_err:
                    print(f"[CashflowBot] FileDB backup skipped: {fdb_err}")

                # 4. Xác định URL nội bộ cho bill (tuyệt đối không dùng public bucket link)
                render_host = os.environ.get('RENDER_EXTERNAL_URL') or 'https://gic-logistics.onrender.com'
                internal_bill_url = f"{render_host.rstrip('/')}/advances/bill/{short_id}"

                confirm_id = short_id
                pending_payload = {
                    'data': ai_data,
                    'media_id': short_id,
                    'public_url': internal_bill_url,
                    'chat_id': chat_id
                }
                _save_pending_tx(confirm_id, pending_payload)
                _save_receipt_state_pending(short_id, image_sha256, chat_id, pending_payload)

                summary_text, reply_markup = _build_receipt_preview(ai_data, confirm_id)
                send_telegram_message(chat_id, summary_text, reply_markup=reply_markup, reply_to_message_id=msg_id)

            except Exception as err:
                print(f"[CashflowBot] Error processing receipt: {err}")
                send_telegram_message(chat_id, f"❌ Lỗi xử lý hóa đơn: {html.escape(str(err))}", reply_to_message_id=msg_id)
            finally:
                if load_msg and 'result' in load_msg:
                    delete_telegram_message(chat_id, load_msg['result']['message_id'])

        elif text.startswith('/start ') or text.startswith('/bill ') or text.startswith('/start@') or text.startswith('/bill@'):
            parts = text.split(maxsplit=1)
            payload = parts[1].strip() if len(parts) > 1 else ''
            if payload:
                from app.services.advance_service import get_bill_media
                media = get_bill_media(payload)
                bot_token = get_cashflow_bot_token()
                if media and media.data_base64:
                    import base64
                    send_photo_url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
                    photo_bytes = base64.b64decode(media.data_base64)
                    caption = f"🧾 <b>Biên lai / Chứng từ</b>: <code>{html.escape(payload)}</code>"
                    requests.post(
                        send_photo_url,
                        data={'chat_id': chat_id, 'caption': caption, 'parse_mode': 'HTML'},
                        files={'photo': (media.filename or 'bill.jpg', photo_bytes, media.mime_type or 'image/jpeg')},
                        timeout=15
                    )
                    return {'ok': True}
                elif media and media.file_id:
                    send_photo_url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
                    caption = f"🧾 <b>Biên lai / Chứng từ</b>: <code>{html.escape(payload)}</code>"
                    requests.post(
                        send_photo_url,
                        json={'chat_id': chat_id, 'photo': media.file_id, 'caption': caption, 'parse_mode': 'HTML'},
                        timeout=10
                    )
                    return {'ok': True}
                else:
                    send_telegram_message(
                        chat_id,
                        f"⚠️ Không tìm thấy ảnh hóa đơn cho mã <code>{html.escape(payload)}</code>.\n"
                        f"Ảnh có thể đã cũ hoặc chưa được lưu trên hệ thống.",
                        reply_to_message_id=msg_id
                    )
                    return {'ok': True}

        elif text in ('/start', '/help', 'menu', '/bd'):
            welcome = (
                f"👋 Chào sếp! Em là <b>Bot Theo Dõi Dòng Tiền GIDO</b>.\n\n"
                f"📸 Sếp chỉ cần <b>gửi ảnh bill chuyển khoản ngân hàng</b> vào đây, AI sẽ tự động đọc tiền, phân loại và lưu ảnh lên <b>Supabase</b>!\n"
                f"📲 Hoặc gửi <b>ảnh QR + tin nhắn xin ứng</b>, bot sẽ tự sinh lại <b>mã QR điền sẵn số tiền & nội dung</b> để sếp quét luôn!\n\n"
                f"👉 Gõ <code>/bc</code> để xem tổng quan tồn quỹ và tiền nhân viên đang giữ."
            )
            send_telegram_message(chat_id, welcome, reply_to_message_id=msg_id)
        elif text and not text.startswith('/'):
            pending_bank = _get_qr_context(chat_id, 'bank')
            if pending_bank:
                parsed = parse_qr_text_with_gemini(text)
                if parsed and float(parsed.get('amount') or 0) > 0:
                    try:
                        png_bytes, clean_note = generate_vietqr_png(
                            pending_bank['bank_bin'],
                            pending_bank['account_no'],
                            pending_bank.get('account_name', ''),
                            parsed['amount'],
                            parsed.get('add_info') or 'gido tt'
                        )
                        _pop_qr_context(chat_id, 'bank')
                        _pop_qr_context(chat_id, 'text')
                        qr_caption = (
                            f"📲 <b>MÃ QR CHUYỂN KHOẢN SẴN SỐ TIỀN</b>\n\n"
                            f"🏦 <b>Ngân hàng:</b> {html.escape(pending_bank.get('bank_name') or '')}\n"
                            f"💳 <b>STK:</b> <code>{html.escape(pending_bank['account_no'])}</code> — <b>{html.escape(pending_bank.get('account_name') or '')}</b>\n"
                            f"💰 <b>Số tiền:</b> <b>{format_money_vn(parsed['amount'])} VNĐ</b>\n"
                            f"📝 <b>Nội dung CK:</b> <code>{html.escape(clean_note)}</code>\n\n"
                            f"<i>Quét mã xong sếp gửi ảnh bill thành công vào đây để bot tự vào sổ nhé!</i>"
                        )
                        send_telegram_photo(chat_id, png_bytes, caption=qr_caption, reply_to_message_id=msg_id)
                        return {'ok': True}
                    except Exception as qr_err:
                        send_telegram_message(chat_id, f"❌ Lỗi tạo VietQR: {html.escape(str(qr_err))}", reply_to_message_id=msg_id)
                        return {'ok': True}
            if re.search(r'(\d+\s*(tr|triệu|trieu|k|m|nghìn|nghin)|\d{1,3}([.,]\d{3})+)', text, re.IGNORECASE):
                _save_qr_context(chat_id, 'text', text)

    return {'ok': True}
