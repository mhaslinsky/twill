export const CHAT_CONNECTIONS = '/users/me/chat-connections';
export type ChatConnectionKind = 'own_key' | 'harborwall';

export interface ChatConnectionChoice {
  kind: ChatConnectionKind;
  key_status?: 'saved' | 'no_key' | 'enter_key_again';
  preferred?: boolean;
}

export function newChatConnection(connections: ChatConnectionChoice[]): ChatConnectionKind | undefined {
  const own = connections.find(({ kind }) => kind === 'own_key');
  const harborwall = connections.find(({ kind, key_status }) => kind === 'harborwall' && key_status === 'saved');
  if (harborwall && (harborwall.preferred || own?.key_status !== 'saved')) return 'harborwall';
  return own?.kind;
}
