const alarmName = 'u-plan-quota';
const subscription = 'https://maas.unisound.com/manager/u-plan/subscription/current';
const workbench = 'http://127.0.0.1:8770/api/balances/u2-sync';

async function readQuota() {
  const response = await fetch(subscription, {
    credentials: 'include', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) return;
  const {errorCode, result} = await response.json();
  if (errorCode !== 0 || !result?.apiKey?.startsWith('tp-') ||
      result.weeklyPointsRemain == null || result.weeklyPointsTotal == null) return;

  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(result.apiKey));
  const account = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
  await fetch(workbench, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(5000),
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      account, weekly_remaining: result.weeklyPointsRemain, weekly_total: result.weeklyPointsTotal,
    }),
  });
}

function sync() {
  // If either service is offline or the browser is signed out, the next alarm retries.
  readQuota().catch(() => {});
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
