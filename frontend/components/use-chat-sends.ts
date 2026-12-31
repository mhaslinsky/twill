'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '@/lib/api';
import type { ChatConnectionKind } from '@/lib/chat-connections';
import { wasRefused } from '@/lib/was-refused';

type SendState = { status: 'sending' | 'retrying' } | { status: 'accepted'; turnId: string };
type Message = { chatId: string; messageId: string; text: string };
export type ChatSend = Message & SendState;
type Job = Message & { connection: ChatConnectionKind; state: SendState; created: boolean; canceled: boolean; delay: number; timer?: ReturnType<typeof setTimeout>; inFlight?: Promise<void> };
type Callbacks = {
  created: (chatId: string) => void;
  changed: (chatId: string) => void;
  accepted: () => void;
  refused: (send: ChatSend, error: unknown, creating: boolean, connection: ChatConnectionKind) => void;
  restore: (send: ChatSend) => void;
};
const RETRY_MS = 1000;
const HIDDEN_RETRY_MS = 5000;
const MAX_RETRY_MS = 30000;

export function useChatSends(callbacks: Callbacks) {
  const callbacksRef = useRef(callbacks);
  callbacksRef.current = callbacks;
  const jobs = useRef(new Map<string, Job>());
  const canceled = useRef(new Map<string, { text: string; messageId: string }>());
  const [sends, setSends] = useState<ChatSend[]>([]);

  const publish = useCallback(() => {
    setSends(Array.from(jobs.current.values(), ({ chatId, messageId, text, state }) => ({ chatId, messageId, text, ...state })));
  }, []);

  function run(job: Job) {
    const request = async () => {
      let creating = !job.created;
      try {
        if (creating) {
          await api.post('/chats', { id: job.chatId, connection_kind: job.connection });
          if (job.canceled) return;
          job.created = true;
          callbacksRef.current.created(job.chatId);
        }
        creating = false;
        const result = await api.post<{ turn_id: string }>(`/chats/${job.chatId}/messages`, { client_message_id: job.messageId, message: job.text });
        if (job.canceled) return;
        if (typeof result?.turn_id !== 'string') throw new Error('Missing turn ID');
        job.state = { status: 'accepted', turnId: result.turn_id };
        publish();
        callbacksRef.current.changed(job.chatId);
        callbacksRef.current.accepted();
      } catch (error) {
        if (job.canceled) return;
        callbacksRef.current.changed(job.chatId);
        const detail = error instanceof ApiError && error.data && typeof error.data === 'object' && 'detail' in error.data
          ? error.data.detail : undefined;
        const refused = wasRefused(error) || (error instanceof ApiError && error.status === 503 && typeof detail === 'string' && ['rate_limit_unavailable', 'chat_unavailable'].includes(detail));
        if (refused) {
          jobs.current.delete(job.chatId);
          publish();
          callbacksRef.current.refused({ chatId: job.chatId, messageId: job.messageId, text: job.text, ...job.state }, error, creating, job.connection);
          return;
        }
        job.state = { status: 'retrying' };
        publish();
        const delay = Math.max(job.delay, document.hidden ? HIDDEN_RETRY_MS : RETRY_MS);
        job.delay = Math.min(MAX_RETRY_MS, delay * 2);
        job.timer = setTimeout(() => run(job), delay);
      }
    };
    job.inFlight = request();
  }

  function send(chatId: string, text: string, created: boolean, connection: ChatConnectionKind) {
    if (jobs.current.has(chatId)) return;
    const previous = canceled.current.get(chatId);
    const job: Job = {
      chatId, text, created, connection, canceled: false, state: { status: 'sending' }, delay: RETRY_MS,
      messageId: previous?.text === text ? previous.messageId : crypto.randomUUID(),
    };
    canceled.current.delete(chatId);
    jobs.current.set(chatId, job);
    publish();
    run(job);
  }

  const cancel = useCallback((chatId: string, restore: boolean): Promise<void> | undefined => {
    const job = jobs.current.get(chatId);
    if (!restore) canceled.current.delete(chatId);
    if (!job) return;
    job.canceled = true;
    clearTimeout(job.timer);
    jobs.current.delete(chatId);
    if (restore) {
      canceled.current.set(chatId, { text: job.text, messageId: job.messageId });
      callbacksRef.current.restore({ chatId: job.chatId, messageId: job.messageId, text: job.text, ...job.state });
    }
    publish();
    return job.inFlight;
  }, [publish]);

  const received = useCallback((chatId: string, turnIds: Set<string>) => {
    const job = jobs.current.get(chatId);
    if (job?.state.status === 'accepted' && turnIds.has(job.state.turnId)) {
      jobs.current.delete(chatId);
      publish();
    }
  }, [publish]);

  useEffect(() => () => {
    jobs.current.forEach((job) => { job.canceled = true; clearTimeout(job.timer); });
  }, []);

  return { sends, send, cancel, received };
}
