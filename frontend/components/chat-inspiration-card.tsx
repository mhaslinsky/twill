'use client';

import { useEffect, useState, type ReactNode } from 'react';
import { useTranslations } from 'next-intl';
import { useQueryClient } from '@tanstack/react-query';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { LookSection } from '@/components/look/inspiration/look-section';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { inspirationErrorKey, type InspirationLook } from '@/lib/hooks/use-inspiration';

export type InspirationCard =
  | { version: 1; kind: 'inspiration_add'; photo_id: string }
  | { version: 1; kind: 'inspiration_delete'; import_id: string; look: InspirationLook; kept_outfit?: boolean };
type Result = { result: null } | { kind: 'inspiration_add'; status: 'running' | 'saved' | 'failed'; matched_outfit?: boolean; error_status?: number } | { kind: 'inspiration_delete'; kept_outfit: boolean };

export function isInspirationCard(value: unknown): value is InspirationCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && (card.kind === 'inspiration_add' && typeof card.photo_id === 'string'
    || card.kind === 'inspiration_delete' && typeof card.import_id === 'string' && !!card.look && typeof card.look === 'object');
}

export function ChatInspirationCard({ id, card, photo, onClose }: { id: number; card: InspirationCard; photo?: ReactNode; onClose: () => void }) {
  const chat = useTranslations('dashboard.chat');
  const inspiration = useTranslations('inspiration');
  const common = useTranslations('common');
  const client = useQueryClient();
  const { result, pending, send } = useChatCardResult<Result>(id, (value) => !!value && 'kind' in value && value.kind === 'inspiration_add' && value.status === 'running');
  const [error, setError] = useState('');
  const done = result.data && 'kind' in result.data ? result.data : null;
  const status = done?.kind === 'inspiration_add' ? done.status : undefined;
  useEffect(() => {
    if (status === 'saved') void client.invalidateQueries();
  }, [client, status]);
  const run = async () => {
    setError('');
    await send('log', (failure) => setError(failure instanceof ApiError
      ? [404, 409].includes(failure.status) ? chat('actionChanged') : inspiration(inspirationErrorKey(failure.status))
      : chat('networkError')));
  };
  return <ChatCardFrame>
    {card.kind === 'inspiration_add' ? <>{photo}<p>{chat('inspirationCost')}</p></> : <>
      {!done && <><LookSection look={card.look} busy={pending} onOpen={onClose} />
        <p>{inspiration('deleteConfirm')}</p><p>{chat('inspirationDeleteFinal')}</p>
        {card.kept_outfit && <p>{chat('inspirationOutfitWillStay')}</p>}</>}
    </>}
    {done ? <>
      <p>{done.kind === 'inspiration_delete' ? chat('inspirationDeleted') : done.status === 'running' ? inspiration('working') : done.status === 'saved' ? inspiration('saved') : chat('inspirationFailed')}</p>
      {done.kind === 'inspiration_add' && done.status === 'failed' && done.error_status && <p>{inspiration(inspirationErrorKey(done.error_status))}</p>}
      {done.kind === 'inspiration_add' && done.matched_outfit && <p>{chat('inspirationMatched')}</p>}
      {done.kind === 'inspiration_delete' && done.kept_outfit && <p>{chat('inspirationOutfitKept')}</p>}
    </> : <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => void run()}>{common('confirm')}</Button>}
    {!done && (result.isError || error) && <p role="alert">{error || chat('networkError')}</p>}
  </ChatCardFrame>;
}
