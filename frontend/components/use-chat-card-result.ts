'use client';

import { useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api } from '@/lib/api';
import { useSetTokenIfAvailable } from '@/lib/hooks/use-session-token';
import { queryKeys } from '@/lib/hooks/query-keys';

export function useChatCardResult<Result>(
  id: number,
  isRunning?: (value: Result | undefined) => boolean,
  { invalidateOnSend = true, staleTime }: { invalidateOnSend?: boolean; staleTime?: number } = {},
) {
  useSetTokenIfAvailable();
  const client = useQueryClient();
  const key = queryKeys.chatCardResult.card(id);
  const result = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => api.get<Result>(`/chats/cards/${id}/result`, { signal }),
    meta: { toastsOwnErrors: true },
    ...(staleTime !== undefined && { staleTime }),
    refetchInterval: ({ state }) => isRunning?.(state.data) ? 2000 : false,
  });
  const [pending, setPending] = useState(false);
  const sending = useRef(false);

  async function send(action: 'log' | 'undo', onError: (failure: unknown) => void) {
    if (sending.current) return;
    sending.current = true;
    setPending(true);
    try {
      const saved = await api.post<Result>(`/chats/cards/${id}/${action}`);
      await client.cancelQueries({ queryKey: key, exact: true });
      client.setQueryData(key, saved);
      if (invalidateOnSend) void client.invalidateQueries();
    } catch (failure) {
      onError(failure);
      await result.refetch();
      if (invalidateOnSend) void client.invalidateQueries();
    } finally {
      sending.current = false;
      setPending(false);
    }
  }
  return { result, pending, send };
}
