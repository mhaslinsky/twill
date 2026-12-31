'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '@/lib/api';
import type { ChatConnectionKind } from '@/lib/chat-connections';
import { wasRefused } from '@/lib/was-refused';

type SendState = { status: 'sending' | 'retrying' } | { status: 'accepted'; turnId: string };
type Message = { chatId: string; messageId: string; text: string; photos: File[] };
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
  const accepted = useRef(new Map<string, ChatSend>());
  const canceled = useRef(new Map<string, { text: string; photos: File[]; messageId: string }>());
  const [sends, setSends] = useState<ChatSend[]>([]);

  const publish = useCallback(() => {
    setSends(Array.from(jobs.current.values(), ({ chatId, messageId, text, photos, state }) => ({ chatId, messageId, text, photos, ...state })));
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
        let body: unknown = { client_message_id: job.messageId, message: job.text };
        if (job.photos.length) {
          const form = new FormData();
          form.append('client_message_id', job.messageId);
          form.append('message', job.text);
          job.photos.forEach((photo) => form.append('photos', photo));
          body = form;
        }
        const result = await api.post<{ turn_id: string }>(`/chats/${job.chatId}/messages`, body);
        if (job.canceled) return;
        if (typeof result?.turn_id !== 'string') throw new Error('Missing turn ID');
        job.state = { status: 'accepted', turnId: result.turn_id };
        accepted.current.set(result.turn_id, { chatId: job.chatId, messageId: job.messageId, text: job.text, photos: job.photos, ...job.state });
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
          callbacksRef.current.refused({ chatId: job.chatId, messageId: job.messageId, text: job.text, photos: job.photos, ...job.state }, error, creating, job.connection);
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

  function send(chatId: string, text: string, photos: File[], created: boolean, connection: ChatConnectionKind) {
    if (jobs.current.has(chatId)) return;
    const previous = canceled.current.get(chatId);
    const job: Job = {
      chatId, text, photos, created, connection, canceled: false, state: { status: 'sending' }, delay: RETRY_MS,
      messageId: previous?.text === text && previous.photos.length === photos.length && previous.photos.every((photo, index) => photo === photos[index]) ? previous.messageId : crypto.randomUUID(),
    };
    canceled.current.delete(chatId);
    jobs.current.set(chatId, job);
    publish();
    run(job);
  }

  const cancel = useCallback((chatId: string, restore: boolean): Promise<void> | undefined => {
    const job = jobs.current.get(chatId);
    if (!restore) {
      canceled.current.delete(chatId);
      accepted.current.forEach((send, turnId) => {
        if (send.chatId === chatId) accepted.current.delete(turnId);
      });
    }
    if (!job) return;
    job.canceled = true;
    clearTimeout(job.timer);
    jobs.current.delete(chatId);
    if (restore) {
      canceled.current.set(chatId, { text: job.text, photos: job.photos, messageId: job.messageId });
      callbacksRef.current.restore({ chatId: job.chatId, messageId: job.messageId, text: job.text, photos: job.photos, ...job.state });
    }
    publish();
    return job.inFlight;
  }, [publish]);

  const received = useCallback((chatId: string, events: { turn_id: string; kind: string }[]) => {
    const job = jobs.current.get(chatId);
    const turnId = job?.state.status === 'accepted' ? job.state.turnId : undefined;
    if (turnId && events.some((event) => event.kind === 'user_message' && event.turn_id === turnId)) {
      jobs.current.delete(chatId);
      publish();
    }
    for (const event of events) {
      const send = accepted.current.get(event.turn_id);
      if (!send || (event.kind !== 'error' && event.kind !== 'turn_done')) continue;
      accepted.current.delete(event.turn_id);
      if (event.kind === 'error') callbacksRef.current.restore(send);
    }
  }, [publish]);

  useEffect(() => () => {
    jobs.current.forEach((job) => { job.canceled = true; clearTimeout(job.timer); });
  }, []);

  return { sends, send, cancel, received };
}
