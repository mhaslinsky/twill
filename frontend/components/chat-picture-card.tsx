'use client';

import { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useTranslations } from 'next-intl';
import { useQueryClient } from '@tanstack/react-query';
import { ChatCardFrame, ChatCardPieces } from '@/components/chat-card-pieces';
import { FramedPicture } from '@/components/look/outfit/picture-frame';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { queryKeys } from '@/lib/hooks/query-keys';
import { useEachById } from '@/lib/hooks/use-trips';
import type { Item } from '@/lib/types';

export type PictureCard = {
  version: 1;
  kind: 'picture';
  piece_ids: string[];
  wish?: string;
  cached_revision?: string;
  small_pieces_differ?: boolean;
};

type Reason = 'no_photo' | 'pieces_changed' | 'already_drawing' | 'too_many'
  | 'outfit_deleted' | 'refused' | 'failed' | 'interrupted';
type Result = { result: null } | ({ kind: 'picture'; may_have_paid: boolean } & (
  | { status: 'running' }
  | { status: 'ready'; image_url: string; medium_url?: string; outfit_id: string; keep_days?: number }
  | { status: 'deleted' | 'redrawn' }
  | { status: 'failed'; reason: Reason }
));

export function isPictureCard(value: unknown): value is PictureCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'picture' && Array.isArray(card.piece_ids)
    && card.piece_ids.every((id) => typeof id === 'string')
    && (card.wish == null || typeof card.wish === 'string')
    && (card.cached_revision == null || typeof card.cached_revision === 'string')
    && (card.small_pieces_differ == null || typeof card.small_pieces_differ === 'boolean');
}

export function ChatPictureCard({ id, card, onClose }: {
  id: number;
  card: PictureCard;
  onClose: () => void;
}) {
  const chat = useTranslations('dashboard.chat');
  const picture = useTranslations('dashboard.chat.picture');
  const paid = useTranslations('dashboard.chat.paid');
  const build = useTranslations('outfits.build');
  const client = useQueryClient();
  const pieces = useEachById<Item>(card.piece_ids, queryKeys.item, '/items', true);
  const { result, pending, send } = useChatCardResult<Result>(
    id,
    (value) => !!value && 'status' in value && value.status === 'running',
    { invalidateOnSend: false, staleTime: 0 },
  );
  const [error, setError] = useState(false);
  const drawn = result.data && 'status' in result.data ? result.data : null;
  const status = drawn?.status;
  const previous = useRef(status);
  useEffect(() => {
    if (previous.current === 'running' && status === 'ready') void client.invalidateQueries();
    previous.current = status;
  }, [client, status]);

  return <ChatCardFrame>
    <h3 className="font-semibold">{picture('title')}</h3>
    <ChatCardPieces pieces={Array.from(pieces.found.values())} />
    {card.small_pieces_differ && <p>{build('otherSmallPieces')}</p>}
    {card.wish && <p className="whitespace-pre-wrap break-words">{card.wish}</p>}
    {!drawn && !card.cached_revision && <>
      <p>{picture('cost')}</p>
      <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => {
        setError(false);
        void send('log', () => setError(true));
      }}>{picture('draw')}</Button>
    </>}
    {drawn?.status === 'running' && <p role="status">{picture('running')}</p>}
    {drawn?.status === 'failed' && <p>{picture(drawn.reason)}</p>}
    {(drawn?.status === 'deleted' || drawn?.status === 'redrawn') && <p>{picture(drawn.status)}</p>}
    {drawn?.status === 'ready' && <>
      <FramedPicture src={drawn.medium_url || drawn.image_url}
        alt={picture('title')} drawn className="mx-auto rounded-lg [--tall:24rem]" />
      {!!drawn.keep_days && <p>{picture('tryExpiry', { days: drawn.keep_days })}</p>}
      <Link href={`/dashboard/outfits/${drawn.outfit_id}`} onClick={onClose}
        className="inline-flex min-h-11 items-center underline">{picture('open')}</Link>
    </>}
    {drawn && drawn.status !== 'running' && <p>{paid(drawn.may_have_paid ? 'maybePaid' : 'free')}</p>}
    {!drawn && (result.isError || error) && <p role="alert">{chat('networkError')}</p>}
  </ChatCardFrame>;
}
