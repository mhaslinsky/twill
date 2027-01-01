'use client';

import { useState, type ReactNode } from 'react';
import Link from 'next/link';
import { useTranslations } from 'next-intl';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';

export type PiecePhotoCard = {
  version: 1; kind: 'piece_photo_create'; photo_id: string;
  name?: string; type?: string; color?: string; brand?: string; notes?: string;
};
type Result = { result: null } | { kind: 'piece_photo_create'; status: 'created' | 'duplicate' | 'wishlist_duplicate'; item_id: string };

export function isPiecePhotoCard(value: unknown): value is PiecePhotoCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'piece_photo_create' && typeof card.photo_id === 'string'
    && ['name', 'type', 'color', 'brand', 'notes'].every((field) => card[field] === undefined || typeof card[field] === 'string');
}

export function ChatPiecePhotoCard({ id, card, photo, onClose }: { id: number; card: PiecePhotoCard; photo: ReactNode; onClose: () => void }) {
  const chat = useTranslations('dashboard.chat');
  const detail = useTranslations('wardrobe.itemDetail');
  const common = useTranslations('common');
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const done = result.data && 'kind' in result.data ? result.data : null;
  const fields = [
    [detail('name'), card.name], [detail('type'), card.type], [detail('colors'), card.color],
    [detail('brand'), card.brand], [detail('notes'), card.notes],
  ];
  const run = async () => {
    setError('');
    await send('log', (failure) => setError(failure instanceof ApiError && [404, 409].includes(failure.status)
      ? chat('actionChanged') : chat('networkError')));
  };
  return <ChatCardFrame>
    <p>{chat('piecePhotoTitle')}</p>
    {photo}
    {fields.filter(([, value]) => value).map(([label, value]) => <p key={label}>{label}: {value}</p>)}
    {!done && <><p>{chat('inspirationCost')}</p>
      <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => void run()}>{common('confirm')}</Button></>}
    {done && <><p>{chat(done.status === 'wishlist_duplicate' ? 'piecePhotoWishlistDuplicate' : done.status === 'duplicate' ? 'piecePhotoDuplicate' : 'piecePhotoAdded')}</p>
      <Link href={done.status === 'wishlist_duplicate' ? `/dashboard/considering/${encodeURIComponent(done.item_id)}` : `/dashboard/wardrobe?item=${encodeURIComponent(done.item_id)}`} onClick={onClose} className="inline-flex min-h-11 items-center underline">{chat('piecePhotoOpen')}</Link></>}
    {!done && (result.isError || error) && <p role="alert">{error || chat('networkError')}</p>}
  </ChatCardFrame>;
}
