/**
 * MahjongCopilot 跨端通信桥接层（bridge.js）
 *
 * 职责与探测优先级（严格对齐 docs/API_AND_ONNX_CONTRACT.md 第 5 节）：
 *   1. Android 原生 WebView 桥接：探测 window.AndroidBridge，调用 getStateJson / postAction；
 *   2. 显式指定的远端 API 基址：读取 window.__MJC_API_BASE__；
 *   3. 默认同源 HTTP 模式：直接请求当前页面的 /api/* 路由，并自动携带局域网副屏 X-MJC-Token。
 *
 * 扩展点说明：
 *   - 若后续接入 Electron / Tauri 原生壳，可在 TRANSPORT_MODES 与 createTransport 中新增分支，
 *     无需修改前端业务渲染代码。
 */
(function (global) {
  'use strict';

  /** 集中式桥接配置（避免在业务逻辑中散落魔数与硬编码键名） */
  const BRIDGE_CONFIG = Object.freeze({
    tokenStorageKey: 'mjc_lan_token',
    tokenHeaderName: 'X-MJC-Token',
    endpoints: Object.freeze({
      state: '/api/state',
      action: '/api/action',
      auth: '/api/auth',
      logs: '/api/logs',
      tilesPrefix: 'tiles/',
    }),
    defaultTimeoutMs: 5000,
  });

  /** 规范化 API 基址，去除尾部多余斜杠 */
  function normalizeApiBase(rawBase) {
    if (!rawBase || typeof rawBase !== 'string') return '';
    return rawBase.trim().replace(/\/+$/, '');
  }

  /** 安全读取/写入 localStorage（兼容隐私模式或受限 WebView） */
  function readStoredToken() {
    try {
      return global.localStorage ? (global.localStorage.getItem(BRIDGE_CONFIG.tokenStorageKey) || '') : '';
    } catch (_) {
      return '';
    }
  }

  function writeStoredToken(token) {
    try {
      if (!global.localStorage) return;
      if (token) {
        global.localStorage.setItem(BRIDGE_CONFIG.tokenStorageKey, String(token));
      } else {
        global.localStorage.removeItem(BRIDGE_CONFIG.tokenStorageKey);
      }
    } catch (_) {
      // 静默忽略受限存储环境错误
    }
  }

  /** 判断是否运行在 Android 原生 WebView 桥接环境 */
  function hasAndroidBridge() {
    return (
      typeof global.AndroidBridge === 'object' &&
      global.AndroidBridge !== null &&
      typeof global.AndroidBridge.getStateJson === 'function' &&
      typeof global.AndroidBridge.postAction === 'function'
    );
  }

  /** 判断是否运行在 iOS WKWebView 原生桥接环境 */
  function hasIosBridge() {
    return (
      typeof global.webkit === 'object' &&
      global.webkit !== null &&
      typeof global.webkit.messageHandlers === 'object' &&
      global.webkit.messageHandlers !== null &&
      typeof global.webkit.messageHandlers.mjcBridge === 'object' &&
      global.webkit.messageHandlers.mjcBridge !== null &&
      typeof global.webkit.messageHandlers.mjcBridge.postMessage === 'function'
    );
  }

  // iOS WKWebView 异步桥接状态缓存与 Promise 回调表
  let iosReqSeq = 1;
  let latestIosState = null;
  const iosPendingMap = new Map();

  function parseMaybeJson(raw) {
    if (typeof raw !== 'string') return raw;
    try {
      return JSON.parse(raw);
    } catch (_) {
      return raw;
    }
  }

  // 供 iOS Swift 原生侧主动推送最新状态快照（window.__mjcOnNativeState）
  global.__mjcOnNativeState = function (rawState) {
    const parsed = parseMaybeJson(rawState);
    if (parsed && typeof parsed === 'object') {
      latestIosState = parsed;
    }
  };

  // 供 iOS Swift 原生侧回传异步请求结果（window.__mjcOnNativeResponse）
  global.__mjcOnNativeResponse = function (reqId, rawResult) {
    const entry = iosPendingMap.get(reqId);
    if (!entry) return;
    iosPendingMap.delete(reqId);
    clearTimeout(entry.timer);
    entry.resolve(parseMaybeJson(rawResult));
  };

  /** 通过 iOS WKWebView messageHandler 发送异步消息并等待回传 */
  function callIosBridge(message) {
    return new Promise(function (resolve) {
      const reqId = iosReqSeq++;
      const timer = setTimeout(function () {
        iosPendingMap.delete(reqId);
        if (message.type === 'getState' && latestIosState) {
          resolve({ ok: true, data: latestIosState });
        } else {
          resolve({ ok: false, error: 'iOS native bridge timeout' });
        }
      }, BRIDGE_CONFIG.defaultTimeoutMs);

      iosPendingMap.set(reqId, { resolve, timer });
      try {
        global.webkit.messageHandlers.mjcBridge.postMessage(
          Object.assign({ id: reqId }, message)
        );
      } catch (err) {
        iosPendingMap.delete(reqId);
        clearTimeout(timer);
        resolve({ ok: false, error: String(err && err.message ? err.message : err) });
      }
    });
  }

  /** 判断当前模式名称：'android' | 'ios' | 'http' */
  function getTransportMode() {
    if (hasAndroidBridge()) return 'android';
    if (hasIosBridge()) return 'ios';
    return 'http';
  }

  /** 获取当前 HTTP API 基址 */
  function getApiBase() {
    return normalizeApiBase(global.__MJC_API_BASE__);
  }

  /** 构造带鉴权头的请求 Headers */
  function buildHeaders(extraHeaders) {
    const headers = Object.assign({}, extraHeaders || {});
    const token = readStoredToken();
    if (token) {
      headers[BRIDGE_CONFIG.tokenHeaderName] = token;
    }
    return headers;
  }

  /**
   * 获取完整状态快照（对齐 /api/state Schema）
   * 返回：{ ok: true, data } 或 { ok: false, authRequired?: boolean, status?: number, error?: string }
   */
  async function getState() {
    if (hasAndroidBridge()) {
      try {
        const raw = global.AndroidBridge.getStateJson();
        const data = typeof raw === 'string' ? JSON.parse(raw) : raw;
        return { ok: true, data };
      } catch (err) {
        return { ok: false, error: String(err && err.message ? err.message : err) };
      }
    }

    if (hasIosBridge()) {
      const resp = await callIosBridge({ type: 'getState' });
      if (resp && resp.ok && resp.data) {
        latestIosState = resp.data;
        return { ok: true, data: resp.data };
      }
      if (resp && typeof resp === 'object' && !('ok' in resp)) {
        latestIosState = resp;
        return { ok: true, data: resp };
      }
      if (latestIosState) {
        return { ok: true, data: latestIosState };
      }
      return { ok: false, error: (resp && resp.error) || 'iOS getState failed' };
    }

    const url = getApiBase() + BRIDGE_CONFIG.endpoints.state;
    try {
      const res = await fetch(url, {
        method: 'GET',
        cache: 'no-store',
        headers: buildHeaders(),
      });
      if (res.status === 401) {
        return { ok: false, authRequired: true, status: 401, error: 'PIN 鉴权未通过' };
      }
      if (!res.ok) {
        return { ok: false, status: res.status, error: 'HTTP ' + res.status };
      }
      const data = await res.json();
      return { ok: true, data };
    } catch (err) {
      return { ok: false, error: String(err && err.message ? err.message : err) };
    }
  }

  /**
   * 读取本机实时日志增量（桌面端回环地址专用；返回 {ok, name, offset, data, ...}）
   * @param {string} query 形如 offset=123&name=xxx.log 或 tail=65536
   */
  async function getLogs(query) {
    if (hasAndroidBridge() || hasIosBridge()) {
      return { ok: false, error: '实时日志仅桌面端可用' };
    }
    const url = getApiBase() + BRIDGE_CONFIG.endpoints.logs + (query ? '?' + query : '');
    try {
      const res = await fetch(url, { cache: 'no-store', headers: buildHeaders() });
      const data = await res.json();
      return data;
    } catch (err) {
      return { ok: false, error: String(err && err.message ? err.message : err) };
    }
  }

  /**
   * 发送控制动作（对齐 /api/action 白名单）
   * @param {string} action 动作名
   * @param {object} payload 附加参数
   */
  async function postAction(action, payload) {
    const bodyObj = Object.assign({ action: String(action || '') }, payload || {});

    if (hasAndroidBridge()) {
      try {
        const raw = global.AndroidBridge.postAction(
          bodyObj.action,
          JSON.stringify(payload || {})
        );
        return typeof raw === 'string' ? JSON.parse(raw) : raw;
      } catch (err) {
        return { ok: false, error: String(err && err.message ? err.message : err) };
      }
    }

    if (hasIosBridge()) {
      return await callIosBridge({
        type: 'postAction',
        action: bodyObj.action,
        payload: payload || {},
      });
    }

    const url = getApiBase() + BRIDGE_CONFIG.endpoints.action;
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: buildHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify(bodyObj),
      });
      if (res.status === 401) {
        return { ok: false, authRequired: true, status: 401, error: 'PIN 鉴权未通过' };
      }
      const data = await res.json();
      return data;
    } catch (err) {
      return { ok: false, error: String(err && err.message ? err.message : err) };
    }
  }

  /**
   * 局域网副屏 6 位 PIN 换取随机访问 Token
   * @param {string} pin 6位数字PIN码
   */
  async function authWithPin(pin) {
    if (hasAndroidBridge() || hasIosBridge()) {
      return { ok: true, token: '' };
    }
    const url = getApiBase() + BRIDGE_CONFIG.endpoints.auth;
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pin: String(pin || '').trim() }),
      });
      const data = await res.json();
      if (res.ok && data && data.ok && data.token) {
        writeStoredToken(data.token);
        return { ok: true, token: data.token };
      }
      return { ok: false, status: res.status, error: (data && data.error) || 'PIN 无效' };
    } catch (err) {
      return { ok: false, error: String(err && err.message ? err.message : err) };
    }
  }

  /**
   * 解析矢量牌面 SVG 的跨端安全 URL
   * - Android assets/web/ 下用相对路径 tiles/xxx.svg
   * - HTTP 模式下支持 __MJC_API_BASE__ + /tiles/xxx.svg
   */
  function getTileUrl(filename) {
    if (hasAndroidBridge() || hasIosBridge()) {
      return BRIDGE_CONFIG.endpoints.tilesPrefix + filename;
    }
    const base = getApiBase();
    return (base ? base + '/' : '/') + BRIDGE_CONFIG.endpoints.tilesPrefix + filename;
  }

  global.MJCBridge = Object.freeze({
    config: BRIDGE_CONFIG,
    getTransportMode,
    hasAndroidBridge,
    hasIosBridge,
    getApiBase,
    getToken: readStoredToken,
    setToken: writeStoredToken,
    clearToken: function () { writeStoredToken(''); },
    getState,
    getLogs,
    postAction,
    authWithPin,
    getTileUrl,
  });
})(typeof window !== 'undefined' ? window : globalThis);
