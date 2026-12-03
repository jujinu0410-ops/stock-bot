"""Compact Gmail-compatible briefing with inline styles and source provenance."""
from datetime import datetime
from html import escape
import re
from urllib.parse import urlparse
from .market_briefing_data import FLOW_MARKETS, INDICES, SESSIONS, number, kst

RED = '#d93025'
BLUE = '#1967d2'
MUTED = '#64748b'
LABELS = {'KOSPI': 'KOSPI 현물', 'KOSDAQ': 'KOSDAQ 현물', 'KOSPI200': 'KOSPI200 현물',
          'KOSPI200_FUTURES': 'KOSPI200 선물'}


def esc(value): return escape(str(value if value is not None else ''), quote=True)


def fmt(value, digits=2, signed=False):
    if value is None: return '미확보'
    value = number(value)
    return format(value, ('+' if signed else '') + ',.' + str(digits) + 'f')


def move(value, digits=2, suffix=''):
    if value is None: return '<span style="color:#64748b">미확보</span>'
    value = number(value)
    arrow, color = ('▲', RED) if value > 0 else ('▼', BLUE) if value < 0 else ('―', MUTED)
    return f'<span style="color:{color}">{arrow} {fmt(abs(value), digits)}{suffix}</span>'


def _format_source_time(stamp):
    """Format a valid HHMMSS source timestamp, or return '미제공' for missing/sentinel values."""
    if not isinstance(stamp, str) or not re.fullmatch(r'\d{6}', stamp):
        return '미제공'
    try:
        parsed = datetime.strptime(stamp, '%H%M%S')
    except ValueError:
        return '미제공'
    return parsed.strftime('%H:%M:%S') if parsed.strftime('%H%M%S') == stamp else '미제공'


def provenance(item):
    if not item: return '자료 미확보'
    stamp = _format_source_time(item.get('source_time'))
    queried = kst(item['queried_at']).strftime('%m/%d %H:%M:%S') if item.get('queried_at') else '미제공'
    return f'기준일 {esc(item.get("price_date") or item.get("source_date") or "미제공")} · 기준시각 {esc(stamp)}<br>조회 {queried} KST'


def interpretation(snapshot, previous=None):
    lines = []
    kospi = snapshot['flows'].get('KOSPI', {})
    kosdaq = snapshot['flows'].get('KOSDAQ', {})
    for label, who in [('외국인', 'foreign'), ('기관', 'institution')]:
        if all(row.get(who) is not None for row in (kospi, kosdaq)):
            direction = lambda v: '순매수' if number(v) > 0 else '순매도' if number(v) < 0 else '중립'
            lines.append(f'{label}은 KOSPI 현물 {direction(kospi[who])}, KOSDAQ 현물 {direction(kosdaq[who])}입니다.')
    future = snapshot['flows'].get('KOSPI200_FUTURES', {})
    if future.get('unit') == '계약' and future.get('foreign') is not None:
        lines.append('선물 외국인 ' + ('순매수' if number(future['foreign']) > 0 else '순매도' if number(future['foreign']) < 0 else '중립') + '입니다.')
    else:
        lines.append('선물 수급은 거래대금 단위·집계시각 검증이 끝나지 않아 방향 해석을 보류합니다.')
    if previous and previous.get('request_date') == snapshot['request_date'] and previous.get('session') == '0935':
        old = previous.get('flows', {}).get('KOSPI', {})
        if old.get('foreign') is not None and kospi.get('foreign') is not None:
            delta = number(kospi['foreign']) - number(old['foreign'])
            lines.append(f'장초반 조회 대비 KOSPI 외국인 누적 순매수 변화는 {fmt(delta, 0, True)}억원입니다(집계시각 미제공).')
    elif snapshot['session'] != '0935':
        lines.append('오늘 장초반 수급 기록이 없어 오전 대비 변화는 확인할 수 없습니다.')
    moves = [snapshot['quotes'].get(m[0], {}).get('change') for m in INDICES[:2]]
    if len(lines) < 5 and all(v is not None for v in moves):
        state = '양 시장 동반 상승' if all(number(v) > 0 for v in moves) else '양 시장 동반 하락' if all(number(v) < 0 for v in moves) else '양 시장 혼조'
        lines.append(f'현재 지수 상태는 {state}이며, 수급만으로 등락 원인을 단정하지 않습니다.')
    return lines[:5]


def render_market_briefing(snapshot, holdings, disclosures=None, previous=None):
    codes = [h['stock_code'] for h in holdings]
    if len(codes) != len(set(codes)): raise ValueError('Duplicate holding cards')
    quote_cells = []
    for market in [m[0] for m in INDICES] + ['KOSPI200_FUTURES']:
        q = snapshot['quotes'].get(market, {})
        name = market if market != 'KOSPI200_FUTURES' else 'KOSPI200 선물'
        contract = ('<br>' + esc(q['contract_name']) + ' · ' + esc(q['contract'])) if q.get('contract') else ''
        quote_cells.append(f'''<td width="50%" valign="top" style="padding:10px;border:1px solid #e2e8f0;width:50%;overflow-wrap:anywhere">
<div style="font-size:13px;font-weight:bold">{name}</div><div style="font-size:23px;font-weight:bold;margin:5px 0">{fmt(q.get('price'))}</div>
<div style="font-size:12px">{move(q.get('change'))} ({move(q.get('pct'), suffix='%')})</div>
<div style="font-size:10px;color:{MUTED};line-height:1.6;margin-top:6px">{'마감 확인' if q.get('final') else '마감 여부 미확정'}{contract}<br>{provenance(q)}</div></td>''')
    flow_rows = []
    for market in FLOW_MARKETS:
        f = snapshot['flows'].get(market, {})
        valid = f.get('unit') == ('계약' if market == 'KOSPI200_FUTURES' else '억원') and f.get('status') == 'AVAILABLE'
        cells = ''.join(f'<td align="right" style="padding:8px 3px;font-size:12px">{move(f.get(who) if valid else None, 0)}</td>' for who in ('foreign', 'institution', 'individual'))
        flow_rows.append(f'<tr><td style="font-size:11px;padding:8px 3px">{LABELS[market]} ({esc(f.get("unit") or "미확보")})</td>{cells}</tr>')
    sources = []
    for market in ('KOSPI', 'KOSDAQ', 'KOSPI200_FUTURES'):
        f = snapshot['flows'].get(market, {})
        sources.append(f'{LABELS[market]}: {esc(f.get("source", "미확보"))}<br>{provenance(f)}')
    disclosures = disclosures or []
    by_code = {}
    for d in disclosures:
        url = d.get('link', '')
        if urlparse(url).hostname != 'dart.fss.or.kr' or not d.get('rcept_no'):
            raise ValueError('Unverified disclosure provenance')
        by_code.setdefault(str(d['stock_code']), []).append(d)
    cards = []
    for h in holdings:
        code = h['stock_code']
        brief = ''.join(f'<div data-disclosure-id="{esc(d["rcept_no"])}" style="font-size:12px;margin-top:6px"><a href="{esc(d["link"])}" style="color:#1967d2">{esc(d.get("report_nm", "공시"))}</a></div>' for d in by_code.get(code, []))
        cards.append(f'''<div data-stock-code="{esc(code)}" style="padding:13px 0;border-bottom:1px solid #e2e8f0">
<div style="font-size:15px;font-weight:bold;overflow-wrap:anywhere">{esc(h['stock_name'])} <span style="font-size:11px;font-weight:normal;color:{MUTED}">{esc(code)}</span></div>
<div style="font-size:18px;margin-top:6px">{fmt(h['current_price'], 0)}원</div>
<div style="font-size:12px;margin-top:4px">전일 종가 대비 {move(h['daily_change'], 0, '원')} ({move(h['daily_change_pct'], suffix='%')})</div>
<div style="font-size:12px;margin-top:5px">계좌 평가손익 {move(h['pnl_amount'], 0, '원')} · {move(h['pnl_pct'], suffix='%')}</div>
<div style="font-size:10px;color:{MUTED};margin-top:4px">{esc(h['source'])} · {provenance(h)}</div>{brief}</div>''')
    unverified = False
    banner = '<div style="padding:10px;background:#fff3cd;color:#664d03;font-size:12px;margin-bottom:14px">검토용 미발송 초안 · 선물 수급 단위·자료 시각 검증 미완료</div>' if unverified else ''
    notes = '<br>'.join(sources)
    paragraphs = ''.join('<p style="margin:7px 0">' + esc(s) + '</p>' for s in interpretation(snapshot, previous))
    quote_html = ''.join('<tr>' + ''.join(quote_cells[i:i+2]) + '</tr>' for i in (0, 2))
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>시장 수급 브리핑</title></head>
<body style="margin:0;background:#f3f6fa;color:#17243b;font-family:Arial,'Malgun Gothic',sans-serif">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:12px 8px">
<table role="presentation" width="600" cellspacing="0" cellpadding="0" style="width:100%;max-width:600px;background:#fff"><tr><td style="padding:18px 14px" data-render-version="V2" data-report-kind="MARKET_BRIEFING" data-held-stock-codes="{esc(','.join(codes))}">
{banner}<h1 style="font-size:21px;margin:0 0 6px">{esc(SESSIONS[snapshot['session']][1])}</h1>
<div style="font-size:12px;color:{MUTED};margin-bottom:18px">요청 기준일 {esc(snapshot['request_date'])} · 조회 시작 {kst(snapshot['queried_at']):%H:%M:%S} KST</div>
<h2 style="font-size:16px;margin:18px 0 10px">시장 대시보드</h2><table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="table-layout:fixed;border-collapse:collapse">{quote_html}</table>
<h3 style="font-size:14px;margin:18px 0 6px">투자주체별 누적 순매수 <span style="font-size:11px;color:{MUTED}">(현물 억원 · 선물 계약)</span></h3>
<table width="100%" cellspacing="0" cellpadding="0" style="table-layout:fixed;border-collapse:collapse"><tr style="background:#f1f5f9;font-size:11px"><th width="31%" align="left">시장</th><th>외국인</th><th>기관</th><th>개인</th></tr>{''.join(flow_rows)}</table>
<div style="font-size:10px;color:{MUTED};line-height:1.7;margin-top:10px">KOSPI200 현물 수급은 별도 미확보. 선물 수급은 정규 선물 전월물 합계이며 최근월물 가격과 범위가 다릅니다.<br>{notes}<br>기준일·집계시각이 미제공된 값은 조회시각의 확정 수치로 간주하지 않습니다.</div>
<h2 style="font-size:16px;margin:23px 0 9px">시장 해석</h2><div style="font-size:13px;line-height:1.7">{paragraphs}</div>
<h2 style="font-size:16px;margin:23px 0 0">보유종목 한눈에 보기 ({len(holdings)}종목)</h2>{''.join(cards)}
<p style="font-size:10px;color:{MUTED};line-height:1.7">계좌 평가손익은 키움 잔고의 수수료·세금 반영 필드이며, 전일 대비 등락과 구분합니다. 거래정지 종목 등의 최근 가격 기준일은 별도 확인이 필요합니다.</p>
</td></tr></table></td></tr></table></body></html>'''
