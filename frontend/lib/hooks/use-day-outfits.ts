import { useState } from 'react';
import { useUserProfile, useUserToday } from '@/lib/hooks/use-user';
import type { SuggestRequest } from '@/lib/types';
import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { api, ApiError } from '@/lib/api';
import type { Outfit } from '@/lib/hooks/use-outfits';
import { useSetTokenIfAvailable } from '@/lib/hooks/use-session-token';
import { cancelDaySuggestions, invalidateEveryItemWearCache, invalidateOutfitCaches, invalidateOutfitViews } from '@/lib/hooks/cache-invalidation';
import type { WearReply } from '@/lib/hooks/use-logged-wear';
import { ratingSaves } from './use-history';
import { queryKeys } from '@/lib/hooks/query-keys';

interface DaySuggestion {
  id: string;
  outfit_id: string;
  status: string;
  origin: 'scheduled' | 'on_demand' | 'external' | 'inspiration' | 'manual';
  occasion: string | null;
  suggested_for: string;
  proposed_items: { item_id: string; layer_type: string | null; position: number }[];
}

// What GET /suggestions adds with with_outfits.
export interface SuggestionCard extends DaySuggestion {
  outfit: Outfit;
  outfit_rating: number | null;
}

/** The card of one suggestion: its own pieces and text, with the outfit's rating. */
export function cardOutfit({ outfit, outfit_rating }: SuggestionCard): Outfit & { rating: number | null } {
  return { ...outfit, feedback: null, rating: outfit_rating };
}

/** A suggestion as the day's screens list it. */
export const asDayLook = (row: SuggestionCard) => ({
  suggestionId: row.id,
  origin: row.origin,
  isPlan: isOpenPlan(row),
  outfit: cardOutfit(row),
  /** With any that were deleted since, which `outfit` leaves out. */
  proposed: row.proposed_items,
});

/** A plan for a day that is still open. Build can leave several on one day; the newest counts. */
export const isOpenPlan = ({ origin, status }: Pick<DaySuggestion, 'origin' | 'status'>) =>
  origin === 'manual' && (status === 'suggested' || status === 'viewed');

interface SuggestionWear extends WearReply {
  outfit_id: string;
}

export function useDaySuggestions(date: string, enabled: boolean) {
  useSetTokenIfAvailable();
  return useQuery({
    queryKey: queryKeys.daySuggestions.forDate(date),
    enabled,
    queryFn: async ({ signal }) => {
      const suggestions = await api.get<SuggestionCard[]>('/suggestions', { params: { date, with_outfits: 'true' }, signal });
      return suggestions.filter(({ status }) => status === 'suggested' || status === 'viewed')
        .map(asDayLook);
    },
  });
}

export function useDismissDaySuggestion() {
  useSetTokenIfAvailable();
  const queryClient = useQueryClient();
  return useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: async ({ suggestionId, action, comment }: { suggestionId: string; action: 'not-today' | 'never'; comment?: string }) => {
      // A rating arriving after Never would clear it.
      const saving = action === 'never' ? ratingSaves() : null;
      if (saving) await saving;
      const path = `/suggestions/${suggestionId}/${action}`;
      return comment ? api.post<DaySuggestion>(path, { comment }) : api.post<DaySuggestion>(path);
    },
    onSettled: (_data, _error, { action }) => {
      invalidateOutfitViews(queryClient);
      queryClient.invalidateQueries({ queryKey: queryKeys.learning.all });
      // Never empties trip days and reworks the packing list.
      if (action === 'never') queryClient.invalidateQueries({ queryKey: queryKeys.trips.all });
    },
  });
}

export function useUndoNotToday() {
  useSetTokenIfAvailable();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (suggestionId: string) => api.post<DaySuggestion>(`/suggestions/${suggestionId}/not-today/undo`),
    onSettled: async (_data, error) => {
      if (error && (!(error instanceof ApiError) || ![404, 409].includes(error.status))) return;
      await readDaysAgain(queryClient);
      void queryClient.invalidateQueries({ queryKey: queryKeys.chatCardResult.all });
      void queryClient.invalidateQueries({ queryKey: queryKeys.learning.all });
    },
  });
}

/** Reads the days again. A first read still running is dropped, as the new one would join it and show the old plan. */
async function readDaysAgain(queryClient: QueryClient) {
  await cancelDaySuggestions(queryClient);
  invalidateOutfitViews(queryClient);
}

/** Puts an outfit on a day ahead, in place of what was planned for it. */
export function usePlanOutfit() {
  useSetTokenIfAvailable();
  const queryClient = useQueryClient();
  return useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: (request: { outfitId: string; date: string; suggestionId?: string } | { cardId: number; date: string }) =>
      'cardId' in request
        ? api.post<DaySuggestion>(`/chats/cards/${request.cardId}/plan`)
        : api.post<DaySuggestion>('/suggestions/plan', { outfit_id: request.outfitId, date: request.date, suggestion_id: request.suggestionId }),
    onSettled: () => readDaysAgain(queryClient),
  });
}

/** Takes every plan off a day, as the one under the newest would otherwise take its place. */
export function useRemovePlans() {
  useSetTokenIfAvailable();
  const queryClient = useQueryClient();
  return useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: async (date: string) => {
      const rows = await api.get<DaySuggestion[]>('/suggestions', { params: { date_from: date, date_to: date } });
      // Oldest first, so that the plan on screen stays until the others are gone.
      for (const { id } of rows.filter(isOpenPlan)) await api.post<DaySuggestion>(`/suggestions/${id}/skip`);
    },
    onSettled: () => readDaysAgain(queryClient),
  });
}

export function useLogDayWear() {
  useSetTokenIfAvailable();
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ outfitId, date, itemIds, suggestionId }: { outfitId: string; date: string; itemIds?: string[]; suggestionId?: string }) =>
      suggestionId
        ? api.post<SuggestionWear>(`/suggestions/${suggestionId}/wear`, itemIds ? { item_ids: itemIds } : undefined)
        : api.post<Outfit & WearReply>(`/outfits/${outfitId}/wore`, { date, ...(itemIds ? { item_ids: itemIds } : {}) }),
    onSuccess: () => {
      invalidateOutfitCaches(queryClient);
      queryClient.invalidateQueries({ queryKey: queryKeys.everyOutfit });
      queryClient.invalidateQueries({ queryKey: queryKeys.learning.all });
      invalidateEveryItemWearCache(queryClient);
    },
  });
}

export async function loggedOutfitName(error: unknown): Promise<string | null> {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const detail = (error.data as { detail?: { error_code?: string; existing_ids?: string[] } })?.detail;
  if (detail?.error_code !== 'DAY_LOGGED' || !detail.existing_ids?.[0]) return null;
  const outfit = await api.get<Outfit>(`/outfits/${detail.existing_ids[0]}`);
  return outfit.name || outfit.occasion;
}

export function useDaySelection() {
  const { data: profile } = useUserProfile();
  const today = useUserToday()();
  const [selectedDate, setDate] = useState<string | null>(null);
  return { date: selectedDate ?? today, today, setDate, ready: !!profile };
}

export function useGenerateDayOptions({ toastsOwnErrors = false } = {}) {
  useSetTokenIfAvailable();
  const queryClient = useQueryClient();
  return useMutation({
    meta: { toastsOwnErrors },
    mutationFn: (request: SuggestRequest & { date: string }) =>
      api.post<Outfit[]>('/outfits/suggest-options', request),
    onSuccess: () => invalidateOutfitCaches(queryClient),
  });
}
