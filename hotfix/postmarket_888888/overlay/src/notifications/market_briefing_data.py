"""Read-only briefing inputs. Unknown timestamps/units must remain unknown.

The KIS market-flow API supplies amounts, but its current official schema omits
their unit and source timestamp. Preserve the raw fields and block dispatch
until that contract has independent primary-source verification.
"""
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
FLOW_MARKETS = ('KOSPI', 'KOSDAQ', 'KOSPI200', 'KOSPI200_FUTURES')
KIWOOM_CLOSING_TIME_SENTINEL = '888888'
KIWOOM_CLOSING_TIME_SENTINELS = ('888888', '999999')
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
        if not result.is_finite(): raise ValueError('non-finite number')
        return result
    except (InvalidOperation, TypeError) as error:
        raise ValueError('Missing or invalid numeric field') from error


def signed_change(value, sign):
    value = abs(number(value))
    if str(sign) in ('1', '2'): return value
    if str(sign) in ('4', '5'): return -value
    if str(sign) == '3' and value == 0: return value
    raise ValueError('Invalid change/sign pair')


def parse_index(body, market, queried_at, allow_closing_sentinel=False):
    if str(body.get('return_code')) != '0': raise ValueError('Index API failure')
    price = abs(number(body.get('cur_prc')))
    change = signed_change(body.get('pred_pre'), body.get('pred_pre_sig'))
    pct = signed_change(body.get('flu_rt'), body.get('pred_pre_sig'))
    if price <= 0 or price - change <= 0: raise ValueError('Invalid index price')
    if abs(change / (price - change) * 100 - pct) > Decimal('.02'):
        raise ValueError('Index change/percentage mismatch')
    rows = body.get('inds_cur_prc_tm') or []
    latest = next(iter(rows), {})
    stamp = latest.get('tm_n')
    source_time = None
    if stamp:
        if not re.fullmatch(r'\d{6}', stamp):
            raise ValueError('Invalid index source time')
        if stamp in KIWOOM_CLOSING_TIME_SENTINELS:
            if not allow_closing_sentinel:
                raise ValueError('Closing time sentinel not allowed outside POSTMARKET')
            # Post-close ka20001 responses use tm_n in {'888888', '999999'} as closing sentinels;
            # keep price/change reconciliation active across all closing sentinel rows and treat time/close as unconfirmed.
            if abs(number(latest.get('cur_prc_n'))) != price:
                raise ValueError('Index top price/time-series mismatch')
            for row in rows:
                if row.get('tm_n') in KIWOOM_CLOSING_TIME_SENTINELS:
                    if abs(number(row.get('cur_prc_n'))) != price:
                        raise ValueError('Index closing sentinel price mismatch')
                    if row.get('pred_pre_n') not in (None, '') and row.get('pred_pre_sig_n') not in (None, ''):
                        if signed_change(row.get('pred_pre_n'), row.get('pred_pre_sig_n')) != change:
                            raise ValueError('Index closing sentinel change mismatch')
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


def parse_kis_index(body, market, queried_at):
    """KIS FHPUP02100000 fallback; the response does not prove a closing timestamp."""
    if market not in ('KOSPI', 'KOSDAQ', 'KOSPI200'):
        raise ValueError('Unsupported KIS index market')
    if body.get('rt_cd') != '0' or not isinstance(body.get('output'), dict):
        raise ValueError('KIS index API failure')
    row = body['output']
    price = number(row.get('bstp_nmix_prpr'))
    sign = row.get('prdy_vrss_sign')
    change = signed_change(row.get('bstp_nmix_prdy_vrss'), sign)
    pct = signed_change(row.get('bstp_nmix_prdy_ctrt'), sign)
    previous = price - change
    if price <= 0 or previous <= 0:
        raise ValueError('KIS invalid index price')
    if abs(change / previous * 100 - pct) > Decimal('.02'):
        raise ValueError('KIS index change/percentage mismatch')
    return dict(market=market, price=str(price), change=str(change), pct=str(pct),
                source='KIS FHPUP02100000 · 국내 업종현재지수',
                queried_at=kst(queried_at).isoformat(), price_date=None, source_time=None,
                final=False, status='AVAILABLE', date_note='API 기준일·최종 마감 여부 미제공')


def parse_spot_flow(pages, market, request_date, queried_at):
    if market not in ('KOSPI', 'KOSDAQ'): raise ValueError('Unsupported cash market')
    expected = '001' if market == 'KOSPI' else '101'
    rows = []
    for page in pages:
        if str(page.get('return_code')) != '0': raise ValueError('Cash flow API failure')
        rows.extend(r for r in page.get('inds_netprps', []) if r.get('inds_cd') == expected)
    if len(rows) != 1: raise ValueError('Missing/duplicate exact market total')
    row = rows[0]
    values = {key: str(number(row.get(field))) for key, field in
              [('foreign', 'frgnr_netprps'), ('institution', 'orgn_netprps')]}
    values['individual'] = str(number(row['ind_netprps'])) if row.get('ind_netprps') not in (None, '') else None
    return dict(market=market, **values, unit='억원', request_date=request_date,
                source_date=None, source_time=None, queried_at=kst(queried_at).isoformat(),
                source='KIWOOM ka10051 · KRX · 금액', final=False, status='AVAILABLE')


def parse_futures_flow(body, queried_at):
    """KIS K2I/F001 all-market investor net positions, in contracts, not KRW."""
    if body.get('rt_cd') != '0' or not isinstance(body.get('output'), list) or len(body['output']) != 1:
        raise ValueError('Futures flow API failure')
    row = body['output'][0]
    values = {}
    for label, prefix in [('foreign', 'frgn'), ('institution', 'orgn'), ('individual', 'prsn')]:
        # Quantity is independently reported. Never convert *_tr_pbmn to KRW or use it as a fallback.
        quantity = number(row.get(prefix + '_ntby_qty'))
        if quantity != quantity.to_integral_value():
            raise ValueError('Fractional futures contracts')
        values[label] = str(quantity)
    return dict(market='KOSPI200_FUTURES', **values, unit='계약',
                source='KIS FHPTJ04030000 · K2I/F001 · 코스피200 선물시장 투자주체 전체',
                source_date=None, source_time=None, queried_at=kst(queried_at).isoformat(),
                final=False, status='AVAILABLE')



def nearest_contract(board, quote_body, queried_at, code=None):
    if board.get('rt_cd') != '0' or quote_body.get('rt_cd') != '0': raise ValueError('Futures quote API failure')
    rows = [r for r in board.get('output', []) if re.fullmatch(r'F \d{6}', r.get('hts_kor_isnm', ''))
            and re.fullmatch(r'A01\d{3}|101[A-Z0-9]{3}', r.get('futs_shrn_iscd', ''))
            and number(r.get('hts_rmnn_dynu')) >= 0]
    if not rows: raise ValueError('No standard KOSPI200 contract')
    chosen = min(rows, key=lambda r: number(r['hts_rmnn_dynu']))
    if code is not None and chosen['futs_shrn_iscd'] != code: raise ValueError('Contract mismatch')
    q = quote_body.get('output1', {})
    if q.get('hts_kor_isnm') != chosen['hts_kor_isnm']: raise ValueError('Contract name mismatch')
    expiry = datetime.strptime(q['futs_last_tr_date'], '%Y%m%d').date()
    if expiry < kst(queried_at).date(): raise ValueError('Expired futures contract')
    price = number(q['futs_prpr']); prev = number(q['futs_prdy_clpr'])
    change = signed_change(q['futs_prdy_vrss'], q['prdy_vrss_sign'])
    pct = signed_change(q['futs_prdy_ctrt'], q['prdy_vrss_sign'])
    if price <= 0 or prev <= 0 or abs(price - prev - change) > Decimal('.01'):
        raise ValueError('Futures previous-close mismatch')
    if abs(change / prev * 100 - pct) > Decimal('.02'): raise ValueError('Futures percentage mismatch')
    return dict(market='KOSPI200_FUTURES', price=str(price), change=str(change), pct=str(pct),
                contract=chosen['futs_shrn_iscd'], contract_name=chosen['hts_kor_isnm'], expiry=str(expiry),
                source='KIS FHMIF10000000', price_date=None, source_time=None,
                queried_at=kst(queried_at).isoformat(), final=False, status='AVAILABLE')


def account_holdings(positions):
    result = []; seen = set()
    for p in positions:
        code = str(p['stock_code']).strip()
        if code in seen or not re.fullmatch(r'\d{6}|Q\d{6}', code): raise ValueError('Invalid/duplicate account code')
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
        fees = number(p.get('account_fees')); tax = number(p.get('account_tax'))
        if evaluated != price * number(p['quantity']) or evaluated - invested - fees - tax != amount:
            raise ValueError('Account amount/fee/tax reconciliation mismatch')
        result.append(dict(stock_code=code, stock_name=p['stock_name'], current_price=str(price),
                           daily_change=str(price - prev), daily_change_pct=str((price - prev) / prev * 100),
                           pnl_amount=str(amount), pnl_pct=str(rate), source='KIWOOM kt00018',
                           queried_at=p.get('account_queried_at'), price_date=None, source_time=None))
    return result


def assert_dispatchable(snapshot):
    """Allow partial provider delay, but never mixed markets, units, reversed signs or empty briefings."""
    quotes, flows = snapshot.get('quotes', {}), snapshot.get('flows', {})
    allowed_quotes = {m[0] for m in INDICES} | {'KOSPI200_FUTURES'}
    known_quotes = 0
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
        known_quotes += 1
    if known_quotes < 2 or not any(m in quotes and quotes[m].get('status') == 'AVAILABLE'
                                  for m in ('KOSPI', 'KOSDAQ')):
        raise ValueError('BRIEFING_CORE_QUOTES_MISSING')
    required_units = {'KOSPI': '억원', 'KOSDAQ': '억원', 'KOSPI200_FUTURES': '계약'}
    known_flows = 0
    for market, flow in flows.items():
        if market not in required_units or flow.get('market') != market:
            raise ValueError('BRIEFING_FLOW_MARKET_MISMATCH: ' + market)
        if flow.get('status') != 'AVAILABLE':
            continue
        if flow.get('unit') != required_units[market] or not flow.get('source') or not flow.get('queried_at'):
            raise ValueError('BRIEFING_FLOW_UNVERIFIED: ' + market)
        for who in ('foreign', 'institution'):
            number(flow.get(who))
        if market == 'KOSPI200_FUTURES':
            for who in ('foreign', 'institution', 'individual'):
                qty = number(flow.get(who))
                if qty != qty.to_integral_value():
                    raise ValueError('BRIEFING_FUTURES_INVALID_CONTRACTS')
        known_flows += 1
    if known_flows < 2 or not any(m in flows and flows[m].get('status') == 'AVAILABLE'
                                 for m in ('KOSPI', 'KOSDAQ')):
        raise ValueError('BRIEFING_CORE_FLOWS_MISSING')



class MarketBriefingCollector:
    """Only allowlisted market-data endpoints; no account/order/mail/state writes."""
    def __init__(self, kiwoom, session=None, clock=None):
        self.kiwoom = kiwoom
        self.http = session or requests.Session()
        self.clock = clock or (lambda: datetime.now(KST))
        self.kis_token = None

    def _kiwoom(self, api, body, paginate=False):
        assert api in ('ka20001', 'ka10051')
        token = self.kiwoom.access_token or self.kiwoom.get_access_token()
        if not token or token == 'MOCK_ACCESS_TOKEN': raise ValueError('Live Kiwoom token required')
        pages = []; next_key = ''; seen = set()
        for _ in range(20):
            response = self.http.post('https://api.kiwoom.com/api/dostk/sect', json=body,
                headers={'authorization': 'Bearer ' + token, 'api-id': api,
                         'cont-yn': 'Y' if next_key else 'N', 'next-key': next_key}, timeout=15)
            response.raise_for_status(); data = response.json()
            if str(data.get('return_code')) != '0': raise ValueError(api + ' business failure')
            pages.append(data)
            if not paginate or response.headers.get('cont-yn') != 'Y': return pages
            next_key = response.headers.get('next-key')
            if not next_key or next_key in seen: raise ValueError('Broken flow pagination')
            seen.add(next_key); time.sleep(.25)
        raise ValueError('Flow pagination limit')

    def _kis(self, endpoint, tr, params):
        allowed = {'display-board-futures', 'inquire-price', 'inquire-investor-time-by-market', 'inquire-index-price'}
        if endpoint not in allowed: raise ValueError('Read-only endpoint required')
        key = os.environ.get('KIS_APP_KEY'); secret = os.environ.get('KIS_APP_SECRET')
        if not key or not secret: raise ValueError('Existing KIS credentials required')
        host = 'https://openapi.koreainvestment.com:9443'
        if not self.kis_token:
            r = self.http.post(host + '/oauth2/tokenP', json={'grant_type': 'client_credentials',
                               'appkey': key, 'appsecret': secret}, timeout=15)
            r.raise_for_status(); self.kis_token = r.json().get('access_token')
            if not self.kis_token: raise ValueError('KIS OAuth failure')
        domain = 'domestic-stock' if endpoint in ('inquire-investor-time-by-market', 'inquire-index-price') else 'domestic-futureoption'
        r = self.http.get(host + '/uapi/' + domain + '/v1/quotations/' + endpoint, params=params,
            headers={'authorization': 'Bearer ' + self.kis_token, 'appkey': key,
                     'appsecret': secret, 'tr_id': tr, 'custtype': 'P'}, timeout=15)
        r.raise_for_status(); data = r.json()
        if data.get('rt_cd') != '0': raise ValueError(tr + ' business failure')
        return data

    def collect(self, asof, session_code):
        asof = kst(asof)
        if session_code not in SESSIONS: raise ValueError('Invalid briefing session')
        allow_closing_sentinel = SESSIONS[session_code][0] == 'POSTMARKET'
        result = dict(session=session_code, request_date=asof.date().isoformat(),
                      queried_at=kst(self.clock()).isoformat(), quotes={}, flows={}, errors=[],
                      source_contract_verified=None)
        for market, mt, code in INDICES:
            try:
                result['quotes'][market] = parse_index(
                    self._kiwoom('ka20001', {'mrkt_tp': mt, 'inds_cd': code})[0],
                    market,
                    self.clock(),
                    allow_closing_sentinel=allow_closing_sentinel,
                )
            except (ValueError, KeyError, requests.RequestException) as exc:
                logger.warning("Kiwoom ka20001 index fetch failed market=%s error=%s", market, _safe_error_reason(exc))
                result['errors'].append(market + ': 지수 조회/검증 실패')
            time.sleep(.25)
        # After the close, the Kiwoom intraday-index endpoint can have missing
        # or unverifiable quotes. Recover each missing exact market from the
        # independently checked KIS index quote endpoint; never use an old quote.
        kis_index_codes = {'KOSPI': '0001', 'KOSDAQ': '1001', 'KOSPI200': '2001'}
        for market, _, _ in INDICES:
            if market in result['quotes']:
                continue
            try:
                body = self._kis('inquire-index-price', 'FHPUP02100000', {
                    'FID_COND_MRKT_DIV_CODE': 'U',
                    'FID_INPUT_ISCD': kis_index_codes[market]})
                result['quotes'][market] = parse_kis_index(body, market, self.clock())
            except (ValueError, KeyError, requests.RequestException) as exc:
                result['errors'].append(market + ': KIS 지수 보완 실패 (' + type(exc).__name__ + ')')
            time.sleep(.25)
        for market, mt in [('KOSPI', '0'), ('KOSDAQ', '1')]:
            try:
                result['flows'][market] = parse_spot_flow(self._kiwoom('ka10051', {
                    'mrkt_tp': mt, 'amt_qty_tp': '0', 'base_dt': asof.strftime('%Y%m%d'), 'stex_tp': '1'}, True),
                    market, asof.date().isoformat(), self.clock())
            except (ValueError, KeyError, requests.RequestException) as exc:
                logger.warning("Kiwoom ka10051 spot flow failed market=%s error=%s", market, _safe_error_reason(exc))
                result['errors'].append(market + ': 현물 수급 조회/검증 실패')
            time.sleep(.25)
        try:
            board = self._kis('display-board-futures', 'FHPIF05030200', {
                'FID_COND_MRKT_DIV_CODE': 'F', 'FID_COND_SCR_DIV_CODE': '20503', 'FID_COND_MRKT_CLS_CODE': ''})
            candidates = [r for r in board['output'] if re.fullmatch(r'F \d{6}', r.get('hts_kor_isnm', '')) and number(r.get('hts_rmnn_dynu')) >= 0]
            code = min(candidates, key=lambda r: number(r['hts_rmnn_dynu']))['futs_shrn_iscd']
            time.sleep(.25)
            quote = self._kis('inquire-price', 'FHMIF10000000', {'FID_COND_MRKT_DIV_CODE': 'F', 'FID_INPUT_ISCD': code})
            result['quotes']['KOSPI200_FUTURES'] = nearest_contract(board, quote, self.clock(), code)
            time.sleep(.25)
            raw = self._kis('inquire-investor-time-by-market', 'FHPTJ04030000', {'FID_INPUT_ISCD': 'K2I', 'FID_INPUT_ISCD_2': 'F001'})
            result['flows']['KOSPI200_FUTURES'] = parse_futures_flow(raw, self.clock())
        except (ValueError, KeyError, requests.RequestException):
            result['errors'].append('KOSPI200 선물 조회/검증 실패')
        return result


def load_morning_snapshot(state_dir, request_date):
    path = Path(state_dir) / 'prepared_dispatch' / 'market_morning.json'
    if not path.exists(): return None
    data = json.loads(path.read_text(encoding='utf-8'))
    return data if data.get('request_date') == request_date and data.get('session') == '0935' else None


def save_morning_snapshot(state_dir, snapshot):
    if snapshot['session'] != '0935': return
    assert_dispatchable(snapshot)
    path = Path(state_dir) / 'prepared_dispatch' / 'market_morning.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding='utf-8')

