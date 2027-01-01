import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useSession } from 'next-auth/react';
import { api, ApiError } from '@/lib/api';
import { queryKeys } from '@/lib/hooks/query-keys';
import { invalidateArchiveViews } from '@/lib/hooks/use-items';
import { applySessionToken, useSetTokenIfAvailable } from '@/lib/hooks/use-session-token';
import type { Item } from '@/lib/types';

export type ClearOutReason = 'doesnt_fit' | 'not_my_style';
export const CLEAR_OUT_OUTCOMES = { keep: 'keep', not_logged: 'iWearIt', saving: 'saving', wear_more: 'wearMore', sell: 'sell', donate: 'donate' } as const;
export interface ClearOutAnswer {
  outcome: keyof typeof CLEAR_OUT_OUTCOMES;
  reason?: ClearOutReason;
}
export interface SavedClearOutAnswer {
  item_id: string;
  answered_at: string;
}
export function clearOutNotice(outcome: ClearOutAnswer['outcome']) {
  return outcome === 'sell' || outcome === 'donate' ? 'archived' : 'saved';
}
export interface ClearOutPiece {
  item: Item;
  added_on: string;
  turned_down: number;
}
export interface ClearOutDeck {
  pieces: ClearOutPiece[];
  total: number;
  log_since: string | null;
  days_logged: number;
}

/** One visit: the pieces are read once and stay until the page is left. */
export function useClearOut() {
  const { status } = useSession();
  useSetTokenIfAvailable();
  return useQuery({
    queryKey: queryKeys.clearOut,
    queryFn: () => api.get<ClearOutDeck>('/clear-out'),
    enabled: status !== 'loading',
    staleTime: Infinity,
    gcTime: 0,
    meta: { toastsOwnErrors: true },
  });
}

// `always`: offline, an answer fails at once. Held back, it would be sent after the page and its Undo are gone.
export function useAnswerClearOut() {
  const queryClient = useQueryClient();
  const { data: session } = useSession();
  return useMutation({
    networkMode: 'always',
    meta: { toastsOwnErrors: true },
    mutationFn: ({ id, answer }: { id: string; answer: ClearOutAnswer }) => {
      applySessionToken(session);
      return api.put<SavedClearOutAnswer>(`/clear-out/${id}`, answer);
    },
    onSettled: (_data, _error, { id }) => {
      invalidateArchiveViews(queryClient, [id]);
      queryClient.invalidateQueries({ queryKey: queryKeys.chatCardResult.all });
    },
  });
}

export function useUndoClearOut() {
  const queryClient = useQueryClient();
  const { data: session } = useSession();
  return useMutation({
    networkMode: 'always',
    meta: { toastsOwnErrors: true },
    mutationFn: ({ item_id, answered_at }: SavedClearOutAnswer) => {
      applySessionToken(session);
      return api.delete(`/clear-out/${item_id}`, { params: { answered_at } });
    },
    onSettled: (_data, error, { item_id }) => {
      if (error instanceof ApiError && error.status === 409) queryClient.invalidateQueries({ queryKey: queryKeys.clearOut });
      invalidateArchiveViews(queryClient, [item_id]);
      queryClient.invalidateQueries({ queryKey: queryKeys.chatCardResult.all });
    },
  });
}
