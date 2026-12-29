/**
 * MahjongCopilot Android · 雀魂 WebSocket 首包前 Hook 脚本
 *
 * 通过 `WebViewCompat.addDocumentStartJavaScript()` 在页面任何脚本执行前注入。
 * 核心防坑设计：
 * 1. 拦截 `window.WebSocket`，同时监听发送（`send`）与接收（`message`）二进制帧；
 * 2. 内建严格单调序号 FIFO 保序队列，处理 `Blob` 异步 `arrayBuffer()` 转换时保证
 *    `REQ(0x02)` 与 `RES(0x03)` 绝不乱序到达 Kotlin `LiqiDecoder`；
 * 3. 分块转 Base64 避免大包触发 `String.fromCharCode.apply` 栈溢出。
 */
(function () {
  "use strict";
  if (window.__mjcWsHookInstalled) return;
  window.__mjcWsHookInstalled = true;

  const HOOK_CONFIG = Object.freeze({
    bridgeName: "AndroidWsHook",
    b64ChunkSize: 0x8000,
    maxQueueBacklog: 2048,
  });

  const NativeWebSocket = window.WebSocket;
  if (typeof NativeWebSocket !== "function") return;

  // 严格单调递增序号 + FIFO 保序冲刷队列，彻底杜绝 Blob 异步解析导致 REQ/RES 乱序
  let nextSeq = 1;
  let nextSocketId = Date.now() * 1024;
  let nextFlushSeq = 1;
  const pendingFrames = new Map();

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
    const bridge = window[HOOK_CONFIG.bridgeName];
    if (!bridge || typeof bridge.onWsFrame !== "function") {
      // 桥接尚未就绪时保留有限积压，防止内存无限增长
      while (pendingFrames.size > HOOK_CONFIG.maxQueueBacklog) {
        pendingFrames.delete(nextFlushSeq);
        nextFlushSeq += 1;
      }
      return;
    }
    while (pendingFrames.has(nextFlushSeq)) {
      const item = pendingFrames.get(nextFlushSeq);
      pendingFrames.delete(nextFlushSeq);
      if (item && (item.b64 || item.direction === "CLOSE")) {
        try {
          bridge.onWsFrame(item.seq, item.direction, item.socketId, item.b64);
        } catch (_err) {
          // 静默容错，不影响雀魂主页面正常通信
        }
      }
      nextFlushSeq += 1;
    }
  }

  function enqueueFrame(direction, socketId, rawData) {
    const seq = nextSeq++;
    if (rawData instanceof ArrayBuffer) {
      pendingFrames.set(seq, {
        seq,
        direction,
        socketId,
        b64: uint8ToBase64(new Uint8Array(rawData)),
      });
      flushOrderedQueue();
    } else if (ArrayBuffer.isView(rawData)) {
      const view = new Uint8Array(rawData.buffer, rawData.byteOffset, rawData.byteLength);
      pendingFrames.set(seq, {
        seq,
        direction,
        socketId,
        b64: uint8ToBase64(view),
      });
      flushOrderedQueue();
    } else if (typeof Blob !== "undefined" && rawData instanceof Blob) {
      // 先占位，待异步 arrayBuffer() 完成后按 seq 顺序冲刷
      rawData
        .arrayBuffer()
        .then(function (buf) {
          pendingFrames.set(seq, {
            seq,
            direction,
            socketId,
            b64: uint8ToBase64(new Uint8Array(buf)),
          });
          flushOrderedQueue();
        })
        .catch(function () {
          pendingFrames.set(seq, { seq, direction, socketId, b64: "" });
          flushOrderedQueue();
        });
    } else {
      // 文本帧非雀魂 liqi 二进制协议，直接以空占位跳过保持序号连续
      pendingFrames.set(seq, { seq, direction, socketId, b64: "" });
      flushOrderedQueue();
    }
  }

  function HookedWebSocket(url, protocols) {
    const ws =
      protocols !== undefined
        ? new NativeWebSocket(url, protocols)
        : new NativeWebSocket(url);

    const socketId = nextSocketId++;
    ws.addEventListener("close", function () {
      const seq = nextSeq++;
      pendingFrames.set(seq, { seq, direction: "CLOSE", socketId, b64: "" });
      flushOrderedQueue();
    });
    const origSend = ws.send.bind(ws);

    ws.send = function (data) {
      try {
        enqueueFrame("REQ", socketId, data);
      } catch (_err) {
        // 绝不阻塞原生发送
      }
      return origSend(data);
    };

    ws.addEventListener("message", function (event) {
      try {
        enqueueFrame("RES", socketId, event.data);
      } catch (_err) {
        // 静默容错
      }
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
