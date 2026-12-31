import { useMutation, useMutationState, useQueryClient } from '@tanstack/react-query';
import { api, ApiError } from '@/lib/api';
import { cancelDaySuggestions, invalidateEveryItemWearCache, invalidateOutfitCaches } from './cache-invalidation';
import { queryKeys } from './query-keys';
import type { HistoryRow } from './use-history';
import type { Outfit } from './use-outfits';
import { useSetTokenIfAvailable } from './use-session-token';

export type WashedItem = { id: string; name: string | null; washed_at: string };

function washedItems(error: unknown): WashedItem[] | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const detail = (error.data as { detail?: { error_code?: string; items?: unknown } } | null)?.detail;
  if (detail?.error_code !== 'WASH_SINCE_WEAR' || !Array.isArray(detail.items) || !detail.items.length) return null;
  return detail.items.every((item) => item && typeof item.id === 'string' && (item.name === null || typeof item.name === 'string') && typeof item.washed_at === 'string')
    ? detail.items : null;
}

const UNDO_WEAR = ['undo-wear'];

/** Whether this wear is being undone, or has been: true before the wears are read again. */
export function useWearUndone(wearId: string, include: 'pending-and-complete' | 'complete' = 'pending-and-complete') {
  const undos = useMutationState({
    filters: { mutationKey: UNDO_WEAR },
    select: ({ state: { status, variables, data } }) => (variables as { wearId: string } | undefined)?.wearId === wearId
      && ((include === 'pending-and-complete' && status === 'pending') || (status === 'success' && !('washedItems' in (data as object)))),
  });
  return undos.includes(true);
}

export function useUndoWear() {
  useSetTokenIfAvailable();
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: UNDO_WEAR,
    meta: { toastsOwnErrors: true },
    mutationFn: async ({ wearId, washedItemIds }: { outfitId: string; wearId: string; washedItemIds?: string[] }) => {
      try {
        return await api.post<Outfit & { learning_stale: boolean }>(
          `/wears/${wearId}/undo`,
          washedItemIds !== undefined ? { washed_item_ids: washedItemIds } : {},
        );
      } catch (error) {
        const items = washedItems(error);
        if (items) return { washedItems: items };
        throw error;
      }
    },
    onSuccess: async (result, { outfitId, wearId }) => {
      if ('washedItems' in result) return;
      queryClient.setQueryData<HistoryRow[]>(
        queryKeys.outfitWearHistory,
        (rows) => rows?.filter(({ wear }) => wear.id !== wearId),
      );
      await cancelDaySuggestions(queryClient);
      invalidateOutfitCaches(queryClient, outfitId);
      void queryClient.invalidateQueries({ queryKey: queryKeys.everyOutfit });
      queryClient.invalidateQueries({ queryKey: queryKeys.learning.all });
      invalidateEveryItemWearCache(queryClient);
      queryClient.invalidateQueries({ queryKey: queryKeys.washHistory('').slice(0, 1) });
    },
  });
}
