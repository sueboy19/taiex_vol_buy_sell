import { useEffect, useState } from "react";

import { getWsUrl } from "../api/client";
import type { RealtimeMessage } from "../types";

interface State {
  messages: RealtimeMessage[];
  connected: boolean;
  reconnects: number;
}

export function useRealtime(enabled: boolean): State {
  const [messages, setMessages] = useState<RealtimeMessage[]>([]);
  const [connected, setConnected] = useState(false);
  const [reconnects, setReconnects] = useState(0);

  useEffect(() => {
    setMessages([]);
    setConnected(false);
    setReconnects(0);
    if (!enabled) return;

    let closed = false;
    let socket: WebSocket | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let frame: number | undefined;
    let queue: RealtimeMessage[] = [];
    let attempts = 0;
    let opened = false;

    const connect = () => {
      if (closed) return;
      const ws = new WebSocket(getWsUrl());
      socket = ws;

      ws.onopen = () => {
        if (closed) return;
        setConnected(true);
        attempts = 0;
        if (opened) setReconnects((count) => count + 1);
        opened = true;
      };
      ws.onclose = () => {
        if (closed) return;
        setConnected(false);
        const wait = Math.min(3000 * 2 ** attempts++, 30_000);
        timer = setTimeout(connect, wait + Math.random() * 1000);
      };
      ws.onerror = () => ws.close();
      ws.onmessage = (event) => {
        if (closed) return;
        try {
          const message = JSON.parse(event.data) as RealtimeMessage;
          if (message?.type !== "minute" && message?.type !== "volume") return;
          queue.push(message);
          if (frame !== undefined) return;
          frame = requestAnimationFrame(() => {
            setMessages(queue);
            queue = [];
            frame = undefined;
          });
        } catch {
          // Malformed frames should not interrupt the feed.
        }
      };
    };

    connect();
    return () => {
      closed = true;
      clearTimeout(timer);
      if (frame !== undefined) cancelAnimationFrame(frame);
      socket?.close();
    };
  }, [enabled]);

  return { messages, connected, reconnects };
}
