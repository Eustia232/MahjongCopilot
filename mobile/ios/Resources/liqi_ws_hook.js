/**
 * MahjongCopilot iOS · 雀魂 WebSocket 首包前 Hook 脚本
 *
 * 通过 `WKUserScript(injectionTime: .atDocumentStart, forMainFrameOnly: false)` 注入。
 * 核心防坑设计：
 * 1. 拦截 `window.WebSocket`，同步监听发送（REQ）与接收（RES）二进制帧；
 * 2. 内建严格单调序号 FIFO 保序队列，处理 `Blob` 异步 `arrayBuffer()` 时保证帧绝不乱序；
 * 3. 分块转 Base64 避免大帧栈溢出，并通过 `window.webkit.messageHandlers.liqiWs.postMessage(...)` 回传 Swift。
 */
(function () {
  "use strict";
  if (window.__mjcIosWsHookInstalled) return;
  window.__mjcIosWsHookInstalled = true;

  const HOOK_CONFIG = Object.freeze({
    handlerName: "liqiWs",
    b64ChunkSize: 0x8000,
    maxQueueBacklog: 2048,
  });

  const NativeWebSocket = window.WebSocket;
  if (typeof NativeWebSocket !== "function") return;

  const documentId = Math.random().toString(36).slice(2);
  let nextSocket = 0;
  let nextSeq = 1;
  let nextFlushSeq = 1;
  const pendingFrames = new Map();

  function getHandler() {
    if (
      window.webkit &&
      window.webkit.messageHandlers &&
      window.webkit.messageHandlers[HOOK_CONFIG.handlerName] &&
      typeof window.webkit.messageHandlers[HOOK_CONFIG.handlerName].postMessage === "function"
    ) {
      return window.webkit.messageHandlers[HOOK_CONFIG.handlerName];
    }
    return null;
  }

  function uint8ToBase64(bytes) {
    let binary = "";
    const len = bytes.length;
    const chunk = HOOK_CONFIG.b64ChunkSize;
    for (let i = 0; i < len; i += chunk) {
      const sub = bytes.subarray(i, Math.min(i + chunk, len));
      binary += String.fromCharCode.apply(null, sub);
    }
    return btoa(binary);
  }

  function flushOrderedQueue() {
    const handler = getHandler();
    if (!handler) {
      while (pendingFrames.size > HOOK_CONFIG.maxQueueBacklog) {
        pendingFrames.delete(nextFlushSeq);
        nextFlushSeq += 1;
      }
      return;
    }
    while (pendingFrames.has(nextFlushSeq)) {
      const item = pendingFrames.get(nextFlushSeq);
      pendingFrames.delete(nextFlushSeq);
      if (item && (item.b64 || item.direction === "close")) {
        try {
          handler.postMessage({
            seq: item.seq,
            direction: item.direction,
            socket: item.socket,
            b64: item.b64,
          });
        } catch (_err) {
          // 静默容错，绝不影响雀魂正常通信
        }
      }
      nextFlushSeq += 1;
    }
  }

  function enqueueFrame(direction, socket, rawData) {
    const seq = nextSeq++;
    if (rawData instanceof ArrayBuffer) {
      pendingFrames.set(seq, {
        seq,
        direction,
        socket,
        b64: uint8ToBase64(new Uint8Array(rawData)),
      });
      flushOrderedQueue();
    } else if (ArrayBuffer.isView(rawData)) {
      const view = new Uint8Array(rawData.buffer, rawData.byteOffset, rawData.byteLength);
      pendingFrames.set(seq, {
        seq,
        direction,
        socket,
        b64: uint8ToBase64(view),
      });
      flushOrderedQueue();
    } else if (typeof Blob !== "undefined" && rawData instanceof Blob) {
      rawData
        .arrayBuffer()
        .then(function (buf) {
          pendingFrames.set(seq, {
            seq,
            direction,
            socket,
            b64: uint8ToBase64(new Uint8Array(buf)),
          });
          flushOrderedQueue();
        })
        .catch(function () {
          pendingFrames.set(seq, { seq, direction, socket, b64: "" });
          flushOrderedQueue();
        });
    } else {
      pendingFrames.set(seq, { seq, direction, socket, b64: "" });
      flushOrderedQueue();
    }
  }

  function HookedWebSocket(url, protocols) {
    const ws =
      protocols !== undefined
        ? new NativeWebSocket(url, protocols)
        : new NativeWebSocket(url);

    const socket = documentId + "-" + ++nextSocket;
    const origSend = ws.send.bind(ws);

    ws.send = function (data) {
      try {
        enqueueFrame("REQ", socket, data);
      } catch (_err) {
        // 绝不阻塞原生发送
      }
      return origSend(data);
    };

    ws.addEventListener("message", function (event) {
      try {
        enqueueFrame("RES", socket, event.data);
      } catch (_err) {
        // 静默容错
      }
    });

    ws.addEventListener("close", function () {
      enqueueFrame("close", socket, null);
    });
    return ws;
  }

  HookedWebSocket.prototype = NativeWebSocket.prototype;
  Object.defineProperties(HookedWebSocket, {
    CONNECTING: { value: NativeWebSocket.CONNECTING },
    OPEN: { value: NativeWebSocket.OPEN },
    CLOSING: { value: NativeWebSocket.CLOSING },
    CLOSED: { value: NativeWebSocket.CLOSED },
  });

  window.WebSocket = HookedWebSocket;
})();
