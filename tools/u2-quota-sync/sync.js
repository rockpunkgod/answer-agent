const alarmName = 'u-plan-quota';
const subscription = 'https://maas.unisound.com/manager/u-plan/subscription/current';
const workbench = 'http://127.0.0.1:8770/api/balances/';

async function fingerprint(value) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

function publish(path, data) {
  return fetch(workbench + path, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(5000),
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(data),
  });
}

async function readQuota() {
  const response = await fetch(subscription, {
    credentials: 'include', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) return;
  const {errorCode, result} = await response.json();
  if (String(errorCode) !== '0' || !result?.apiKey?.startsWith('tp-') ||
      result.weeklyPointsRemain == null || result.weeklyPointsTotal == null) return;

  await publish('u2-sync', {
    account: await fingerprint(result.apiKey),
    weekly_remaining: result.weeklyPointsRemain,
    weekly_total: result.weeklyPointsTotal,
  });
}

async function youdaoRead(path) {
  const response = await fetch('https://ai.youdao.com/consoleApi/' + path, {
    method: 'POST', credentials: 'include', cache: 'no-store', redirect: 'error',
    signal: AbortSignal.timeout(10000), headers: {'Content-Type': 'application/json'}, body: '{}',
  });
  if (!response.ok) return;
  const {code, data} = await response.json();
  if (String(code) === '20000') return data;
}

async function readYoudaoBalance() {
  const [balance, apps] = await Promise.all([youdaoRead('getUserBalance'), youdaoRead('app/getAllApp')]);
  if (balance?.curTotalBalance == null || !Array.isArray(apps)) return;
  const appIds = apps.map(app => app.appId).filter(id => typeof id === 'string' || typeof id === 'number');
  if (!appIds.length) return;
  await publish('youdao-sync', {
    apps: await Promise.all(appIds.map(id => fingerprint(String(id)))),
    total: balance.curTotalBalance,
  });
}

function sync() {
  // If either service is offline or the browser is signed out, the next alarm retries.
  Promise.allSettled([readQuota(), readYoudaoBalance()]);
}

function start() {
  chrome.alarms.create(alarmName, {periodInMinutes: 1});
  sync();
}

chrome.runtime.onInstalled.addListener(start);
chrome.runtime.onStartup.addListener(start);
chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === alarmName) sync();
});
if (!(await chrome.alarms.get(alarmName))) start();
