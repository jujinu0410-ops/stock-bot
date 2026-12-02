'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(
  path.join(__dirname, '../apps_script/paper_game/UnifiedWatchlists30.js'),
  'utf8'
);

function makeSheet(name, initialRows = []) {
  const rows = initialRows.map(r => r.slice());
  return {
    _name: name,
    _rows: rows,
    getName: () => name,
    getLastRow: () => rows.length,
    getRange(r, c, numRows = 1, numCols = 1) {
      if (typeof r === 'string') {
        const m = r.match(/^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$/);
        const colNum = s => s.split('').reduce((a, ch) => a * 26 + ch.charCodeAt(0) - 64, 0);
        const r1 = Number(m[2]), c1 = colNum(m[1]);
        const r2 = m[4] ? Number(m[4]) : r1, c2 = m[3] ? colNum(m[3]) : c1;
        r = r1; c = c1; numRows = r2 - r1 + 1; numCols = c2 - c1 + 1;
      }
      return {
        getValue() {
          const row = rows[r - 1] || [];
          return row[c - 1] ?? '';
        },
        getValues() {
          const out = [];
          for (let i = 0; i < numRows; i++) {
            const row = rows[r - 1 + i] || [];
            const slice = [];
            for (let j = 0; j < numCols; j++) slice.push(row[c - 1 + j] ?? '');
            out.push(slice);
          }
          return out;
        },
        getDisplayValues() {
          return this.getValues().map(row => row.map(v => String(v ?? '')));
        },
        setValues(vals) {
          for (let i = 0; i < vals.length; i++) {
            const rr = r - 1 + i;
            while (rows.length <= rr) rows.push([]);
            for (let j = 0; j < vals[i].length; j++) rows[rr][c - 1 + j] = vals[i][j];
          }
        },
        setValue(val) { this.setValues([[val]]); },
        clearContent() {
          for (let i = 0; i < numRows; i++) {
            const rr = r - 1 + i;
            if (!rows[rr]) continue;
            for (let j = 0; j < numCols; j++) rows[rr][c - 1 + j] = '';
          }
        },
        setNumberFormat() {},
      };
    },
    appendRow(arr) { rows.push(arr.slice()); },
    setFrozenRows() {},
    hideSheet() {},
    deleteRows(start, count) { rows.splice(start - 1, count); },
  };
}

function buildSandbox(fetchHandler, fetchAllOverride) {
  const propsStore = {
    SIGNAL_API_URL: 'https://signal.example.test',
    SIGNAL_API_TOKEN: 'dummy-token',
  };
  const mails = [];
  const sheets = {
    UNIFIED_CONTROL: makeSheet('UNIFIED_CONTROL', [
      ['통합감시 운영 제어', '값'],
      ['MODE', 'ACTIVE'],
    ]),
    MONITOR_CONFIG: makeSheet('MONITOR_CONFIG', [
      ['Code', 'Mkt', 'Name', 'Qty', 'Avg', 'Cur', 'Stop', 'Status', 'X', 'Use'],
      ['000490', 'KOSPI', '대동', 10, 10000, 9500, 9000, 'OPEN', '', 'Y'],
    ]),
    ETF_WATCHLIST: makeSheet('ETF_WATCHLIST', [
      ['Use', 'Type', 'Sector', 'Code', 'Name'],
      ['Y', '국내', '코스피', '069500', 'KODEX 200'],
      ['Y', '국내', '코스피', '114800', 'KODEX 인버스'],
    ]),
    CANDIDATES: makeSheet('CANDIDATES', [
      ['Use', 'Name', 'Mkt', 'Code', 'X', 'Y', 'Expiry'],
      ['Y', 'DB손해보험', 'KOSPI', '005830', '', '', '2026-12-31'],
    ]),
    UNIFIED_STATE: makeSheet('UNIFIED_STATE', [
      ['Ticker', 'StateJson', 'UpdatedAt'],
    ]),
    UNIFIED_DECISIONS: makeSheet('UNIFIED_DECISIONS', [
      ['Timestamp', 'Ticker', 'Sources', 'Stage', 'SendAllowed', 'Price', 'Reasons', 'Engine', 'EventKeys'],
    ]),
    ALERT_LOG: makeSheet('ALERT_LOG', [
      ['Time', 'Ticker', 'Name', 'Event', 'Stage', 'Price', 'Pct', 'Stop', 'X', 'Y', 'Meta'],
    ]),
    ETF_DATA: makeSheet('ETF_DATA', [
      ['Code', 'Name'],
    ]),
  };
  const book = {
    getSheetByName: name => sheets[name] || null,
    insertSheet: name => (sheets[name] = makeSheet(name)),
  };

  const sandbox = {
    Date, Math, Number, JSON, Set, Map, String, Array, Object, Error, console, Logger: { log() {} },
    Utilities: {
      sleep() {},
      formatDate(date, zone, pattern) {
        const stamp = new Date(date.getTime() + 9 * 3600000).toISOString();
        if (pattern === 'HH:mm') return stamp.slice(11, 16);
        return pattern === 'yyyy-MM-dd' ? stamp.slice(0, 10) : stamp.slice(0, 19).replace('T', ' ');
      },
    },
    LockService: { getScriptLock: () => ({ tryLock: () => true, releaseLock() {} }) },
    PropertiesService: {
      getScriptProperties: () => ({
        getProperty: k => (k in propsStore ? propsStore[k] : null),
        setProperty: (k, v) => { propsStore[k] = String(v); },
        deleteProperty: k => { delete propsStore[k]; },
      }),
    },
    SpreadsheetApp: { openById: () => book },
    MailApp: { sendEmail: msg => mails.push(msg) },
    UrlFetchApp: {
      fetchAll: fetchAllOverride ? fetchAllOverride : reqs => reqs.map(r => fetchHandler(r)),
      fetch: req => fetchHandler(req),
    },
    hmIsMarketWindow_: () => true,
    hmAlertRecipient_: () => 'test@example.com',
    m30Book_: () => {},
    m30SafeMaintenance_: () => {},
  };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox, { filename: 'UnifiedWatchlists30.js' });
  return { sandbox, propsStore, mails, sheets };
}

function okResult(ticker) {
  return {
    ok: true,
    engine_version: 'three-lists-v3-m30',
    stage: 'WATCH',
    send_allowed: false,
    events: [],
    jev_gate: { status: 'JEV_GATE_DISABLED', decision: 'NOT_EVALUATED' },
    reasons: [],
    live_price: 10000,
    live_change_pct: 0.01,
    live_price_source: 'KIWOOM_KA10001',
    technical: { basis: 'COMPLETED_DAILY', as_of: '2026-11-27 15:30:00', vwap9: 9500, regime: 'NEUTRAL', stage: 'WATCH' },
    daily_obv_wma9_gate: { session_date: '2026-11-30', as_of: '2026-11-27 15:30:00', expected_as_of: '2026-11-27 15:30:00', valid: true, qualified: true, obv: 100, wma9: 90 },
    m30: {},
    ticker,
  };
}

// 1. Non-retryable HTTP 500 (INTERNAL_NameError) is NOT retried in same slot,
//    does NOT pollute scan.retry, and includes diagnostic summary in alert email.
{
  const callsByTicker = {};
  const { sandbox, propsStore, mails } = buildSandbox(req => {
    const body = JSON.parse(req.payload);
    const results = body.items.map(it => {
      callsByTicker[it.ticker] = (callsByTicker[it.ticker] || 0) + 1;
      if (it.ticker === '000490') {
        return { ticker: it.ticker, status: 500, error: 'INTERNAL_NameError', retryable: false };
      }
      return { ticker: it.ticker, status: 200, result: okResult(it.ticker) };
    });
    return {
      getResponseCode: () => 200,
      getContentText: () => JSON.stringify({ ok: true, engine_version: 'three-lists-v3-m30', results }),
    };
  });

  const res = sandbox.umTick5mM30(new Date('2026-11-30T10:05:00+09:00'));
  assert.equal(res.status, 'PARTIAL');
  assert.equal(res.errors, 1);
  assert.equal(callsByTicker['000490'], 1, 'non-retryable 500 must NOT be retried in same slot');
  const checkpoint = JSON.parse(propsStore.UM2_P0_SCAN_ACTIVE);
  assert.equal(checkpoint.retry.length, 0, 'non-retryable 500 must NOT flood scan.retry queue');
  assert.equal(mails.length, 1);
  assert.ok(mails[0].body.includes('API 확인 실패 1개 종목'));
  assert.ok(mails[0].body.includes('INTERNAL_NameError:1'));
  assert.ok(mails[0].body.includes('000490'));
}

// 2. Transient HTTP 503 (retryable: true) IS retried once in same slot and recovers cleanly.
{
  const callsByTicker = {};
  const { sandbox, propsStore, mails } = buildSandbox(req => {
    const body = JSON.parse(req.payload);
    const results = body.items.map(it => {
      callsByTicker[it.ticker] = (callsByTicker[it.ticker] || 0) + 1;
      if (it.ticker === '114800' && callsByTicker[it.ticker] === 1) {
        return { ticker: it.ticker, status: 503, error: 'TIMEOUT', retryable: true };
      }
      return { ticker: it.ticker, status: 200, result: okResult(it.ticker) };
    });
    return {
      getResponseCode: () => 200,
      getContentText: () => JSON.stringify({ ok: true, engine_version: 'three-lists-v3-m30', results }),
    };
  });

  const res = sandbox.umTick5mM30(new Date('2026-11-30T10:10:00+09:00'));
  assert.equal(res.status, 'OK');
  assert.equal(res.errors, 0);
  assert.equal(callsByTicker['114800'], 2, 'retryable 503 should recover on same-slot 1x retry');
  const checkpoint = JSON.parse(propsStore.UM2_P0_SCAN_ACTIVE);
  assert.equal(checkpoint.retry.length, 0);
  assert.equal(mails.length, 0);
}

// 3. HTTP 429 (both item-level and batch-level) IS retryable: recovers once and
//    queues persistent 429 into scan.retry with summarized error mail.
{
  const itemCalls = {};
  const { sandbox, propsStore, mails } = buildSandbox(req => {
    const body = JSON.parse(req.payload);
    const results = body.items.map(it => {
      itemCalls[it.ticker] = (itemCalls[it.ticker] || 0) + 1;
      if (it.ticker === '069500' && itemCalls[it.ticker] === 1) {
        return { ticker: it.ticker, status: 429, error: 'RATE_LIMITED', retryable: true };
      }
      return { ticker: it.ticker, status: 200, result: okResult(it.ticker) };
    });
    return {
      getResponseCode: () => 200,
      getContentText: () => JSON.stringify({ ok: true, engine_version: 'three-lists-v3-m30', results }),
    };
  });

  const res = sandbox.umTick5mM30(new Date('2026-11-30T10:15:00+09:00'));
  assert.equal(res.status, 'OK');
  assert.equal(res.errors, 0);
  assert.equal(itemCalls['069500'], 2, 'item-level 429 must be retried in same slot');
  assert.equal(mails.length, 0);
  assert.equal(JSON.parse(propsStore.UM2_P0_SCAN_ACTIVE).retry.length, 0);
}
{
  let batchAttempts = 0;
  const { sandbox, propsStore, mails } = buildSandbox(() => {
    batchAttempts += 1;
    return {
      getResponseCode: () => 429,
      getContentText: () => 'Too Many Requests',
    };
  });

  const res = sandbox.umTick5mM30(new Date('2026-11-30T10:20:00+09:00'));
  assert.equal(res.status, 'PARTIAL');
  assert.ok(batchAttempts > 1, 'batch-level 429 must be retried');
  const checkpoint = JSON.parse(propsStore.UM2_P0_SCAN_ACTIVE);
  assert.ok(checkpoint.retry.length > 0, 'persistent 429 must enqueue retry tickers');
  assert.equal(mails.length, 1);
  assert.ok(mails[0].body.includes('BATCH_HTTP_429'));
}

// 4. Preserved live Dual VWAP / Six-Signal symbols & trigger entrypoints coexist
//    with PR #13 diagnostics helper.
{
  const { sandbox } = buildSandbox(() => ({
    getResponseCode: () => 200,
    getContentText: () => JSON.stringify({ ok: true, engine_version: 'three-lists-v3-m30', results: [] }),
  }));
  for (const fn of [
    'umPlanDualVwap_M30', 'umDualVwapTitle_M30', 'umSixSignalVisual_M30',
    'umErrorSummary_M30', 'umDailyObvWma9Gate_M30', 'umStopNotified_M30',
    'umTrackBreakeven_M30', 'umTick5mM30',
  ]) {
    assert.equal(typeof sandbox[fn], 'function', `${fn} must exist on live sandbox`);
  }
  assert.equal(vm.runInContext('UM30_DUAL_VWAP_KEY', sandbox), 'DAILY_DUAL_VWAP_BREAKOUT');
  const summary = sandbox.umErrorSummary_M30([
    [new Date(), '000490', 'HELD', 'ERROR', false, '', 'INTERNAL_NameError'],
    [new Date(), '069500', 'ETF', 'ERROR', false, '', 'BATCH_HTTP_429'],
    [new Date(), '114800', 'ETF', 'ERROR', false, '', 'BATCH_HTTP_429'],
  ]);
  assert.ok(summary.includes('BATCH_HTTP_429:2'));
  assert.ok(summary.includes('INTERNAL_NameError:1'));
  assert.ok(summary.includes('000490'));
}

// 5. Batch-level HTTP 500 (fetchAll path): executed ONCE only (zero transport
//    retry, zero same-slot P0-5 retry), never queued into scan.retry, and
//    diagnostics/mail are emitted cleanly.
{
  let fetchAllCalls = 0;
  let fetchCalls = 0;
  const { sandbox, propsStore, mails, sheets } = buildSandbox(
    () => {
      fetchCalls += 1;
      return { getResponseCode: () => 500, getContentText: () => 'Internal Server Error' };
    },
    reqs => reqs.map(() => {
      fetchAllCalls += 1;
      return { getResponseCode: () => 500, getContentText: () => 'Internal Server Error' };
    })
  );

  const res = sandbox.umTick5mM30(new Date('2026-11-30T10:25:00+09:00'));
  assert.equal(fetchAllCalls, 1, 'batch HTTP 500 must make exactly 1 fetchAll HTTP call');
  assert.equal(fetchCalls, 0, 'batch HTTP 500 must NOT trigger transport or same-slot UrlFetchApp.fetch retries');
  assert.equal(res.status, 'PARTIAL');
  assert.ok(res.errors >= 3, 'all slot work items in batch must fail once');
  const checkpoint = JSON.parse(propsStore.UM2_P0_SCAN_ACTIVE);
  assert.equal(checkpoint.retry.length, 0, 'batch HTTP 500 must NOT enqueue next-slot scan.retry');
  assert.equal(mails.length, 1);
  assert.ok(mails[0].body.includes(`API 확인 실패 ${res.errors}개 종목`));
  assert.ok(mails[0].body.includes(`BATCH_HTTP_500:${res.errors}`));
  assert.ok(mails[0].body.includes('000490'));
  const errRows = sheets.UNIFIED_DECISIONS._rows.filter(r => r[3] === 'ERROR');
  assert.equal(errRows.length, res.errors);
  assert.ok(errRows.every(r => r[6] === 'BATCH_HTTP_500'));
}

// 6. Batch-level HTTP 500 on individual UrlFetchApp.fetch fallback path:
//    when fetchAll throws and fallback UrlFetchApp.fetch returns HTTP 500, it
//    still makes only 1 HTTP fallback call and never populates scan.retry.
{
  let fetchAllThrows = 0;
  let fetchCalls = 0;
  const { sandbox, propsStore, mails } = buildSandbox(
    () => {
      fetchCalls += 1;
      return { getResponseCode: () => 500, getContentText: () => 'Internal Server Error' };
    },
    () => {
      fetchAllThrows += 1;
      throw new Error('transient fetchAll transport failure');
    }
  );

  const res = sandbox.umTick5mM30(new Date('2026-11-30T10:30:00+09:00'));
  assert.equal(fetchAllThrows, 1);
  assert.equal(fetchCalls, 1, 'individual fetch fallback returning HTTP 500 must NOT be retried');
  assert.equal(res.status, 'PARTIAL');
  assert.ok(res.errors >= 3);
  assert.equal(JSON.parse(propsStore.UM2_P0_SCAN_ACTIVE).retry.length, 0);
  assert.equal(mails.length, 1);
  assert.ok(mails[0].body.includes(`BATCH_HTTP_500:${res.errors}`));
}

// 7. Batch-level HTTP 503 MUST retain existing transport/slot retry & queue policy:
//    transient batch 503 recovers cleanly; persistent batch 503 enqueues scan.retry.
{
  let fetchAllCalls = 0;
  let fetchCalls = 0;
  const { sandbox, propsStore, mails } = buildSandbox(
    req => {
      fetchCalls += 1;
      const body = JSON.parse(req.payload);
      return {
        getResponseCode: () => 200,
        getContentText: () => JSON.stringify({
          ok: true,
          engine_version: 'three-lists-v3-m30',
          results: body.items.map(it => ({ ticker: it.ticker, status: 200, result: okResult(it.ticker) })),
        }),
      };
    },
    reqs => reqs.map(() => {
      fetchAllCalls += 1;
      return { getResponseCode: () => 503, getContentText: () => 'Service Unavailable' };
    })
  );

  const res = sandbox.umTick5mM30(new Date('2026-11-30T10:35:00+09:00'));
  assert.equal(fetchAllCalls, 1);
  assert.equal(fetchCalls, 1, 'batch HTTP 503 must trigger transport retry via UrlFetchApp.fetch');
  assert.equal(res.status, 'OK');
  assert.equal(res.errors, 0);
  assert.equal(JSON.parse(propsStore.UM2_P0_SCAN_ACTIVE).retry.length, 0);
  assert.equal(mails.length, 0);
}
{
  let totalCalls = 0;
  const { sandbox, propsStore, mails } = buildSandbox(
    () => {
      totalCalls += 1;
      return { getResponseCode: () => 503, getContentText: () => 'Service Unavailable' };
    },
    reqs => reqs.map(() => {
      totalCalls += 1;
      return { getResponseCode: () => 503, getContentText: () => 'Service Unavailable' };
    })
  );

  const res = sandbox.umTick5mM30(new Date('2026-11-30T10:40:00+09:00'));
  assert.equal(res.status, 'PARTIAL');
  assert.ok(totalCalls > 1, 'persistent batch HTTP 503 must be retried');
  const checkpoint = JSON.parse(propsStore.UM2_P0_SCAN_ACTIVE);
  assert.ok(checkpoint.retry.length > 0, 'persistent batch HTTP 503 must enqueue next-slot scan.retry');
  assert.equal(mails.length, 1);
  assert.ok(mails[0].body.includes(`BATCH_HTTP_503:${res.errors}`));
}

console.log('PASS: Apps Script blocks batch/fallback/item HTTP 500 retries, preserves 429/503 retries, and keeps live visuals.');
