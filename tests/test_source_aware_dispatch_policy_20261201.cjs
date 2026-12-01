'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const sourcePath = path.join(__dirname, '../apps_script/paper_game/UnifiedWatchlists30.js');
const source = fs.readFileSync(sourcePath, 'utf8');

const Utilities = {
  formatDate(date, zone, pattern) {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Seoul',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hourCycle: 'h23',
    }).formatToParts(new Date(date));
    const values = Object.fromEntries(parts.map(part => [part.type, part.value]));
    if (pattern === 'yyyy-MM-dd') {
      return `${values.year}-${values.month}-${values.day}`;
    }
    if (pattern === 'yyyy-MM-dd HH:mm:ss') {
      return `${values.year}-${values.month}-${values.day} ${values.hour}:${values.minute}:${values.second}`;
    }
    if (pattern === 'HH:mm') {
      return `${values.hour}:${values.minute}`;
    }
    return '';
  },
};

const context = vm.createContext({
  Utilities,
  Date,
  Math,
  JSON,
  Number,
  String,
  Array,
  Set,
  Object,
  isFinite,
  console,
});
vm.runInContext(source, context, { filename: sourcePath });

const now = new Date('2026-12-01T10:03:00+09:00');
const slot = Math.floor(now.getTime() / 300000);
const eventKeys = [
  'BUY_SETUP',
  'BUY_CONFIRMED',
  'DOWN_EARLY',
  'DOWN_CONFIRMED',
  'SELL_PREP_WARNING',
  'STOP_BREACH',
  'OBV15_WARNING',
  'MARKET_CRASH',
  'MARKET_WEAK_EARLY',
];

function eventStage(key) {
  if (key === 'BUY_SETUP' || key === 'BUY_CONFIRMED' ||
      key === 'DOWN_EARLY' || key === 'DOWN_CONFIRMED') {
    return key;
  }
  return 'RISK';
}

function makePlan(item, key) {
  const stage = eventStage(key);
  const bullish = key === 'BUY_SETUP' || key === 'BUY_CONFIRMED';
  const event = { key, stage, level: 1 };
  const result = {
    ok: true,
    session: 'KRX_SESSION',
    live_price_source: 'KIWOOM_KA10001',
    live_price: 10000,
    live_change_pct: bullish ? 0.01 : -0.01,
    stage,
    send_allowed: true,
    events: [event],
    reasons: [],
    technical: {
      basis: 'COMPLETED_DAILY',
      as_of: '2026-11-30 15:30:00',
      regime: bullish ? 'BULL_CONFIRMED' : 'BEAR_CONFIRMED',
      stage,
      vwap9: 9000,
    },
    daily_obv_wma9_gate: {
      session_date: '2026-12-01',
      expected_as_of: '2026-11-30 15:30:00',
      as_of: '2026-11-30 15:30:00',
      valid: true,
      obv: 200,
      wma9: 100,
      qualified: true,
    },
    m30: { available: false },
  };
  const old = {
    day: '2026-12-01',
    sent: {},
    count: 1,
    stage,
    slot: slot - 1,
  };
  return context.umPlan_M30(item, result, old, now, now);
}

const matrix = [
  {
    name: '실제 보유종목',
    item: { ticker: '000490', name: '대동', sources: ['HELD'] },
    allowed: new Set(eventKeys),
  },
  {
    name: '비보유 유튜브 일반종목',
    item: { ticker: '005930', name: '삼성전자', sources: ['YOUTUBE'] },
    allowed: new Set(['BUY_SETUP', 'BUY_CONFIRMED']),
  },
  {
    name: '비보유 일반 섹터 ETF',
    item: { ticker: '157490', name: 'TIGER 소프트웨어', sources: ['ETF'] },
    allowed: new Set(['BUY_SETUP', 'BUY_CONFIRMED']),
  },
  {
    name: '시장 대표 KOSPI ETF',
    item: { ticker: '069500', name: 'KODEX 200', sources: ['ETF'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'DOWN_EARLY', 'DOWN_CONFIRMED',
      'SELL_PREP_WARNING', 'OBV15_WARNING', 'MARKET_CRASH', 'MARKET_WEAK_EARLY',
    ]),
  },
  {
    name: '시장 대표 KOSDAQ ETF',
    item: { ticker: '229200', name: 'KODEX 코스닥150', sources: ['ETF'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'DOWN_EARLY', 'DOWN_CONFIRMED',
      'SELL_PREP_WARNING', 'OBV15_WARNING',
    ]),
  },
  {
    name: '시장 대표 인버스 ETF',
    item: { ticker: '114800', name: 'KODEX 인버스', sources: ['ETF'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'DOWN_EARLY', 'DOWN_CONFIRMED',
      'SELL_PREP_WARNING', 'OBV15_WARNING',
    ]),
  },
  {
    name: 'ETF이면서 실제 보유종목',
    item: { ticker: '490590', name: 'RISE 미국AI밸류체인', sources: ['ETF', 'HELD'] },
    allowed: new Set(eventKeys),
  },
];

let checks = 0;
for (const group of matrix) {
  for (const key of eventKeys) {
    const plan = makePlan(group.item, key);
    const actual = plan.events.some(event => event.key === key);
    const expected = group.allowed.has(key);
    assert.equal(
      actual,
      expected,
      `${group.name}: ${key}, expected=${expected}, actual=${actual}, emitted=${plan.events.map(event => event.key).join(',')}`
    );
    checks += 1;
  }
}

console.log(`PASS_COUNT ${checks} GROUPS ${matrix.length} EVENTS ${eventKeys.length}`);
