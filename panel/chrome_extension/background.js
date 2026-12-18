/* Service Worker MV3 — Ponte local 127.0.0.1:8788: captura .ROBLOSECURITY, limpeza sem logout e Piloto Auto */

const EXT_VERSION = '2.0.3';
const DEFAULT_SIGNUP_URL = 'https://www.roblox.com/CreateAccount';
const ROBLOX_ORIGINS = [
  'https://www.roblox.com',
  'https://roblox.com',
  'https://web.roblox.com',
  'https://auth.roblox.com',
  'https://apis.roblox.com',
];

let cachedConfig = null;
let pollRunning = false;
let lastConnected = false;
let lastError = '';

function isAllowedRobloxUrl(rawUrl) {
  try {
    const parsed = new URL(String(rawUrl || '').trim());
    if (parsed.protocol !== 'https:') return false;
    const host = (parsed.hostname || '').toLowerCase();
    return host === 'roblox.com' || host.endsWith('.roblox.com');
  } catch (_) {
    return false;
  }
}

async function loadBridgeConfig(forceReload = false) {
  if (cachedConfig && !forceReload) return cachedConfig;
  try {
    const url = chrome.runtime.getURL('bridge_config.json');
    const res = await fetch(url, { cache: 'no-store' });
    if (!res.ok) {
      throw new Error(`bridge_config.json ausente (HTTP ${res.status}). Inicie o Painel VSPhone (:8788) primeiro.`);
    }
    const cfg = await res.json();
    if (!cfg || !cfg.panel_url || !cfg.bridge_token) {
      throw new Error('bridge_config.json incompleto. Reinicie o Painel VSPhone (:8788).');
    }
    cachedConfig = {
      panelUrl: String(cfg.panel_url).replace(/\/+$/, ''),
      bridgeToken: String(cfg.bridge_token).trim(),
    };
    return cachedConfig;
  } catch (err) {
    lastError = err && err.message ? err.message : String(err);
    cachedConfig = null;
    return null;
  }
}

async function bridgeFetch(path, opts = {}) {
  const cfg = await loadBridgeConfig(false);
  if (!cfg) {
    throw new Error(lastError || 'Extensão sem bridge_config.json. Inicie o Painel VSPhone.');
  }
  const headers = Object.assign(
    {
      'X-Bridge-Token': cfg.bridgeToken,
    },
    opts.headers || {},
  );
  if (opts.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  const res = await fetch(`${cfg.panelUrl}${path}`, {
    ...opts,
    headers,
    cache: 'no-store',
  });
  if (res.status === 401 || res.status === 403) {
    // Tenta recarregar bridge_config.json caso o servidor tenha gerado novo token
    cachedConfig = null;
  }
  const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
  if (!res.ok) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

async function getPreferredCookieStoreId() {
  try {
    const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (tabs && tabs.length && tabs[0].cookieStoreId) {
      return tabs[0].cookieStoreId;
    }
  } catch (_) {}
  return null;
}

async function readRoblosecurityCookie() {
  const preferredStore = await getPreferredCookieStoreId();
  let stores = [];
  try {
    stores = await chrome.cookies.getAllCookieStores();
  } catch (_) {
    stores = [{ id: '0' }];
  }

  const orderedIds = [];
  if (preferredStore) orderedIds.push(preferredStore);
  for (const s of stores) {
    if (s && s.id && !orderedIds.includes(s.id)) {
      orderedIds.push(s.id);
    }
  }
  if (!orderedIds.length) orderedIds.push('0');

  for (const storeId of orderedIds) {
    try {
      const list = await chrome.cookies.getAll({ domain: 'roblox.com', name: '.ROBLOSECURITY', storeId });
      const found = (list || []).find((c) => c && c.value && String(c.value).trim());
      if (found) {
        return {
          cookie: String(found.value).trim(),
          storeId: found.storeId || storeId,
          domain: found.domain || '.roblox.com',
        };
      }
    } catch (_) {}
  }

  return { cookie: '', storeId: preferredStore || '0', domain: '' };
}

function buildCookieRemovalDetails(cookie) {
  const protocol = cookie.secure ? 'https://' : 'http://';
  const host = String(cookie.domain || 'www.roblox.com').replace(/^\.+/, '');
  const path = cookie.path && String(cookie.path).startsWith('/') ? cookie.path : '/';
  const details = {
    url: `${protocol}${host}${path}`,
    name: cookie.name,
  };
  if (cookie.storeId) details.storeId = cookie.storeId;
  if (cookie.partitionKey) details.partitionKey = cookie.partitionKey;
  return details;
}

async function navigateOrOpenRobloxUrl(targetUrl) {
  const target = String(targetUrl || DEFAULT_SIGNUP_URL).trim();
  if (!isAllowedRobloxUrl(target)) {
    throw new Error(`URL não permitida: ${target}`);
  }
  try {
    const robloxTabs = await chrome.tabs.query({ url: ['https://*.roblox.com/*', 'http://*.roblox.com/*'] });
    const activeTab = (robloxTabs || []).find((t) => t.active) || (robloxTabs || [])[0];
    if (activeTab && activeTab.id != null) {
      await chrome.tabs.update(activeTab.id, { url: target, active: true });
      if (activeTab.windowId != null) {
        await chrome.windows.update(activeTab.windowId, { focused: true }).catch(() => {});
      }
      return { navigated: true, tab_id: activeTab.id, url: target };
    }
    const created = await chrome.tabs.create({ url: target, active: true });
    return { navigated: true, tab_id: created ? created.id : null, url: target };
  } catch (err) {
    return { navigated: false, error: err && err.message ? err.message : String(err), url: target };
  }
}

async function clearAllRobloxCookiesAndStorage(params = {}) {
  let stores = [];
  try {
    stores = await chrome.cookies.getAllCookieStores();
  } catch (_) {
    stores = [{ id: '0' }];
  }

  let removedCount = 0;
  for (const store of stores) {
    const storeId = store && store.id ? store.id : undefined;
    let cookies = [];
    try {
      cookies = await chrome.cookies.getAll(storeId ? { domain: 'roblox.com', storeId } : { domain: 'roblox.com' });
    } catch (_) {
      continue;
    }
    for (const c of cookies || []) {
      try {
        const details = buildCookieRemovalDetails(c);
        const removed = await chrome.cookies.remove(details);
        if (removed) removedCount += 1;
      } catch (_) {}
    }
  }

  let storageCleared = false;
  try {
    await chrome.browsingData.remove(
      { origins: ROBLOX_ORIGINS },
      {
        localStorage: true,
        indexedDB: true,
        cacheStorage: true,
        serviceWorkers: true,
      },
    );
    storageCleared = true;
  } catch (_) {
    storageCleared = false;
  }

  let navigated = false;
  if (params.open_signup !== false) {
    const navRes = await navigateOrOpenRobloxUrl(params.signup_url || DEFAULT_SIGNUP_URL);
    navigated = Boolean(navRes && navRes.navigated);
  }

  return {
    ok: true,
    type: 'clear_roblox_cookies',
    removed_cookies: removedCount,
    storage_cleared: storageCleared,
    navigated_to_signup: navigated,
  };
}

async function pushCurrentCookie(source = 'auto') {
  try {
    const info = await readRoblosecurityCookie();
    await bridgeFetch('/api/creator/bridge/cookie', {
      method: 'POST',
      body: JSON.stringify({
        cookie: info.cookie || '',
        source,
      }),
    });
    return info;
  } catch (_) {
    return null;
  }
}

async function fetchBridgeState() {
  const data = await bridgeFetch(`/api/creator/bridge/state?v=${encodeURIComponent(EXT_VERSION)}`, {
    method: 'GET',
  });
  lastConnected = true;
  lastError = '';
  return data.state || null;
}

async function sendBridgeEvent(payload) {
  const data = await bridgeFetch('/api/creator/bridge/event', {
    method: 'POST',
    body: JSON.stringify(payload || {}),
  });
  lastConnected = true;
  lastError = '';
  return data.state || null;
}

async function executeCommand(cmd) {
  const cmdId = cmd && cmd.id ? String(cmd.id) : '';
  const type = cmd && cmd.type ? String(cmd.type) : '';
  const params = (cmd && cmd.params) || {};
  let result;
  try {
    if (type === 'pull_cookie') {
      const info = await readRoblosecurityCookie();
      result = {
        ok: true,
        type: 'pull_cookie',
        cookie: info.cookie || '',
        domain: info.domain || '',
      };
    } else if (type === 'clear_roblox_cookies') {
      result = await clearAllRobloxCookiesAndStorage(params);
    } else if (type === 'navigate_roblox') {
      const navRes = await navigateOrOpenRobloxUrl(params.url);
      result = {
        ok: Boolean(navRes && navRes.navigated),
        type: 'navigate_roblox',
        url: navRes.url || params.url || '',
        error: navRes.error || '',
      };
    } else if (type === 'inspect_roblox_dom') {
      const robloxTabs = await chrome.tabs.query({ url: ['https://*.roblox.com/*', 'http://*.roblox.com/*'] });
      const activeTab = (robloxTabs || []).find((t) => t.active) || (robloxTabs || [])[0];
      if (!activeTab || activeTab.id == null) {
        result = { ok: false, type: 'inspect_roblox_dom', error: 'Nenhuma aba aberta em roblox.com' };
      } else {
        const domRes = await new Promise((resolve) => {
          chrome.tabs.sendMessage(activeTab.id, { action: 'inspect_dom', params }, (resp) => {
            if (chrome.runtime.lastError) {
              resolve({ ok: false, error: chrome.runtime.lastError.message });
              return;
            }
            resolve(resp || { ok: false, error: 'Sem resposta do content.js (recarregue a aba roblox.com)' });
          });
        });
        result = Object.assign({ type: 'inspect_roblox_dom', tab_url: activeTab.url || '' }, domRes);
      }
    } else {
      result = { ok: false, type, error: `Comando desconhecido: ${type}` };
    }
  } catch (err) {
    result = { ok: false, type, error: err && err.message ? err.message : String(err) };
  }

  if (cmdId) {
    await bridgeFetch('/api/creator/bridge/result', {
      method: 'POST',
      body: JSON.stringify({ id: cmdId, result }),
    }).catch(() => {});
  }
  return result;
}

async function startPollLoop() {
  if (pollRunning) return;
  pollRunning = true;

  await pushCurrentCookie('startup');

  while (pollRunning) {
    try {
      const data = await bridgeFetch(`/api/creator/bridge/poll?timeout=25&v=${encodeURIComponent(EXT_VERSION)}`, {
        method: 'GET',
      });
      lastConnected = true;
      lastError = '';
      const cmds = Array.isArray(data.commands) ? data.commands : [];
      for (const cmd of cmds) {
        await executeCommand(cmd);
      }
    } catch (err) {
      lastConnected = false;
      lastError = err && err.message ? err.message : String(err);
      await new Promise((resolve) => setTimeout(resolve, 2500));
    }
  }
}

function ensureKeepAliveAlarm() {
  try {
    chrome.alarms.create('vsphone-bridge-keepalive', { periodInMinutes: 0.5 });
  } catch (_) {}
}

chrome.runtime.onInstalled.addListener(() => {
  ensureKeepAliveAlarm();
  startPollLoop();
});

chrome.runtime.onStartup.addListener(() => {
  ensureKeepAliveAlarm();
  startPollLoop();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm && alarm.name === 'vsphone-bridge-keepalive') {
    startPollLoop();
  }
});

chrome.cookies.onChanged.addListener((changeInfo) => {
  const c = changeInfo && changeInfo.cookie;
  if (!c) return;
  const dom = String(c.domain || '').toLowerCase();
  if (!dom.includes('roblox.com') || c.name !== '.ROBLOSECURITY') return;

  if (changeInfo.removed) {
    pushCurrentCookie('removed');
  } else if (c.value) {
    bridgeFetch('/api/creator/bridge/cookie', {
      method: 'POST',
      body: JSON.stringify({ cookie: String(c.value).trim(), source: 'auto_cookie_event' }),
    }).catch(() => {});
  }
  startPollLoop();
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    const action = msg && msg.action;
    if (action === 'get_status') {
      const cfg = await loadBridgeConfig(false);
      const info = await readRoblosecurityCookie();
      let state = null;
      try {
        state = await fetchBridgeState();
      } catch (_) {}
      sendResponse({
        ok: true,
        connected: lastConnected,
        error: lastError,
        panelUrl: cfg ? cfg.panelUrl : '',
        hasCookie: Boolean(info.cookie),
        cookieLength: info.cookie ? info.cookie.length : 0,
        state,
      });
      return;
    }
    if (action === 'get_autopilot_state') {
      try {
        const state = await fetchBridgeState();
        sendResponse({ ok: true, connected: true, state });
      } catch (err) {
        sendResponse({
          ok: false,
          connected: false,
          error: err && err.message ? err.message : String(err),
          state: null,
        });
      }
      return;
    }
    if (action === 'bridge_event') {
      try {
        const state = await sendBridgeEvent(msg.payload || {});
        sendResponse({ ok: true, state });
      } catch (err) {
        sendResponse({ ok: false, error: err && err.message ? err.message : String(err) });
      }
      return;
    }
    if (action === 'pull_cookie') {
      const info = await pushCurrentCookie('popup_pull');
      sendResponse({
        ok: Boolean(info),
        hasCookie: Boolean(info && info.cookie),
        cookieLength: info && info.cookie ? info.cookie.length : 0,
        error: info ? '' : (lastError || 'Falha ao enviar para o Painel'),
      });
      return;
    }
    if (action === 'clear_cookies') {
      const res = await clearAllRobloxCookiesAndStorage({ open_signup: true });
      await pushCurrentCookie('cleared');
      sendResponse(res);
      return;
    }
    sendResponse({ ok: false, error: 'Ação inválida' });
  })();
  return true;
});

ensureKeepAliveAlarm();
startPollLoop();
