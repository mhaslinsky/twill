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
  | { kind: 'save'; outfit_id: string; name?: string | null }
  | { kind: 'rename'; outfit_id: string; name: string }
  | { kind: 'change_pieces'; outfit_id: string; piece_ids: string[]; name?: string | null }
  | { kind: 'delete'; outfit_id: string }
  | { kind: 'not_today' | 'remove_plan'; suggestion_id: string; day: string }
  | { kind: 'never'; suggestion_id: string };
export type OutfitActionCard = {
  version: 1; kind: 'outfit_action'; action: Action; outfit_id: string;
  piece_ids: string[]; old_rating?: number | null; old_note?: string | null; wear_day?: string | null;
  old_name?: string | null; wear_count?: number; separates?: boolean;
};
type Result = { result: null } | { kind: 'outfit_action'; action: Action['kind']; outfit_id: string; undone?: boolean; matched_outfit?: boolean; matched_name?: string | null };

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
    case 'save': return typeof action.outfit_id === 'string' && (action.name == null || typeof action.name === 'string');
    case 'rename': return typeof action.outfit_id === 'string' && typeof action.name === 'string';
    case 'change_pieces': return typeof action.outfit_id === 'string' && Array.isArray(action.piece_ids) && action.piece_ids.every((id) => typeof id === 'string') && (action.name == null || typeof action.name === 'string') && (typeof card.separates === 'boolean' || typeof card.wear_count === 'number');
    case 'delete': return typeof action.outfit_id === 'string' && typeof card.wear_count === 'number';
    default: return false;
  }
}

export function ChatOutfitActionCard({ id, card, onClose }: { id: number; card: OutfitActionCard; onClose: () => void }) {
  const translate = useTranslations('dashboard.chat');
  const common = useTranslations('common');
  const dayWords = useTranslations('outfits.day');
  const outfitWords = useTranslations('outfits.new');
  const buildWords = useTranslations('outfits.build');
  const recordWords = useTranslations('outfits.record');
  const locale = useLocale();
  const pieces = useEachById<Item>(card.piece_ids, queryKeys.item, '/items', true);
  const newIds = card.action.kind === 'change_pieces' ? card.action.piece_ids : [];
  const newPieces = useEachById<Item>(newIds, queryKeys.item, '/items', true);
  const missing = pieces.settled && !pieces.failed && pieces.found.size !== card.piece_ids.length;
  const newMissing = newPieces.settled && !newPieces.failed && newIds.some((pieceId) => !card.piece_ids.includes(pieceId) && !newPieces.found.has(pieceId));
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const action = card.action;
  const editAction = ['save', 'rename', 'change_pieces', 'delete'].includes(action.kind);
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
    {action.kind === 'change_pieces' && <p>{translate('oldPieces')}</p>}
    <ChatCardPieces pieces={Array.from(pieces.found.values())} />
    {action.kind === 'change_pieces' && <>
      <p>{translate('newPieces')}</p>
      <ChatCardPieces pieces={Array.from(newPieces.found.values())} />
      {(card.separates ?? ((card.wear_count ?? 0) > 0)) && <p>{buildWords('separates')}</p>}
    </>}
    {(missing || newMissing) && <p>{translate('pieceGone')}</p>}
    {!done?.matched_outfit && (action.kind === 'rename' || action.kind === 'save' || (action.kind === 'change_pieces' && action.name)) && <>
      <p>{translate('oldName', { name: card.old_name || translate('noName') })}</p>
      {action.name && <p>{translate('newName', { name: action.name })}</p>}
    </>}
    {action.kind === 'delete' && <>
      {card.old_name && <p>{card.old_name}</p>}
      <p>{translate('deleteWears', { count: card.wear_count! })}</p>
      <p>{translate('deleteFinal')}</p>
    </>}
    {action.kind === 'rate' && <>
      {card.old_rating != null && <p>{translate('oldRating', { rating: card.old_rating })}</p>}
      <p>{translate('newRating', { rating: action.rating })}</p>
    </>}
    {action.kind === 'note' && <>
      {card.old_note && <p>{translate('oldNote', { note: card.old_note })}</p>}
      <p>{translate('newNote', { note: action.text })}</p>
    </>}
    {done ? <>
      <p>{done.matched_outfit ? translate('matchedOutfit') : action.kind === 'change_pieces' && done.outfit_id !== card.outfit_id
        ? outfitWords('savedSeparately') : translate(done.undone ? 'actionUndone' : `done_${action.kind}`)}</p>
      {done.matched_outfit && <p>{translate('oldName', { name: done.matched_name || translate('noName') })}</p>}
      {action.kind === 'change_pieces' && done.outfit_id !== card.outfit_id && <Link href={`/dashboard/outfits/${done.outfit_id}`} onClick={onClose} className="inline-flex min-h-11 items-center underline">{recordWords('unnamed')}</Link>}
      {action.kind === 'never' && <Link href={`/dashboard/outfits/${card.outfit_id}`} onClick={onClose} className="inline-flex min-h-11 items-center underline">{translate('changeNever')}</Link>}
      {action.kind === 'not_today' && !done.undone && <Button variant="outline" className="min-h-11" disabled={pending} onClick={() => void run('undo')}>{dayWords('undo')}</Button>}
    </> : <Button className="min-h-11 w-full" disabled={!result.data || pending || !pieces.settled || !!pieces.failed || (!editAction && missing) || !newPieces.settled || !!newPieces.failed || newMissing} onClick={() => void run('log')}>{common('confirm')}</Button>}
    {(result.isError || pieces.failed || newPieces.failed || error) && <p role="alert">{error || translate('networkError')}</p>}
  </ChatCardFrame>;
}
