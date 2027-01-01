'use client';

import { useTranslations } from 'next-intl';

export type ItemDeletePreview = {
  token: string;
  outfits: { id: string; name: string | null }[];
  members: [string, string][];
  images: string[];
  washes: string[];
  history: string[];
  wears: string[];
};

export function isItemDeletePreview(value: unknown): value is ItemDeletePreview {
  if (!value || typeof value !== 'object') return false;
  const preview = value as Record<string, unknown>;
  return typeof preview.token === 'string' && ['outfits', 'members', 'images', 'washes', 'history', 'wears'].every((key) => Array.isArray(preview[key]));
}

export function ItemDeleteEffects({ preview, pieceId }: { preview: ItemDeletePreview; pieceId: string }) {
  const detail = useTranslations('wardrobe.itemDetail');
  const outfits = useTranslations('outfits');
  return <div className="space-y-1">
    {preview.outfits.map((outfit) => {
      const empty = !preview.members.some(([outfitId, itemId]) => outfitId === outfit.id && itemId !== pieceId);
      return <p key={outfit.id}>{detail(empty ? 'actions.deleteOutfit' : 'actions.changeOutfit', { name: outfit.name || outfits('record.unnamed') })}</p>;
    })}
    <p>{detail('actions.deletePhotos', { count: preview.images.length + 1 })}</p>
    <p>{detail('actions.deleteHistory', { count: preview.washes.length + preview.history.length })}</p>
  </div>;
}
