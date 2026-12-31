'use client';

import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useRouter } from 'next/navigation';
import { useTranslations } from 'next-intl';
import { toast } from 'sonner';
import { api } from '@/lib/api';
import { invalidateOutfitCaches } from '@/lib/hooks/cache-invalidation';
import { queryKeys } from '@/lib/hooks/query-keys';
import { PREVIEW_POLL_INTERVAL } from '@/lib/preview-timing';

interface DrawingRequest {
  id: string;
  outfitId: string;
  pieces: string[];
  startedAt: number;
  previousCreatedAt: string | null;
}

type PictureView = { createdAt: string | null; failed: boolean };
interface Follower {
  requests: DrawingRequest[];
  start: (outfitId: string, pieces: string[], previousCreatedAt: string | null) => string;
  show: (outfitId: string, id: symbol, current: () => PictureView) => () => void;
}

const Context = createContext<Follower | null>(null);
// The server owns CLAIM_LIFETIME in preview_service.py.
const CLAIM_LIFETIME = 15 * 60 * 1000;
const storageKey = (accountId: string) => `picture_requests_v1:${accountId}`;
const UPDATE_EVENT = 'picture-request-update';
const appHidden = () => document.visibilityState === 'hidden';

export function refreshPictureRequests() { window.dispatchEvent(new Event(UPDATE_EVENT)); }

function stored(accountId: string): DrawingRequest[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(storageKey(accountId)) ?? '[]');
    return Array.isArray(value) ? value.filter((entry): entry is DrawingRequest => (
      entry && typeof entry.id === 'string' && typeof entry.outfitId === 'string' &&
      Array.isArray(entry.pieces) && entry.pieces.every((piece: unknown) => typeof piece === 'string') &&
      typeof entry.startedAt === 'number' && (typeof entry.previousCreatedAt === 'string' || entry.previousCreatedAt === null)
    )) : [];
  } catch { return []; }
}

export function PictureFollower({ accountId, children }: { accountId: string; children: React.ReactNode }) {
  const [requests, setRequests] = useState(() => stored(accountId));
  const [completed, setCompleted] = useState<{ request: DrawingRequest; status: 'succeeded' | 'failed' }[]>([]);
  const current = useRef(requests);
  const visible = useRef(new Map<string, Map<symbol, () => PictureView>>());
  const checking = useRef(new Set<string>());
  const queued = useRef(new Set<string>());
  const client = useQueryClient();
  const router = useRouter();
  const t = useTranslations('outfits.pictureReady');
  const save = useCallback((next: DrawingRequest[]) => {
    current.current = next;
    setRequests(next);
    try { localStorage.setItem(storageKey(accountId), JSON.stringify(next)); return true; }
    catch { return false; }
  }, [accountId]);
  const start = useCallback((outfitId: string, pieces: string[], previousCreatedAt: string | null) => {
    const id = crypto.randomUUID();
    if (!save([...current.current, { id, outfitId, pieces, previousCreatedAt, startedAt: Date.now() }])) toast.error(t('followFailed'));
    return id;
  }, [save, t]);
  const show = useCallback((outfitId: string, id: symbol, currentView: () => PictureView) => {
    const views = visible.current.get(outfitId) ?? new Map<symbol, () => PictureView>();
    views.set(id, currentView);
    visible.current.set(outfitId, views);
    return () => { views.delete(id); if (!views.size) visible.current.delete(outfitId); };
  }, []);

  useEffect(() => {
    let mounted = true;
    const poll = () => {
      if (appHidden()) return;
      for (const request of current.current) {
        if (Date.now() - request.startedAt >= CLAIM_LIFETIME) {
          save(current.current.filter((entry) => entry.id !== request.id));
          continue;
        }
        if (checking.current.has(request.id) || queued.current.has(request.id)) continue;
        checking.current.add(request.id);
        void api.get<{ status: 'running' | 'succeeded' | 'failed'; outfit_id: string }>(`/outfits/${request.outfitId}/preview/requests/${request.id}`)
          .then(async ({ status, outfit_id: outfitId }) => {
            if (!mounted || appHidden() || typeof outfitId !== 'string' || !outfitId || (status !== 'succeeded' && status !== 'failed') || !current.current.some((entry) => entry.id === request.id)) return;
            await client.invalidateQueries({ queryKey: queryKeys.outfitPreview(request.outfitId) });
            if (outfitId !== request.outfitId) await client.invalidateQueries({ queryKey: queryKeys.outfitPreview(outfitId) });
            invalidateOutfitCaches(client, outfitId);
            if (!mounted || appHidden() || !current.current.some((entry) => entry.id === request.id)) return;
            queued.current.add(request.id);
            setCompleted((previous) => [...previous, { request: { ...request, outfitId }, status }]);
          }).catch(() => { /* A later read can recover after a lost connection. */ })
          .finally(() => checking.current.delete(request.id));
      }
    };
    poll();
    const timer = window.setInterval(poll, PREVIEW_POLL_INTERVAL);
    window.addEventListener('focus', poll);
    window.addEventListener(UPDATE_EVENT, poll);
    document.addEventListener('visibilitychange', poll);
    return () => { mounted = false; window.clearInterval(timer); window.removeEventListener('focus', poll); window.removeEventListener(UPDATE_EVENT, poll); document.removeEventListener('visibilitychange', poll); };
  }, [accountId, client, requests, router, save, t]);

  useEffect(() => {
    for (const { request, status } of completed) {
      if (!queued.current.delete(request.id)) continue;
      if (appHidden()) continue;
      if (!current.current.some((entry) => entry.id === request.id)) continue;
      save(current.current.filter((entry) => entry.id !== request.id));
      const views = visible.current.get(request.outfitId);
      const shown = views && Array.from(views.values()).some((view) => {
        const currentView = view();
        return status === 'succeeded'
          ? !!currentView.createdAt && currentView.createdAt !== request.previousCreatedAt
          : currentView.failed;
      });
      if (!shown) {
        const action = { label: t(status === 'succeeded' ? 'open' : 'tryAgain'), onClick: () => router.push(`/dashboard/outfits/${request.outfitId}`) };
        const options = { action, classNames: { actionButton: 'min-h-11 min-w-11' } };
        if (status === 'succeeded') toast.success(t('ready'), options);
        else toast.error(t('failed'), options);
      }
    }
    if (completed.length) setCompleted([]);
  }, [completed, router, save, t]);

  return <Context.Provider value={{ requests, start, show }}>{children}</Context.Provider>;
}

export function usePictureFollower() { return useContext(Context); }

export function useShowingPicture(outfitId: string, showing: boolean, view: PictureView) {
  const follower = usePictureFollower();
  const show = follower?.show;
  const latest = useRef(view);
  latest.current = view;
  useEffect(() => {
    if (!show || !outfitId || !showing) return;
    return show(outfitId, Symbol(), () => latest.current);
  }, [show, outfitId, showing]);
}
