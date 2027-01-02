'use client';

import { useState, type ReactNode } from 'react';
import Image from 'next/image';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { formatPrice } from '@/components/look/wishlist/wish-tile';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { useEachById } from '@/lib/hooks/use-trips';
import { queryKeys } from '@/lib/hooks/query-keys';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import type { Item } from '@/lib/types';

type CreateCard = {
  version: 1; photo_id: string;
  name?: string; type?: string; color?: string; brand?: string; notes?: string;
} & ({ kind: 'piece_photo_create' } | {
  kind: 'wishlist_photo_create'; price?: string; currency: string; planned_size?: string; source_url?: string;
});
type AttachCard = {
  version: 1; kind: 'piece_photo_attach'; photo_id: string; item_id: string;
  purpose: 'extra' | 'primary'; piece_name: string | null; piece_type: string;
  piece_image_url: string; piece_photo_source: 'photo' | 'drawing';
};
export type PiecePhotoCard = CreateCard | AttachCard;
type Result = { result: null } | { kind: CreateCard['kind']; status: 'created' | 'duplicate' | 'wishlist_duplicate'; item_id: string }
  | { kind: 'piece_photo_attach'; purpose: 'extra' | 'primary'; item_id: string };
type CardError = 'changed' | 'action' | 'job' | 'limit' | 'network' | null;
const NOTE_PREVIEW_LENGTH = 300;

export function isPiecePhotoCard(value: unknown): value is PiecePhotoCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  if (card.version !== 1 || typeof card.photo_id !== 'string') return false;
  if (card.kind === 'piece_photo_create' || card.kind === 'wishlist_photo_create') {
    const fields = ['name', 'type', 'color', 'brand', 'notes'];
    if (card.kind === 'wishlist_photo_create') {
      if (typeof card.currency !== 'string') return false;
      fields.push('price', 'planned_size', 'source_url');
    }
    return fields.every(field => card[field] === undefined || typeof card[field] === 'string');
  }
  return card.kind === 'piece_photo_attach' && typeof card.item_id === 'string'
    && (card.purpose === 'extra' || card.purpose === 'primary')
    && (card.piece_name === null || typeof card.piece_name === 'string') && typeof card.piece_type === 'string'
    && typeof card.piece_image_url === 'string' && (card.piece_photo_source === 'photo' || card.piece_photo_source === 'drawing');
}

export function ChatPiecePhotoCard({ id, card, photo, onClose }: { id: number; card: PiecePhotoCard; photo: ReactNode; onClose: () => void }) {
  const chat = useTranslations('dashboard.chat');
  const detail = useTranslations('wardrobe.itemDetail');
  const photoWords = useTranslations('wardrobe.photoViewer');
  const common = useTranslations('common');
  const wishlist = useTranslations('wardrobe.considering');
  const noteWords = useTranslations('wardrobe.considering.page');
  const locale = useLocale();
  const typeLabel = useTypeLabel();
  const pieces = useEachById<Item>(card.kind === 'piece_photo_attach' ? [card.item_id] : [], queryKeys.item, '/items', true);
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState<CardError>(null);
  const [fullNote, setFullNote] = useState(false);
  const done = result.data && 'kind' in result.data ? result.data : null;
  const notes = card.kind !== 'piece_photo_attach' ? card.notes : undefined;
  const noteCharacters = Array.from(notes ?? '');
  const longNote = noteCharacters.length > NOTE_PREVIEW_LENGTH;
  const fields = card.kind !== 'piece_photo_attach' ? [
    [detail('name'), card.name], [detail('type'), card.type], [detail('colors'), card.color],
    [detail('brand'), card.brand],
  ] : [];
  if (card.kind === 'wishlist_photo_create') {
    fields.push(
      [wishlist('price'), card.price ? formatPrice(card.price, card.currency, locale) : undefined],
      [wishlist('size'), card.planned_size],
    );
  }
  const openWishlist = done && done.kind !== 'piece_photo_attach'
    && (done.status === 'wishlist_duplicate' || (done.status === 'created' && card.kind === 'wishlist_photo_create'));
  const missing = card.kind === 'piece_photo_attach' && pieces.settled && !pieces.failed && !pieces.found.has(card.item_id);
  const imageUrl = card.kind === 'piece_photo_attach' && (card.purpose === 'extra' ? pieces.found.get(card.item_id)?.image_url : card.piece_image_url);
  const run = async () => {
    setError(null);
    await send('log', (failure) => {
      const reason = failure instanceof ApiError && failure.data && typeof failure.data === 'object' && 'detail' in failure.data ? failure.data.detail : null;
      setError(failure instanceof ApiError && failure.status === 409 && reason === 'This has changed. Ask again.' ? 'changed'
        : failure instanceof ApiError && failure.status === 409 && card.kind === 'piece_photo_attach' && card.purpose === 'primary' ? 'job'
          : failure instanceof ApiError && [404, 409].includes(failure.status) ? 'action'
            : failure instanceof ApiError && failure.status === 400 && card.kind === 'piece_photo_attach' ? 'limit' : 'network');
    });
  };
  return <ChatCardFrame>
    <p>{chat(card.kind === 'wishlist_photo_create' ? 'wishlistPhotoTitle' : card.kind === 'piece_photo_create' ? 'piecePhotoTitle' : card.purpose === 'primary' ? 'piecePhotoPrimaryTitle' : 'piecePhotoExtraTitle')}</p>
    {photo}
    {card.kind === 'piece_photo_attach' && <><div className="w-36 text-center">
      <div className="relative h-28">{imageUrl && <Image src={imageUrl} alt="" fill className="object-contain" sizes="144px" />}</div>
      <p>{card.piece_name || typeLabel(card.piece_type)}</p>
      {card.purpose === 'primary' && <p>{photoWords(card.piece_photo_source === 'drawing' ? 'redrawn' : 'original')}</p>}
    </div>
      {missing && <p>{chat('pieceGone')}</p>}</>}
    {fields.filter(([, value]) => value).map(([label, value]) => <p key={label}>{label}: {value}</p>)}
    {notes && <>
      <p className="whitespace-pre-wrap break-words">{detail('notes')}: {longNote && !fullNote
        ? `${noteCharacters.slice(0, NOTE_PREVIEW_LENGTH - 1).join('')}…`
        : notes}</p>
      {longNote && <button type="button" className="min-h-11 underline" aria-expanded={fullNote}
        onClick={() => setFullNote(!fullNote)}>{noteWords(fullNote ? 'shortNote' : 'fullNote')}</button>}
    </>}
    {card.kind === 'wishlist_photo_create' && card.source_url && <p className="break-all">{card.source_url}</p>}
    {!done && !(error === 'changed' && card.kind === 'piece_photo_attach' && card.purpose === 'primary') && <>{card.kind !== 'piece_photo_attach' ? <p>{chat('inspirationCost')}</p> : card.purpose === 'primary' && <p>{detail('titles.primaryPhotoEffect')}</p>}
      <Button className="min-h-11 w-full" disabled={!result.data || pending || (card.kind === 'piece_photo_attach' && (!pieces.settled || !!pieces.failed || missing))} onClick={() => void run()}>{common('confirm')}</Button></>}
    {done && <><p>{chat(done.kind === 'piece_photo_attach' ? 'piecePhotoSaved' : done.status === 'wishlist_duplicate' ? 'piecePhotoWishlistDuplicate' : done.status === 'duplicate' ? 'piecePhotoDuplicate' : card.kind === 'wishlist_photo_create' ? 'wishlistPhotoAdded' : 'piecePhotoAdded')}</p>
      <Link href={openWishlist ? `/dashboard/considering/${encodeURIComponent(done.item_id)}` : `/dashboard/wardrobe?item=${encodeURIComponent(done.item_id)}`} onClick={onClose} className="inline-flex min-h-11 items-center underline">{chat('piecePhotoOpen')}</Link></>}
    {!done && (result.isError || pieces.failed || error) && <p role="alert">{error === 'changed' || error === 'action' ? chat('actionChanged') : error === 'job' ? detail('actions.imageReplaceError') : error === 'limit' ? detail('titles.photoLimit') : chat('networkError')}</p>}
  </ChatCardFrame>;
}
