'use client';

import { useEffect, useState } from 'react';
import Image from 'next/image';
import Link from 'next/link';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslations } from 'next-intl';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { Button } from '@/components/ui/button';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { ApiError } from '@/lib/api';
import { invalidatePrimaryImageQueries } from '@/lib/hooks/cache-invalidation';
import { queryKeys } from '@/lib/hooks/query-keys';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import { useEachById } from '@/lib/hooks/use-trips';
import type { Item } from '@/lib/types';

const actions = ['rotate_left', 'rotate_right', 'remove_background', 'restore_original', 'show_photo', 'show_ai_picture'] as const;
type Action = typeof actions[number];
export type PhotoEditCard = {
  kind: 'photo_edit'; version: 1; item_id: string; action: Action;
  piece_name: string | null; piece_type: string; piece_image_url: string; bg_color?: string;
};
type Result = { result: null } | {
  kind: 'photo_edit'; status: 'started' | 'done' | 'failed' | 'not_started'; item_id: string; wishlist: boolean;
};
type CardError = 'changed' | 'busy' | 'redraw' | 'network';

export function isPhotoEditCard(value: unknown): value is PhotoEditCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.kind === 'photo_edit' && card.version === 1
    && actions.some(action => action === card.action) && typeof card.item_id === 'string'
    && (card.piece_name === null || typeof card.piece_name === 'string')
    && typeof card.piece_type === 'string' && typeof card.piece_image_url === 'string'
    && (card.bg_color === undefined || (typeof card.bg_color === 'string' && /^#[0-9a-f]{6}$/i.test(card.bg_color)));
}

export function ChatPhotoEditCard({ id, card, onClose }: { id: number; card: PhotoEditCard; onClose: () => void }) {
  const chat = useTranslations('dashboard.chat');
  const wardrobe = useTranslations('wardrobe');
  const common = useTranslations('common');
  const typeLabel = useTypeLabel();
  const client = useQueryClient();
  const { result, pending, send } = useChatCardResult<Result>(id, value => !!value && 'status' in value && value.status === 'started');
  const [error, setError] = useState<CardError>();
  const saved = result.data && 'status' in result.data ? result.data : null;
  const stage = saved?.status;
  const retry = !stage || stage === 'not_started';
  const pieces = useEachById<Item>(retry ? [] : [card.item_id], queryKeys.item, '/items', true);
  const imageUrl = retry || !pieces.settled
    ? card.piece_image_url
    : pieces.found.get(card.item_id)?.image_url;

  useEffect(() => {
    if (stage === 'done' || stage === 'failed') {
      void invalidatePrimaryImageQueries(client, card.item_id);
      if (saved?.wishlist) void client.invalidateQueries({ queryKey: queryKeys.considering.all });
    }
  }, [stage, client, card.item_id, saved?.wishlist]);

  const labels: Record<Action, string> = {
    rotate_left: wardrobe('itemDetail.titles.rotateLeft'),
    rotate_right: wardrobe('itemDetail.titles.rotateRight'),
    remove_background: wardrobe('itemDetail.titles.removeBackground'),
    restore_original: chat('photoEditUndo'),
    show_photo: wardrobe('photoRedraw.useOriginal'),
    show_ai_picture: wardrobe('photoRedraw.useRedrawn'),
  };
  const done = {
    rotate_left: wardrobe('itemDetail.actions.imageRotated'),
    rotate_right: wardrobe('itemDetail.actions.imageRotated'),
    remove_background: wardrobe('itemDetail.actions.backgroundRemoved'),
    restore_original: wardrobe('itemDetail.actions.originalRestored'),
    show_photo: chat('photoEditSelected'),
    show_ai_picture: chat('photoEditSelected'),
  };
  const run = async () => {
    setError(undefined);
    await send('log', failure => {
      if (!(failure instanceof ApiError)) return setError('network');
      const detail = failure.data && typeof failure.data === 'object' && 'detail' in failure.data
        ? failure.data.detail : null;
      if (detail === 'Item has a background job in progress') return setError('busy');
      if (detail === 'Photo redraw in progress') return setError('redraw');
      setError([400, 404, 409].includes(failure.status) ? 'changed' : 'network');
    });
  };
  return <ChatCardFrame>
    <p>{labels[card.action]}{card.bg_color && <> ({card.bg_color})</>}</p>
    {imageUrl && <div className="relative h-28 w-36">
      <Image src={imageUrl} alt="" fill className="object-contain" sizes="144px" />
    </div>}
    <p>{card.piece_name || typeLabel(card.piece_type)}</p>
    {retry && error !== 'changed' && <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => void run()}>{common('confirm')}</Button>}
    {stage === 'started' && <p role="status">{wardrobe('ai.removingBackground')}</p>}
    {stage === 'not_started' && error !== 'changed' && <p role="alert">{wardrobe('bulkActions.removeBackgroundError')}</p>}
    {stage === 'failed' && <p role="alert">{wardrobe('ai.backgroundRemovalFailed')}</p>}
    {stage === 'done' && <p>{done[card.action]}</p>}
    {saved && stage === 'done' && <Link
      href={saved.wishlist ? `/dashboard/considering/${encodeURIComponent(card.item_id)}` : `/dashboard/wardrobe?item=${encodeURIComponent(card.item_id)}`}
      onClick={onClose} className="inline-flex min-h-11 items-center underline"
    >{chat('piecePhotoOpen')}</Link>}
    {retry && (error || result.isError) && <p role="alert">{
      error === 'changed' ? chat('actionChanged')
        : error === 'busy' ? chat('photoEditBusy')
          : error === 'redraw' ? wardrobe('photoRedraw.generating') : chat('networkError')
    }</p>}
  </ChatCardFrame>;
}
