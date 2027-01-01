'use client';

import { useState } from 'react';
import { useTranslations } from 'next-intl';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';

type WishlistAction = {
  kind: 'bought' | 'passed' | 'restore' | 'edit';
  piece_id: string;
  reason?: string | null;
  changes?: Record<string, string | null>;
};
export type WishlistCard = {
  version: 1; kind: 'wishlist_action'; action: WishlistAction;
  piece_name: string; old_values: Record<string, string | null>;
};
type Result = { result: null } | { kind: 'wishlist_action'; combined?: number };

export function isWishlistCard(value: unknown): value is WishlistCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  if (card.version !== 1 || card.kind !== 'wishlist_action' || typeof card.piece_name !== 'string'
    || !card.old_values || typeof card.old_values !== 'object'
    || !card.action || typeof card.action !== 'object') return false;
  const action = card.action as Record<string, unknown>;
  return typeof action.piece_id === 'string' && ['bought', 'passed', 'restore', 'edit'].includes(String(action.kind))
    && (action.kind !== 'edit' || !!action.changes && typeof action.changes === 'object');
}

export function ChatWishlistCard({ id, card }: { id: number; card: WishlistCard }) {
  const chat = useTranslations('dashboard.chat');
  const common = useTranslations('common');
  const wishlist = useTranslations('wardrobe.considering');
  const detail = useTranslations('wardrobe.itemDetail');
  const settings = useTranslations('settings');
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const done = result.data && 'kind' in result.data ? result.data : null;
  const run = async () => {
    setError('');
    await send('log', (failure) => {
      const data = failure instanceof ApiError ? failure.data as { detail?: { error_code?: string } } : null;
      setError(data?.detail?.error_code === 'REGROUP_BUSY' ? wishlist('busy')
        : failure instanceof ApiError && [404, 409].includes(failure.status) ? chat('actionChanged') : chat('networkError'));
    });
  };
  const fields: Record<string, string> = {
    name: wishlist('name'), notes: detail('notes'), price: wishlist('price'),
    currency: wishlist('currency'), planned_size: wishlist('size'),
  };
  const action = card.action;
  const title = action.kind === 'bought' ? wishlist('buyConfirm') : action.kind === 'passed' ? wishlist('pass')
    : action.kind === 'restore' ? wishlist('restore') : common('save');
  return <ChatCardFrame>
    <h3 className="font-semibold">{title}</h3>
    <p>{card.piece_name}</p>
    {action.reason && <p>{wishlist('reason')}: {action.reason}</p>}
    {Object.entries(action.changes || {}).map(([field, value]) => <div key={field}>
      <p>{fields[field]}</p>
      <p>{chat('preferenceBefore', { value: card.old_values[field] ?? '' })}</p>
      <p>{chat('preferenceAfter', { value: value ?? '' })}</p>
    </div>)}
    {done ? <>
      <p>{action.kind === 'bought' ? wishlist('inWardrobe') : settings('autosave.saved')}</p>
      {Boolean(done.combined) && <p>{wishlist('combined', { count: done.combined! })}</p>}
    </> : <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => void run()}>{common('confirm')}</Button>}
    {!done && (result.isError || error) && <p role="alert">{error || chat('networkError')}</p>}
  </ChatCardFrame>;
}
