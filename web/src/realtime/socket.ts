import { useEffect } from "react";

import { api } from "../api/endpoints";
import type { ApiEvent } from "../api/types";

/**
 * 实时通道：ticket 换连接 → 事件广播 → 断线指数退避重连。
 *
 * 后端的 ticket 是一次性的，所以每次重连都要重新申请。
 * 页面通过 useRealtime 订阅自己关心的事件；WS 不可用时页面要能退化到轮询。
 */

type Handler = (event: ApiEvent) => void;

const handlers = new Set<Handler>();
let socket: WebSocket | null = null;
let wanted = false;
let retry = 0;
let retryTimer: number | null = null;
let connecting = false;

function dispatch(event: ApiEvent): void {
  handlers.forEach((handler) => {
    try {
      handler(event);
    } catch (error) {
      console.error("realtime handler failed", error);
    }
  });
}

async function connect(): Promise<void> {
  if (connecting || socket) return;
  connecting = true;
  try {
    const { ticket } = await api.wsTicket();
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    const url = `${scheme}://${window.location.host}/ws?ticket=${encodeURIComponent(ticket)}`;
    const next = new WebSocket(url);

    next.onopen = () => {
      retry = 0;
    };
    next.onmessage = (message) => {
      try {
        const payload = JSON.parse(message.data) as ApiEvent;
        if (payload && payload.type) dispatch(payload);
      } catch {
        /* 非 JSON 帧忽略 */
      }
    };
    next.onclose = () => {
      socket = null;
      if (wanted) scheduleReconnect();
    };
    next.onerror = () => {
      next.close();
    };
    socket = next;
  } catch {
    if (wanted) scheduleReconnect();
  } finally {
    connecting = false;
  }
}

function scheduleReconnect(): void {
  if (retryTimer !== null) return;
  retry = Math.min(retry + 1, 6);
  const delay = Math.min(1000 * 2 ** retry, 30000);
  retryTimer = window.setTimeout(() => {
    retryTimer = null;
    void connect();
  }, delay);
}

export function startRealtime(): void {
  wanted = true;
  void connect();
}

export function stopRealtime(): void {
  wanted = false;
  if (retryTimer !== null) {
    window.clearTimeout(retryTimer);
    retryTimer = null;
  }
  socket?.close();
  socket = null;
}

/** 订阅事件；返回取消订阅函数。 */
export function onEvent(handler: Handler): () => void {
  handlers.add(handler);
  return () => handlers.delete(handler);
}

export function useRealtime(handler: Handler, deps: unknown[] = []): void {
  useEffect(() => {
    const unsubscribe = onEvent(handler);
    return unsubscribe;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
}