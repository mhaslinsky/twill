import { queryOptions } from '@tanstack/react-query';
import { api } from '@/lib/api';

export const CHAT_CONNECTIONS = '/users/me/chat-connections';
export type ChatConnectionKind = 'own_key' | 'harborwall';

export interface ChatConnectionChoice {
  kind: ChatConnectionKind;
  key_status?: 'saved' | 'no_key' | 'enter_key_again';
  preferred?: boolean;
}

type TestStatus = 'address_works_key_not_checked' | 'key_works' | 'key_rejected' | 'address_not_allowed' | 'connection_failed' | 'invalid_models' | 'timeout' | 'no_key' | 'enter_key_again' | 'setup_missing' | 'setup_outdated';

export interface ChatConnection extends ChatConnectionChoice {
  address: string;
  model: string;
  key_status: NonNullable<ChatConnectionChoice['key_status']>;
  test_status: TestStatus | null;
  model_missing: boolean | null;
}

export const chatConnectionsQuery = queryOptions({
  queryKey: ['chat-connections'],
  queryFn: ({ signal }) => api.get<ChatConnection[]>(CHAT_CONNECTIONS, { signal }),
  meta: { toastsOwnErrors: true },
  retry: false,
  staleTime: 0,
});

export function newChatConnection(connections: ChatConnectionChoice[]): ChatConnectionKind | undefined {
  const own = connections.find(({ kind }) => kind === 'own_key');
  const harborwall = connections.find(({ kind, key_status }) => kind === 'harborwall' && key_status === 'saved');
  if (harborwall && (harborwall.preferred || own?.key_status !== 'saved')) return 'harborwall';
  return own?.kind;
}
