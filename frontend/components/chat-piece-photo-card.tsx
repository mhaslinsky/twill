'use client';

import { useState, type ReactNode } from 'react';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { formatPrice } from '@/components/look/wishlist/wish-tile';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';

export type PiecePhotoCard = {
  version: 1; photo_id: string;
  name?: string; type?: string; color?: string; brand?: string; notes?: string;
} & ({ kind: 'piece_photo_create' } | {
  kind: 'wishlist_photo_create'; price?: string; currency: string; planned_size?: string; source_url?: string;
});
type Result = { result: null } | { kind: PiecePhotoCard['kind']; status: 'created' | 'duplicate' | 'wishlist_duplicate'; item_id: string };

export function isPiecePhotoCard(value: unknown): value is PiecePhotoCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && typeof card.photo_id === 'string'
    && ['name', 'type', 'color', 'brand', 'notes'].every((field) => card[field] === undefined || typeof card[field] === 'string')
    && (card.kind === 'piece_photo_create' || (card.kind === 'wishlist_photo_create'
      && typeof card.currency === 'string'
      && ['price', 'planned_size', 'source_url'].every((field) => card[field] === undefined || typeof card[field] === 'string')));
}

export function ChatPiecePhotoCard({ id, card, photo, onClose }: { id: number; card: PiecePhotoCard; photo: ReactNode; onClose: () => void }) {
  const chat = useTranslations('dashboard.chat');
  const detail = useTranslations('wardrobe.itemDetail');
  const common = useTranslations('common');
  const wishlist = useTranslations('wardrobe.considering');
  const locale = useLocale();
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const done = result.data && 'kind' in result.data ? result.data : null;
  const toWishlist = card.kind === 'wishlist_photo_create';
  const openWishlist = done?.status === 'wishlist_duplicate' || (done?.status === 'created' && toWishlist);
  const fields = [
    [detail('name'), card.name], [detail('type'), card.type], [detail('colors'), card.color],
    [detail('brand'), card.brand], [detail('notes'), card.notes],
    ...(toWishlist ? [
      [wishlist('price'), card.price ? formatPrice(card.price, card.currency, locale) : undefined],
      [wishlist('size'), card.planned_size],
    ] : []),
  ];
  const run = async () => {
    setError('');
    await send('log', (failure) => setError(failure instanceof ApiError && [404, 409].includes(failure.status)
      ? chat('actionChanged') : chat('networkError')));
  };
  return <ChatCardFrame>
    <p>{chat(toWishlist ? 'wishlistPhotoTitle' : 'piecePhotoTitle')}</p>
    {photo}
    {fields.filter(([, value]) => value).map(([label, value]) => <p key={label}>{label}: {value}</p>)}
    {toWishlist && card.source_url && <p className="break-all">{card.source_url}</p>}
    {!done && <><p>{chat('inspirationCost')}</p>
      <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => void run()}>{common('confirm')}</Button></>}
    {done && <><p>{chat(done.status === 'wishlist_duplicate' ? 'piecePhotoWishlistDuplicate' : done.status === 'duplicate' ? 'piecePhotoDuplicate' : toWishlist ? 'wishlistPhotoAdded' : 'piecePhotoAdded')}</p>
      <Link href={openWishlist ? `/dashboard/considering/${encodeURIComponent(done.item_id)}` : `/dashboard/wardrobe?item=${encodeURIComponent(done.item_id)}`} onClick={onClose} className="inline-flex min-h-11 items-center underline">{chat('piecePhotoOpen')}</Link></>}
    {!done && (result.isError || error) && <p role="alert">{error || chat('networkError')}</p>}
  </ChatCardFrame>;
}
