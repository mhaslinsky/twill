'use client';

import { useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '@/lib/api';
import { useSetTokenIfAvailable } from '@/lib/hooks/use-session-token';
import { queryKeys } from '@/lib/hooks/query-keys';

export function useChatCardResult<Result>(
  id: number,
  isRunning?: (value: Result | undefined) => boolean,
  isReady?: (value: Result | undefined) => boolean,
) {
  useSetTokenIfAvailable();
  const client = useQueryClient();
  const key = queryKeys.chatCardResult.card(id);
  const result = useQuery({
    queryKey: key,
    queryFn: () => api.get<Result>(`/chats/cards/${id}/result`),
    meta: { toastsOwnErrors: true },
    refetchInterval: ({ state }) => isRunning?.(state.data) ? 2000 : isReady?.(state.data) ? 15000 : false,
  });
  const [pending, setPending] = useState(false);
  const sending = useRef(false);

  async function send(action: 'log' | 'undo', onError: (failure: unknown) => void) {
    if (sending.current) return;
    sending.current = true;
    setPending(true);
    try {
      const saved = await api.post<Result>(`/chats/cards/${id}/${action}`);
      client.setQueryData(key, saved);
      void client.invalidateQueries();
    } catch (failure) {
      onError(failure);
      await result.refetch();
    } finally {
      sending.current = false;
      setPending(false);
    }
  }
  return { result, pending, send };
}
