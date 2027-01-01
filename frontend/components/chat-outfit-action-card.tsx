'use client';

import { useState } from 'react';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { ChatCardFrame, ChatCardPieces } from '@/components/chat-card-pieces';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { isDay } from '@/components/look/plan/plan-day';
import { ApiError } from '@/lib/api';
import { useEachById } from '@/lib/hooks/use-trips';
import { queryKeys } from '@/lib/hooks/query-keys';
import { ratingSaves } from '@/lib/hooks/use-history';
import type { Item } from '@/lib/types';

type Action =
  | { kind: 'rate'; outfit_id: string; rating: number }
  | { kind: 'note'; outfit_id: string; wear_id?: string | null; text: string }
  | { kind: 'not_today' | 'remove_plan'; suggestion_id: string; day: string }
  | { kind: 'never'; suggestion_id: string };
export type OutfitActionCard = {
  version: 1; kind: 'outfit_action'; action: Action; outfit_id: string;
  piece_ids: string[]; old_rating?: number | null; old_note?: string | null; wear_day?: string | null;
};
type Result = { result: null } | { kind: 'outfit_action'; action: Action['kind']; undone?: boolean };

export function isOutfitActionCard(value: unknown): value is OutfitActionCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  if (card.version !== 1 || card.kind !== 'outfit_action' || typeof card.outfit_id !== 'string'
    || !Array.isArray(card.piece_ids) || !card.piece_ids.every((id) => typeof id === 'string')
    || !card.action || typeof card.action !== 'object') return false;
  const action = card.action as Record<string, unknown>;
  switch (action.kind) {
    case 'rate': return typeof action.outfit_id === 'string' && typeof action.rating === 'number' && action.rating >= 1 && action.rating <= 5;
    case 'note': return typeof action.outfit_id === 'string' && typeof action.text === 'string';
    case 'not_today': case 'remove_plan': return typeof action.suggestion_id === 'string' && typeof action.day === 'string' && isDay(action.day);
    case 'never': return typeof action.suggestion_id === 'string';
    default: return false;
  }
}

export function ChatOutfitActionCard({ id, card, onClose }: { id: number; card: OutfitActionCard; onClose: () => void }) {
  const translate = useTranslations('dashboard.chat');
  const common = useTranslations('common');
  const dayWords = useTranslations('outfits.day');
  const locale = useLocale();
  const pieces = useEachById<Item>(card.piece_ids, queryKeys.item, '/items', true);
  const missing = pieces.settled && !pieces.failed && pieces.found.size !== card.piece_ids.length;
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const action = card.action;
  const done = result.data && 'kind' in result.data ? result.data : null;
  const date = 'day' in action ? action.day : card.wear_day;
  const day = date && isDay(date) && new Intl.DateTimeFormat(locale, { weekday: 'long', month: 'short', day: 'numeric', timeZone: 'UTC' }).format(new Date(`${date}T12:00:00Z`));
  const run = async (operation: 'log' | 'undo') => {
    setError('');
    if (action.kind === 'never') await ratingSaves();
    await send(operation, (failure) => setError(failure instanceof ApiError && [404, 409].includes(failure.status)
      ? translate(failure.status === 409 ? 'actionChanged' : 'actionUnavailable')
      : translate('networkError')));
  };

  return <ChatCardFrame>
    <h3 className="font-semibold">{translate(`action_${action.kind}`)}</h3>
    {day && <time dateTime={date || undefined}>{day}</time>}
    <ChatCardPieces pieces={Array.from(pieces.found.values())} />
    {missing && <p>{translate('pieceGone')}</p>}
    {action.kind === 'rate' && <>
      {card.old_rating != null && <p>{translate('oldRating', { rating: card.old_rating })}</p>}
      <p>{translate('newRating', { rating: action.rating })}</p>
    </>}
    {action.kind === 'note' && <>
      {card.old_note && <p>{translate('oldNote', { note: card.old_note })}</p>}
      <p>{translate('newNote', { note: action.text })}</p>
    </>}
    {done ? <>
      <p>{translate(done.undone ? 'actionUndone' : `done_${action.kind}`)}</p>
      {action.kind === 'never' && <Link href={`/dashboard/outfits/${card.outfit_id}`} onClick={onClose} className="inline-flex min-h-11 items-center underline">{translate('changeNever')}</Link>}
      {action.kind === 'not_today' && !done.undone && <Button variant="outline" className="min-h-11" disabled={pending} onClick={() => void run('undo')}>{dayWords('undo')}</Button>}
    </> : <Button className="min-h-11 w-full" disabled={!result.data || pending || !pieces.settled || !!pieces.failed || missing} onClick={() => void run('log')}>{common('confirm')}</Button>}
    {(result.isError || pieces.failed || error) && <p role="alert">{error || translate('networkError')}</p>}
  </ChatCardFrame>;
}
