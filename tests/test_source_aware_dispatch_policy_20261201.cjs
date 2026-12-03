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

const now = new Date('2026-12-01T10:33:00+09:00');
const slot = Math.floor(now.getTime() / 300000);
const eventKeys = [
  'BUY_SETUP',
  'BUY_CONFIRMED',
  'VWAP30_BULL_STACK_EARLY',
  'DAILY_DUAL_VWAP_BREAKOUT',
  'DOWN_EARLY',
  'DOWN_CONFIRMED',
  'ATR_DOWN_1_0',
  'SELL_PREP_WARNING',
  'OBV15_WARNING',
  'STOP_BREACH',
  'MARKET_CRASH',
  'MARKET_WEAK_EARLY',
];

function eventStage(key) {
  if (key === 'BUY_SETUP' || key === 'BUY_CONFIRMED' ||
      key === 'DOWN_EARLY' || key === 'DOWN_CONFIRMED') {
    return key;
  }
  if (key === 'ATR_DOWN_1_0' || key === 'MARKET_WEAK_EARLY') {
    return 'DOWN_EARLY';
  }
  return 'RISK';
}

function makePlan(item, key, overrides = {}) {
  if (key === 'VWAP30_BULL_STACK_EARLY') {
    const livePrice = overrides.livePrice || 10500;
    const result = {
      ok: true,
      session: 'KRX_SESSION',
      live_price_source: 'KIWOOM_KA10001',
      live_price: livePrice,
      live_change_pct: 0.02,
      stage: 'WATCH',
      send_allowed: false,
      events: [],
      reasons: [],
      technical: {
        basis: 'COMPLETED_DAILY',
        as_of: '2026-11-30 15:30:00',
        regime: 'EARLY_IMPROVEMENT',
        stage: 'WATCH',
        vwap9: 9800,
        vwap26: 9700,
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
      m30: {
        available: true,
        gold: true,
        vwap9: 10200,
        vwap26: 10000,
        vwap9_dir: 'RISING',
        vwap9_slope: 0.01,
        completed_bar: '2026-12-01 10:30:00',
        source: 'KIWOOM_15M_BAR_START',
        watermark: 'w2',
      },
    };
    const old = {
      day: '2026-12-01',
      sent: {},
      count: 1,
      stage: 'WATCH',
      slot: slot - 1,
      vwap30StackValid: true,
      vwap30Stacked: false,
      vwap30Source: 'KIWOOM_15M_BAR_START',
      vwap30Bar: '2026-12-01 10:00:00',
      vwap30Price: 9900,
      vwap30Vwap9: 10100,
      vwap30Vwap26: 10000,
      vwap30Watermark: 'w1',
    };
    return context.umPlan_M30(item, result, old, now, now);
  }

  if (key === 'DAILY_DUAL_VWAP_BREAKOUT') {
    const livePrice = overrides.livePrice || 10500;
    const result = {
      ok: true,
      session: 'KRX_SESSION',
      live_price_source: 'KIWOOM_KA10001',
      live_price: livePrice,
      live_change_pct: 0.02,
      stage: 'BUY_SETUP',
      send_allowed: true,
      events: [{ key: 'BUY_SETUP', stage: 'BUY_SETUP', level: 1 }],
      reasons: [],
      technical: {
        basis: 'COMPLETED_DAILY',
        as_of: '2026-11-30 15:30:00',
        regime: 'EARLY_IMPROVEMENT',
        stage: 'BUY_SETUP',
        vwap9: 10000,
        vwap26: 10200,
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
      m30: {
        available: true,
        gold: true,
        vwap9: 10300,
        vwap26: 10100,
        vwap9_dir: 'RISING',
        vwap9_slope: 0.01,
        completed_bar: '2026-12-01 10:30:00',
        source: 'KIWOOM_15M_BAR_START',
        watermark: 'w2',
      },
      daily_dual_vwap: {
        observed_at: '2026-12-01T10:33:00+09:00',
        eligible: true,
      },
    };
    const old = {
      day: '2026-12-01',
      sent: {},
      count: 1,
      stage: 'BUY_SETUP',
      slot: slot - 1,
      dailyDualVwap: {
        asOf: '2026-11-30 15:30:00',
        vwap9: 10000,
        vwap26: 10200,
        price: 10100,
        observedAt: '2026-12-01T10:28:00+09:00',
        pending: false,
      },
    };
    return context.umPlan_M30(item, result, old, now, now);
  }

  const stage = eventStage(key);
  const bullish = key === 'BUY_SETUP' || key === 'BUY_CONFIRMED';
  const event = { key, stage, level: key === 'MARKET_CRASH' ? 3 : 1 };
  const result = {
    ok: true,
    session: 'KRX_SESSION',
    live_price_source: 'KIWOOM_KA10001',
    live_price: overrides.livePrice || 10000,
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
    count: overrides.count !== undefined ? overrides.count : 1,
    stage,
    slot: overrides.slot !== undefined ? overrides.slot : slot - 1,
  };
  return context.umPlan_M30(item, result, old, now, now);
}

function eventMatched(plan, key) {
  if (key === 'DAILY_DUAL_VWAP_BREAKOUT') {
    return plan.events.some(event => event.dualVwapBreakout === true || event.key === key);
  }
  return plan.events.some(event => event.key === key);
}

const matrix = [
  {
    name: '실제 보유종목 (HELD)',
    item: { ticker: '000490', name: '대동', sources: ['HELD'], stop_price: 8000 },
    allowed: new Set(eventKeys),
  },
  {
    name: 'ETF+HELD 중복 (HELD 우선)',
    item: { ticker: '490590', name: 'RISE 미국AI밸류체인', sources: ['ETF', 'HELD'], stop_price: 8000 },
    allowed: new Set(eventKeys),
  },
  {
    name: 'HELD+YOUTUBE 중복 (HELD 우선)',
    item: { ticker: '006360', name: 'GS건설', sources: ['HELD', 'YOUTUBE'], stop_price: 8000 },
    allowed: new Set(eventKeys),
  },
  {
    name: '우선 지수 ETF KOSPI (069500)',
    item: { ticker: '069500', name: 'KODEX 200', sources: ['ETF'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'VWAP30_BULL_STACK_EARLY', 'DAILY_DUAL_VWAP_BREAKOUT',
      'DOWN_EARLY', 'DOWN_CONFIRMED', 'ATR_DOWN_1_0',
      'SELL_PREP_WARNING', 'OBV15_WARNING', 'MARKET_CRASH', 'MARKET_WEAK_EARLY',
    ]),
  },
  {
    name: '우선 지수 ETF KOSDAQ (229200)',
    item: { ticker: '229200', name: 'KODEX 코스닥150', sources: ['ETF'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'VWAP30_BULL_STACK_EARLY', 'DAILY_DUAL_VWAP_BREAKOUT',
      'DOWN_EARLY', 'DOWN_CONFIRMED', 'ATR_DOWN_1_0',
      'SELL_PREP_WARNING', 'OBV15_WARNING',
    ]),
  },
  {
    name: '우선 지수 ETF 인버스 (114800)',
    item: { ticker: '114800', name: 'KODEX 인버스', sources: ['ETF'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'VWAP30_BULL_STACK_EARLY', 'DAILY_DUAL_VWAP_BREAKOUT',
      'DOWN_EARLY', 'DOWN_CONFIRMED', 'ATR_DOWN_1_0',
      'SELL_PREP_WARNING', 'OBV15_WARNING',
    ]),
  },
  {
    name: '우선 지수 ETF 코스닥인버스 (251340)',
    item: { ticker: '251340', name: 'KODEX 코스닥150선물인버스', sources: ['ETF'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'VWAP30_BULL_STACK_EARLY', 'DAILY_DUAL_VWAP_BREAKOUT',
      'DOWN_EARLY', 'DOWN_CONFIRMED', 'ATR_DOWN_1_0',
      'SELL_PREP_WARNING', 'OBV15_WARNING',
    ]),
  },
  {
    name: '기타 미보유 일반 섹터 ETF (157490)',
    item: { ticker: '157490', name: 'TIGER 소프트웨어', sources: ['ETF'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'VWAP30_BULL_STACK_EARLY', 'DAILY_DUAL_VWAP_BREAKOUT',
    ]),
  },
  {
    name: '일반 미보유 YOUTUBE (005930)',
    item: { ticker: '005930', name: '삼성전자', sources: ['YOUTUBE'] },
    allowed: new Set([
      'BUY_SETUP', 'BUY_CONFIRMED', 'VWAP30_BULL_STACK_EARLY', 'DAILY_DUAL_VWAP_BREAKOUT',
    ]),
  },
];

let checks = 0;
for (const group of matrix) {
  for (const key of eventKeys) {
    const plan = makePlan(group.item, key);
    const actual = eventMatched(plan, key);
    const expected = group.allowed.has(key);
    assert.equal(
      actual,
      expected,
      `${group.name}: ${key}, expected=${expected}, actual=${actual}, emitted=${plan.events.map(event => event.key).join(',')}`
    );
    checks += 1;
  }
}

// 25 non-held non-priority active ETFs from ETF_WATCHLIST (31 total - 4 priority - 2 held)
const otherNonHeldEtfs = [
  '091160', '305720', '244580', '138540', '466920',
  '449450', '487240', '434730', '161510', '445290',
  '157490', '360750', '381170', '381180', '487230',
  '476070', '453870', '195920', '411060', '458730',
  '357870', '371160', '261220', '329200', '476550',
];
const etf25Events = [
  'BUY_SETUP', 'BUY_CONFIRMED',
  'DOWN_EARLY', 'DOWN_CONFIRMED', 'ATR_DOWN_1_0',
  'SELL_PREP_WARNING', 'OBV15_WARNING', 'STOP_BREACH', 'MARKET_CRASH', 'MARKET_WEAK_EARLY',
];
const etf25Allowed = new Set(['BUY_SETUP', 'BUY_CONFIRMED']);
let otherEtfChecks = 0;
for (const ticker of otherNonHeldEtfs) {
  const item = { ticker, name: `ETF_${ticker}`, sources: ['ETF'] };
  for (const key of etf25Events) {
    const plan = makePlan(item, key);
    const actual = eventMatched(plan, key);
    const expected = etf25Allowed.has(key);
    assert.equal(
      actual,
      expected,
      `기타 미보유 ETF ${ticker}: ${key}, expected=${expected}, actual=${actual}`
    );
    otherEtfChecks += 1;
  }
}

// Priority 4 ETFs: urgent ATR_DOWN_1_0 on count=1 (slot discontinuous), and STOP_BREACH blocked even with stop_price
let extraChecks = 0;
for (const ticker of ['069500', '229200', '114800', '251340']) {
  const firstObsPlan = makePlan({ ticker, name: ticker, sources: ['ETF'] }, 'ATR_DOWN_1_0', { count: 0, slot: slot - 10 });
  assert.equal(eventMatched(firstObsPlan, 'ATR_DOWN_1_0'), true, `${ticker} urgent ATR_DOWN_1_0 on first obs`);
  extraChecks += 1;

  const stopInjectedPlan = makePlan({ ticker, name: ticker, sources: ['ETF'], stop_price: 15000 }, 'STOP_BREACH');
  assert.equal(eventMatched(stopInjectedPlan, 'STOP_BREACH'), false, `${ticker} STOP_BREACH must stay blocked`);
  extraChecks += 1;
}

// Held stock with unnotified stop breach suppresses bullish early/dual-vwap unsafe alerts
const unsafeHeldItem = { ticker: '490590', name: 'RISE 미국AI밸류체인', sources: ['ETF', 'HELD'], stop_price: 14340 };
const unsafeEarly = makePlan(unsafeHeldItem, 'VWAP30_BULL_STACK_EARLY', { livePrice: 10500 });
assert.equal(eventMatched(unsafeEarly, 'VWAP30_BULL_STACK_EARLY'), false, 'HELD unsafe must block VWAP30_BULL_STACK_EARLY');
extraChecks += 1;

const unsafeDual = makePlan(unsafeHeldItem, 'DAILY_DUAL_VWAP_BREAKOUT', { livePrice: 10500 });
assert.equal(eventMatched(unsafeDual, 'DAILY_DUAL_VWAP_BREAKOUT'), false, 'HELD unsafe must block DAILY_DUAL_VWAP_BREAKOUT');
extraChecks += 1;

const totalChecks = checks + otherEtfChecks + extraChecks;
console.log(
  `PASS_COUNT ${checks} GROUPS ${matrix.length} EVENTS ${eventKeys.length} OTHER_ETF_25_CHECKS ${otherEtfChecks} EXTRA_CHECKS ${extraChecks} TOTAL_CHECKS ${totalChecks}`
);
