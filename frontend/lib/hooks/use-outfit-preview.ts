'use client';

import { useEffect, useRef } from 'react';
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useSession } from 'next-auth/react';
import { api, ApiError, NetworkError, API_BASE_PATH, getAccessToken } from '@/lib/api';
import { getSessionAccount, useSetTokenIfAvailable } from '@/lib/hooks/use-session-token';
import { photoFilename, photoChanged } from '@/lib/delete-outfit-photo';
import type { PreviewPose } from '@/lib/generated/preview-poses';
import { queryKeys } from '@/lib/hooks/query-keys';
import { invalidateOutfitCaches } from '@/lib/hooks/cache-invalidation';
import { refreshPictureRequests, usePictureFollower, useShowingPicture } from '@/components/picture-follower';
import { PREVIEW_POLL_INTERVAL } from '@/lib/preview-timing';

type PreviewAngle = 'front' | 'quarter' | 'side';
export const previewAngles: PreviewAngle[] = ['front', 'quarter', 'side'];
/** The photo in clothes is drawn on, so it is not one of the angles. */
export type PreviewPhotoKind = PreviewAngle | 'dressed';
type PreviewPhotos = Partial<Record<PreviewPhotoKind, PreviewPhoto>>;
export interface PreviewPhoto { image_url: string; medium_url: string }
export interface OutfitPreview extends PreviewPhoto { created_at: string; stale: boolean; stale_reasons?: ('clothes' | 'person' | 'preferences' | 'unknown')[] }
/** The server's answer: the saved picture, and whether it is drawing one now. */
interface PreviewState { preview: OutfitPreview | null; drawing: boolean; failed?: boolean; /** Reads in a row that failed during the drawing. */ missed?: number }

// About 20 seconds, so that a short network drop does not end a drawing on the screen.
const MISSED_READS = 10;

/** A refusal that asking again cannot change, such as for a deleted outfit. */
function isFinal(error: unknown): boolean {
  return error instanceof ApiError && error.status >= 400 && error.status < 500 && ![401, 408, 425, 429].includes(error.status);
}

function saysDrawing(answer: unknown): boolean {
  return !!answer && typeof answer === 'object' && (answer as { drawing?: unknown }).drawing === true;
}

export function previewErrorCode(error: unknown): string | undefined {
  if (!error || !(error instanceof ApiError) || !error.data || typeof error.data !== 'object') return;
  const detail = (error.data as { detail?: unknown }).detail;
  if (typeof detail === 'string') return detail;
  if (!detail || typeof detail !== 'object') return;
  const { code, error_code } = detail as { code?: unknown; error_code?: unknown };
  return typeof code === 'string' ? code : typeof error_code === 'string' ? error_code : undefined;
}

function checkedPhoto<Value extends PreviewPhoto>(value: Value): Value {
  if (!value || typeof value.image_url !== 'string' || !value.image_url) throw new Error('Invalid photo');
  return value;
}

function checkedPhotos(value: { photos?: PreviewPhotos } & Partial<PreviewPhoto>): PreviewPhotos {
  if (value?.photos && typeof value.photos === 'object' && !Array.isArray(value.photos)) {
    const entries = Object.entries(value.photos);
    if (!entries.length) throw new Error('Invalid photos');
    for (const [kind, photo] of entries) {
      if (kind !== 'dressed' && !previewAngles.includes(kind as PreviewAngle)) throw new Error('Invalid photo kind');
      checkedPhoto(photo);
    }
    return value.photos;
  }
  return { front: checkedPhoto(value as PreviewPhoto) };
}

export function usePreviewPhoto() {
  const { status, data: session } = useSession();
  useSetTokenIfAvailable();
  const client = useQueryClient();
  const query = useQuery({
    queryKey: queryKeys.previewPhoto, retry: false, gcTime: 0, meta: { toastsOwnErrors: true },
    enabled: status !== 'loading',
    queryFn: async () => {
      try { return checkedPhotos(await api.get<{ photos?: PreviewPhotos } & Partial<PreviewPhoto>>('/users/me/preview-photo')); }
      catch (error) {
        if (error instanceof ApiError && error.status === 404 && previewErrorCode(error) === 'NO_PREVIEW_PHOTO') return null;
        throw error;
      }
    },
  });
  const refresh = async () => {
    await client.cancelQueries({ queryKey: queryKeys.outfitPreviews });
    await client.resetQueries({ queryKey: queryKeys.outfitPreviews });
    // Lists hold the address of a preview that may be deleted now.
    invalidateOutfitCaches(client);
    await Promise.all([
      client.invalidateQueries({ queryKey: queryKeys.previewPhoto }),
      client.invalidateQueries({ queryKey: queryKeys.outfitPreviews }),
    ]);
  };
  const upload = useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: async ({ file, angle }: { file: File; angle: PreviewPhotoKind }) => {
      const body = new FormData();
      body.append('image', file);
      const token = session?.accessToken || getAccessToken();
      const response = await fetch(`${API_BASE_PATH}/users/me/preview-photo${angle === 'front' ? '' : `?angle=${angle}`}`, {
        method: 'PUT', body, credentials: 'include',
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      if (!response.ok) throw new ApiError('Photo update failed', response.status, await response.json());
      return checkedPhotos(await response.json());
    },
    onSuccess: refresh,
  });
  const remove = useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: async ({ angle, url, accepted }: { angle: PreviewPhotoKind; url: string; accepted: (changed?: boolean) => void }) => {
      const params = new URLSearchParams({ shown: photoFilename(url) });
      if (angle !== 'front') params.set('angle', angle);
      try { await api.delete(`/users/me/preview-photo?${params}`); }
      catch (error) {
        if (!photoChanged(error)) throw error;
        accepted(true);
        return;
      }
      accepted();
    },
    onSuccess: refresh,
  });
  return { photo: query.data?.front, photos: query.data, loading: query.isPending, pending: upload.isPending || remove.isPending,
    error: query.isError || upload.isError, remove: remove.mutateAsync,
    save: async (file: File, angle: PreviewPhotoKind = 'front') => {
      upload.reset(); remove.reset();
      try { await upload.mutateAsync({ file, angle }); return true; }
      catch { return false; }
    } };
}

function pausePoll(signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const abort = () => { clearTimeout(timer); reject(new Error('Preview cancelled')); };
    const timer = setTimeout(() => { signal.removeEventListener('abort', abort); resolve(); }, PREVIEW_POLL_INTERVAL);
    signal.addEventListener('abort', abort, { once: true });
    if (signal.aborted) abort();
  });
}

function previewDeadline(signal?: AbortSignal) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal?.addEventListener('abort', abort, { once: true });
  if (signal?.aborted) abort();
  const timer = setTimeout(abort, 200_000);
  return { signal: controller.signal, clear: () => { clearTimeout(timer); signal?.removeEventListener('abort', abort); } };
}

/** `itemIds` are the pieces the caller means to see; the server refuses a record that holds others. */
export function useOutfitPreview(outfitId: string, itemIds?: string[], onDrawingSent?: () => void, showing = true, followPieces?: string[]) {
  useSetTokenIfAvailable();
  const follower = usePictureFollower();
  const client = useQueryClient();
  const active = useRef<AbortController | null>(null);
  const pieces = itemIds && [...itemIds].sort();
  const key = pieces ? [...queryKeys.outfitPreview(outfitId), pieces.join()] : queryKeys.outfitPreview(outfitId);
  const asked = pieces ? `?${new URLSearchParams(pieces.map((id) => ['item_ids', id]))}` : '';
  const sent = pieces && { item_ids: pieces };
  const read = async (signal?: AbortSignal): Promise<PreviewState> => {
    try {
      const preview = checkedPhoto(await api.get<OutfitPreview>(`/outfits/${outfitId}/preview${asked}`, { signal }));
      return { preview, drawing: saysDrawing(preview) };
    }
    catch (error) {
      if (error instanceof ApiError && error.status === 404 && ['NO_PREVIEW', 'NO_PREVIEW_PHOTO'].includes(previewErrorCode(error) ?? '')) {
        return { preview: null, drawing: saysDrawing((error.data as { detail?: unknown }).detail) };
      }
      throw error;
    }
  };
  // Also follows a drawing that this page did not start, or started before it was left.
  const load = async (signal?: AbortSignal): Promise<PreviewState> => {
    const before = client.getQueryData<PreviewState>(key);
    let now: PreviewState;
    try { now = await read(signal); }
    catch (error) {
      if (!before?.drawing || signal?.aborted || isFinal(error)) throw error;
      const missed = (before.missed ?? 0) + 1;
      return missed < MISSED_READS ? { ...before, missed } : { preview: before.preview, drawing: false, failed: true, missed };
    }
    if (now.drawing || !(before?.drawing || before?.failed)) return now;
    if (now.preview && now.preview.created_at !== before.preview?.created_at) {
      invalidateOutfitCaches(client, outfitId);
      return now;
    }
    return { ...now, failed: true };
  };
  // A saved note can change the preview preferences.
  const refreshPreferences = () => { void client.invalidateQueries({ queryKey: queryKeys.preferences }); };
  const query = useQuery({
    queryKey: key, queryFn: ({ signal }) => load(signal),
    enabled: Boolean(outfitId),
    refetchInterval: ({ state }) => (state.data?.drawing && !isFinal(state.error) ? PREVIEW_POLL_INTERVAL : false),
    retry: false, gcTime: 0,
    meta: { toastsOwnErrors: true },
  });
  const latestKey = useRef(key);
  latestKey.current = key;
  // After the query, so that only the screens still open ask what became of the drawing.
  useEffect(() => () => {
    if (!active.current) return;
    active.current.abort();
    void client.invalidateQueries({ queryKey: latestKey.current });
  }, [client]);
  // Shared by every screen that shows this outfit.
  const drawKey = queryKeys.drawOutfitPreview(outfitId);
  const beforeDraw = useRef<string | undefined>(undefined);
  const mutation = useMutation({
    mutationKey: drawKey,
    retry: false,
    meta: { toastsOwnErrors: true },
    mutationFn: async ({ regenerate, signal, account, note, comparisonCallId, pose }: { regenerate: boolean; signal: AbortSignal; account: string | undefined; note?: string; comparisonCallId?: string; pose?: PreviewPose }): Promise<PreviewState> => {
      const landed = (preview: OutfitPreview): PreviewState => ({ preview: checkedPhoto(preview), drawing: false });
      const previousCreatedAt = client.getQueryData<PreviewState>(key)?.preview?.created_at;
      let drawing = false;
      if (!regenerate) {
        const saved = await read();
        // The query follows a drawing that already runs; a note cannot join it, so the server refuses that.
        if (saved.drawing && !note?.trim()) return saved;
        if (saved.preview) return landed(saved.preview);
      }
      if (getSessionAccount() !== account) throw new Error('Account changed');
      const request = previewDeadline();
      const requestId = follower?.start(outfitId, followPieces ?? pieces ?? [], previousCreatedAt ?? null);
      onDrawingSent?.();
      const body = regenerate || note?.trim() || pose ? { ...sent, note: note ?? '', ...(comparisonCallId ? { comparison_call_id: comparisonCallId } : {}), ...(pose ? { pose } : {}) } : sent;
      try { return landed(await api.post<OutfitPreview>(`/outfits/${outfitId}/preview${regenerate ? '?regenerate=true' : ''}`, requestId ? { ...body, request_id: requestId } : body, { signal: request.signal })); }
      catch (error) {
        if (signal.aborted) throw error;
        const inProgress = error instanceof ApiError && error.status === 409 && previewErrorCode(error) === 'PREVIEW_IN_PROGRESS';
        const interrupted = (error instanceof ApiError && [504, 524].includes(error.status)) || error instanceof NetworkError || request.signal.aborted;
        if (!inProgress && !interrupted) throw error;
        if (inProgress && note?.trim()) throw error;
      }
      finally { request.clear(); if (requestId) refreshPictureRequests(); }
      const polling = previewDeadline(signal);
      try {
        const deadline = Date.now() + 200_000;
        while (Date.now() < deadline) {
          await pausePoll(polling.signal);
          const { preview: saved, drawing: running } = await read(polling.signal);
          if (saved && (!regenerate || (typeof saved.created_at === 'string' && saved.created_at !== previousCreatedAt))) return landed(saved);
          if (drawing && !running) throw new Error('Preview failed');
          drawing = running;
        }
        throw new Error('Preview timed out');
      }
      finally { polling.clear(); }
    },
    onSuccess: async (state, { signal, note }) => {
      if (note?.trim()) refreshPreferences();
      if (state.drawing || signal.aborted) return;
      // A read from before the picture landed must not take its place.
      await client.cancelQueries({ queryKey: key });
      if (!signal.aborted) { client.setQueryData<PreviewState>(key, state); invalidateOutfitCaches(client, outfitId); }
    },
  });
  const removal = useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: async () => { await api.delete(`/outfits/${outfitId}/preview`); },
    onSuccess: async () => {
      await client.cancelQueries({ queryKey: key });
      client.setQueryData<PreviewState>(key, { preview: null, drawing: false });
      invalidateOutfitCaches(client, outfitId);
    },
  });
  const remove = async () => {
    if (active.current) return false;
    mutation.reset(); removal.reset(); comparison.reset();
    try { await removal.mutateAsync(); return true; }
    catch { return false; }
  };
  const comparison = useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: () => api.post<{ note: string; call_id: string }>(`/outfits/${outfitId}/preview/compare`),
  });
  const compare = async () => {
    if (active.current || comparison.isPending || removal.isPending) return null;
    comparison.reset();
    try { return await comparison.mutateAsync(); }
    catch { return null; }
  };
  const draw = async (regenerate = false, note?: string, comparisonCallId?: string, pose?: PreviewPose) => {
    // Two screens can show one outfit, and each drawing is paid.
    if (active.current || removal.isPending || client.isMutating({ mutationKey: drawKey })) return false;
    removal.reset(); comparison.reset();
    beforeDraw.current = client.getQueryData<PreviewState>(key)?.preview?.created_at;
    client.setQueryData<PreviewState>(key, (state) => (state?.failed ? { ...state, failed: false } : state));
    const controller = new AbortController();
    active.current = controller;
    const cancelRead = () => { void client.cancelQueries({ queryKey: key }); };
    controller.signal.addEventListener('abort', cancelRead, { once: true });
    try { await mutation.mutateAsync({ regenerate, signal: controller.signal, account: getSessionAccount(), note, comparisonCallId, pose }); return true; }
    // A refusal is null: still falsy, and apart from a failure for a caller that has to know.
    catch (error) { return previewErrorCode(error) === 'PREVIEW_REFUSED' ? null : false; }
    finally { controller.signal.removeEventListener('abort', cancelRead); if (active.current === controller) active.current = null; }
  };
  const drawingError = mutation.isError && (!query.data?.preview?.created_at || query.data.preview.created_at === beforeDraw.current);
  const refused = drawingError && previewErrorCode(mutation.error) === 'PREVIEW_REFUSED';
  useEffect(() => {
    if (mutation.isError && query.data?.preview?.created_at && query.data.preview.created_at !== beforeDraw.current) mutation.reset();
  }, [mutation.isError, mutation.reset, query.data?.preview?.created_at]);
  const serverDrawing = !!query.data?.drawing && !isFinal(query.error);
  const drawing = useIsMutating({ mutationKey: drawKey }) > 0 || serverDrawing;
  useShowingPicture(outfitId, showing, { createdAt: query.data?.preview?.created_at ?? null, failed: !!query.data?.failed || drawingError });
  return { preview: query.data?.preview, drawing, serverDrawing, pending: drawing || mutation.isPending || removal.isPending || comparison.isPending, comparisonPending: comparison.isPending, comparisonError: comparison.isError, error: !drawing && (query.isError || !!query.data?.failed || drawingError) && !['NO_PREVIEW_PHOTO', 'PREVIEW_IN_PROGRESS', 'PREVIEW_REFUSED'].includes(previewErrorCode(mutation.error) ?? ''),
    /** The server said that a drawing this screen followed ended without a picture; lost contact does not count. */
    drawingFailed: !drawing && !refused && !!query.data?.failed && !query.data.missed,
    refused,
    resetDraw: mutation.reset,
    refreshPreview: query.refetch,
    conflict: drawingError && previewErrorCode(mutation.error) === 'PREVIEW_IN_PROGRESS',
    missingPhoto: drawingError && previewErrorCode(mutation.error) === 'NO_PREVIEW_PHOTO',
    piecesChanged: [query.error, mutation.error].some((error) => previewErrorCode(error) === 'PREVIEW_PIECES_CHANGED'), draw, remove, compare };
}
