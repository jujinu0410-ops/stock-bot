"""Read-only Kiwoom-only market briefing inputs. Unknown timestamps/units remain unknown."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import os
import re
import time
import requests
from src.utils.logger import logger

KST = ZoneInfo('Asia/Seoul')
SESSIONS = {'0935': ('INTRADAY', '장초반 브리핑 (09:35)'),
            '1335': ('INTRADAY', '오후장 브리핑 (13:35)'),
            '1550': ('POSTMARKET', '장마감 브리핑 (15:50)')}
INDICES = [('KOSPI', '0', '001'), ('KOSDAQ', '1', '101'), ('KOSPI200', '2', '201')]
REQUIRED_INDICES = ('KOSPI', 'KOSDAQ', 'KOSPI200')
FLOW_MARKETS = ('KOSPI', 'KOSDAQ')
KIWOOM_MIN_INTERVAL_SEC = 0.34
KIWOOM_CLOSING_TIME_SENTINEL = '888888'
_SECRET_KEY_PATTERN = (
    r'(?:access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|'
    r'api[_-]?key|api[_-]?secret|app[_-]?key|app[_-]?secret|'
    r'secret[_-]?key|client[_-]?secret|x[-_]?api[-_]?key|'
    r'authorization|secret|token|pass(?:word|wd))'
)
_QUOTED_BEARER_RE = re.compile(
    r"(?i)(['\"]?authorization['\"]?\s*[:=]\s*)(['\"])\s*bearer\s+(?:\\.|(?!\2).)*\2"
)
_AUTH_SCHEME_RE = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*(?:bearer|basic|token|apikey|digest)\s+)(?!\[REDACTED\])[^\s\"',;&}\]]+"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+(?!\[REDACTED\])[^\s\"',;&}\]]+")
_QUOTED_SECRET_KV_RE = re.compile(
    rf"(?i)(['\"]?{_SECRET_KEY_PATTERN}['\"]?\s*[:=]\s*)(['\"])(?!Bearer \[REDACTED\]\2)(?!\[REDACTED\]\2)(?:\\.|(?!\2).)*\2"
)
_UNQUOTED_SECRET_KV_RE = re.compile(
    rf"(?i)((?:(?<=[?&])|\b){_SECRET_KEY_PATTERN}\b\s*[:=]\s*)(?!Bearer \[REDACTED\])(?!\[REDACTED\])[^\s\"',;&}}\]]+"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")


def _safe_error_reason(exc):
    """Format a concise, secret-free failure reason for diagnostic logs."""
    if isinstance(exc, requests.RequestException):
        resp = getattr(exc, 'response', None)
        status = getattr(resp, 'status_code', None)
        return f'{type(exc).__name__}(HTTP {status})' if status is not None else type(exc).__name__
    msg = ' '.join(str(exc or '').split())
    msg = _QUOTED_BEARER_RE.sub(r'\1\2Bearer [REDACTED]\2', msg)
    msg = _AUTH_SCHEME_RE.sub(r'\1[REDACTED]', msg)
    msg = _BEARER_RE.sub('Bearer [REDACTED]', msg)
    msg = _QUOTED_SECRET_KV_RE.sub(r'\1\2[REDACTED]\2', msg)
    msg = _UNQUOTED_SECRET_KV_RE.sub(r'\1[REDACTED]', msg)
    msg = _JWT_RE.sub('[REDACTED]', msg)
    return f'{type(exc).__name__}: {msg[:120]}' if msg else type(exc).__name__


def enabled():
    return os.getenv('STOCKBOT_REPORT_PROFILE', '').upper() == 'MARKET_BRIEFING'


def kst(value):
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    return value.replace(tzinfo=KST) if value.tzinfo is None else value.astimezone(KST)


def number(value):
    try:
        result = Decimal(str(value).replace(',', '').strip())
        if not result.is_finite():
            raise ValueError('non-finite number')
        return result
    except (InvalidOperation, TypeError) as error:
        raise ValueError('Missing or invalid numeric field') from error


def signed_change(value, sign):
    value = abs(number(value))
    if str(sign) in ('1', '2'):
        return value
    if str(sign) in ('4', '5'):
        return -value
    if str(sign) == '3' and value == 0:
        return value
    raise ValueError('Invalid change/sign pair')


def parse_index(body, market, queried_at):
    if str(body.get('return_code')) != '0':
        raise ValueError('Index API failure')
    price = abs(number(body.get('cur_prc')))
    change = signed_change(body.get('pred_pre'), body.get('pred_pre_sig'))
    pct = signed_change(body.get('flu_rt'), body.get('pred_pre_sig'))
    if price <= 0 or price - change <= 0:
        raise ValueError('Invalid index price')
    if abs(change / (price - change) * 100 - pct) > Decimal('.02'):
        raise ValueError('Index change/percentage mismatch')
    latest = next(iter(body.get('inds_cur_prc_tm') or []), {})
    stamp = latest.get('tm_n')
    source_time = None
    if stamp:
        if not re.fullmatch(r'\d{6}', stamp):
            raise ValueError('Invalid index source time')
        if stamp == KIWOOM_CLOSING_TIME_SENTINEL:
            # Post-close ka20001 responses use tm_n='888888' as a closing sentinel; keep price reconciliation active.
            source_time = None
        else:
            datetime.strptime(stamp, '%H%M%S')
            source_time = stamp
        if abs(number(latest.get('cur_prc_n'))) != price:
            raise ValueError('Index top price/time-series mismatch')
    return dict(market=market, price=str(price), change=str(change), pct=str(pct),
                source='KIWOOM ka20001', queried_at=kst(queried_at).isoformat(),
                price_date=None, source_time=source_time, final=False,
                status='AVAILABLE', date_note='API 기준일 미제공')


def parse_spot_flow(pages, market, request_date, queried_at):
    if market not in FLOW_MARKETS:
        raise ValueError('Unsupported cash market')
    expected = '001' if market == 'KOSPI' else '101'
    rows = []
    for page in pages:
        if str(page.get('return_code')) != '0':
            raise ValueError('Cash flow API failure')
        rows.extend(r for r in page.get('inds_netprps', []) if r.get('inds_cd') == expected)
    if len(rows) != 1:
        raise ValueError('Missing/duplicate exact market total')
    row = rows[0]
    values = {key: str(number(row.get(field))) for key, field in
              [('foreign', 'frgnr_netprps'), ('institution', 'orgn_netprps')]}
    values['individual'] = str(number(row['ind_netprps'])) if row.get('ind_netprps') not in (None, '') else None
    return dict(market=market, **values, unit='억원', request_date=request_date,
                source_date=None, source_time=None, queried_at=kst(queried_at).isoformat(),
                source='KIWOOM ka10051 · KRX · 금액', final=False, status='AVAILABLE')


def account_holdings(positions):
    result = []
    seen = set()
    for p in positions:
        code = str(p['stock_code']).strip()
        if code in seen or not re.fullmatch(r'\d{6}|Q\d{6}', code):
            raise ValueError('Invalid/duplicate account code')
        seen.add(code)
        price = number(p.get('raw_balance_price'))
        prev = abs(number(p.get('raw_pred_close_str')))
        amount = number(p.get('account_eval_pnl_amount'))
        rate = number(p.get('account_eval_pnl_pct'))
        if price <= 0 or prev <= 0 or number(p.get('quantity')) <= 0:
            raise ValueError('Missing live account price/previous close/quantity')
        if p.get('current_price_source') != 'KIWOOM_CUR_PRC' or number(p.get('current_price')) != price:
            raise ValueError('Account price source mismatch')
        evaluated = number(p.get('account_eval_amount'))
        invested = number(p.get('account_purchase_amount'))
        fees = number(p.get('account_fees'))
        tax = number(p.get('account_tax'))
        if evaluated != price * number(p['quantity']) or evaluated - invested - fees - tax != amount:
            raise ValueError('Account amount/fee/tax reconciliation mismatch')
        result.append(dict(stock_code=code, stock_name=p['stock_name'], current_price=str(price),
                           daily_change=str(price - prev), daily_change_pct=str((price - prev) / prev * 100),
                           pnl_amount=str(amount), pnl_pct=str(rate), source='KIWOOM kt00018',
                           queried_at=p.get('account_queried_at'), price_date=None, source_time=None))
    return result


def assert_dispatchable(snapshot):
    """Require complete Kiwoom spot indices and cash flows; fail closed on partial omissions."""
    quotes, flows = snapshot.get('quotes', {}), snapshot.get('flows', {})
    allowed_quotes = set(REQUIRED_INDICES)
    for market, q in quotes.items():
        if market not in allowed_quotes or q.get('market') != market:
            raise ValueError('BRIEFING_QUOTE_MARKET_MISMATCH: ' + market)
        if q.get('status') != 'AVAILABLE':
            continue
        if not q.get('source') or not q.get('queried_at'):
            raise ValueError('BRIEFING_QUOTE_PROVENANCE: ' + market)
        number(q.get('price'))
        number(q.get('change'))
        number(q.get('pct'))
    missing_quotes = [m for m in REQUIRED_INDICES if (quotes.get(m) or {}).get('status') != 'AVAILABLE']
    if missing_quotes:
        raise ValueError('BRIEFING_CORE_QUOTES_MISSING: missing=' + ','.join(missing_quotes))

    required_units = {'KOSPI': '억원', 'KOSDAQ': '억원'}
    for market, flow in flows.items():
        if market not in required_units or flow.get('market') != market:
            raise ValueError('BRIEFING_FLOW_MARKET_MISMATCH: ' + market)
        if flow.get('status') != 'AVAILABLE':
            continue
        if flow.get('unit') != required_units[market] or not flow.get('source') or not flow.get('queried_at'):
            raise ValueError('BRIEFING_FLOW_UNVERIFIED: ' + market)
        for who in ('foreign', 'institution'):
            number(flow.get(who))
    missing_flows = [m for m in required_units if (flows.get(m) or {}).get('status') != 'AVAILABLE']
    if missing_flows:
        raise ValueError('BRIEFING_CORE_FLOWS_MISSING: missing=' + ','.join(missing_flows))


class MarketBriefingCollector:
    """Only allowlisted Kiwoom market-data endpoints; no account/order/mail/state writes."""
    def __init__(self, kiwoom, session=None, clock=None, min_interval=KIWOOM_MIN_INTERVAL_SEC, monotonic=None):
        self.kiwoom = kiwoom
        self.http = session or requests.Session()
        self.clock = clock or (lambda: datetime.now(KST))
        self.min_interval = max(float(min_interval), KIWOOM_MIN_INTERVAL_SEC)
        self._monotonic = monotonic or time.monotonic
        self._last_kiwoom_call = None

    def _pace_kiwoom_call(self):
        if self._last_kiwoom_call is not None:
            wait = self.min_interval - (self._monotonic() - self._last_kiwoom_call)
            if wait > 0:
                time.sleep(wait)
        self._last_kiwoom_call = self._monotonic()

    def _kiwoom(self, api, body, paginate=False):
        assert api in ('ka20001', 'ka10051')
        token = self.kiwoom.access_token or self.kiwoom.get_access_token()
        if not token or token == 'MOCK_ACCESS_TOKEN':
            raise ValueError('Live Kiwoom token required')
        pages = []
        next_key = ''
        seen = set()
        for _ in range(20):
            self._pace_kiwoom_call()
            response = self.http.post(
                'https://api.kiwoom.com/api/dostk/sect',
                json=body,
                headers={'authorization': 'Bearer ' + token, 'api-id': api,
                         'cont-yn': 'Y' if next_key else 'N', 'next-key': next_key},
                timeout=15,
            )
            response.raise_for_status()
            data = response.json()
            if str(data.get('return_code')) != '0':
                raise ValueError(api + ' business failure')
            pages.append(data)
            if not paginate or response.headers.get('cont-yn') != 'Y':
                return pages
            next_key = response.headers.get('next-key')
            if not next_key or next_key in seen:
                raise ValueError('Broken flow pagination')
            seen.add(next_key)
        raise ValueError('Flow pagination limit')

    def collect(self, asof, session_code):
        asof = kst(asof)
        if session_code not in SESSIONS:
            raise ValueError('Invalid briefing session')
        result = dict(
            session=session_code,
            request_date=asof.date().isoformat(),
            queried_at=kst(self.clock()).isoformat(),
            quotes={},
            flows={},
            errors=[],
            provider_mode='KIWOOM_ONLY',
            source_contract_verified=None,
        )
        for market, mt, code in INDICES:
            try:
                result['quotes'][market] = parse_index(
                    self._kiwoom('ka20001', {'mrkt_tp': mt, 'inds_cd': code})[0],
                    market,
                    self.clock(),
                )
            except (ValueError, KeyError, requests.RequestException) as exc:
                logger.warning("Kiwoom ka20001 index fetch failed market=%s error=%s", market, _safe_error_reason(exc))
                result['errors'].append(f"{market}: 키움(ka20001) 지수 조회/검증 실패 ({type(exc).__name__})")
        for market, mt in [('KOSPI', '0'), ('KOSDAQ', '1')]:
            try:
                result['flows'][market] = parse_spot_flow(
                    self._kiwoom(
                        'ka10051',
                        {'mrkt_tp': mt, 'amt_qty_tp': '0', 'base_dt': asof.strftime('%Y%m%d'), 'stex_tp': '1'},
                        True,
                    ),
                    market,
                    asof.date().isoformat(),
                    self.clock(),
                )
            except (ValueError, KeyError, requests.RequestException) as exc:
                logger.warning("Kiwoom ka10051 spot flow failed market=%s error=%s", market, _safe_error_reason(exc))
                result['errors'].append(f"{market}: 키움(ka10051) 현물 수급 조회/검증 실패 ({type(exc).__name__})")
        return result


def load_morning_snapshot(state_dir, request_date):
    path = Path(state_dir) / 'prepared_dispatch' / 'market_morning.json'
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding='utf-8'))
    return data if data.get('request_date') == request_date and data.get('session') == '0935' else None


def save_morning_snapshot(state_dir, snapshot):
    if snapshot['session'] != '0935':
        return
    assert_dispatchable(snapshot)
    path = Path(state_dir) / 'prepared_dispatch' / 'market_morning.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding='utf-8')
