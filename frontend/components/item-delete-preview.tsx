'use client';

import { useTranslations } from 'next-intl';

export type ItemDeletePreview = {
  token: string;
  outfits: { name: string | null; effect: 'change' | 'delete' }[];
  more_outfits: number;
  photo_count: number;
  history_count: number;
};

export function isItemDeletePreview(value: unknown): value is ItemDeletePreview {
  if (!value || typeof value !== 'object') return false;
  const preview = value as Record<string, unknown>;
  return typeof preview.token === 'string' && Array.isArray(preview.outfits)
    && preview.outfits.every((outfit: Record<string, unknown>) => outfit && typeof outfit === 'object'
      && (outfit.name === null || typeof outfit.name === 'string') && (outfit.effect === 'change' || outfit.effect === 'delete'))
    && ['more_outfits', 'photo_count', 'history_count'].every((key) => typeof preview[key] === 'number' && Number.isInteger(preview[key]) && Number(preview[key]) >= 0);
}

export function ItemDeleteEffects({ preview }: { preview: ItemDeletePreview }) {
  const detail = useTranslations('wardrobe.itemDetail');
  const outfits = useTranslations('outfits');
  return <div className="space-y-1">
    {preview.outfits.map((outfit, index) => <p key={`${index}-${outfit.name}`}>
      {detail(outfit.effect === 'delete' ? 'actions.deleteOutfit' : 'actions.changeOutfit', { name: outfit.name || outfits('record.unnamed') })}
    </p>)}
    {preview.more_outfits > 0 && <p>{detail('actions.moreDeleteOutfits', { count: preview.more_outfits })}</p>}
    <p>{detail('actions.deletePhotos', { count: preview.photo_count })}</p>
    <p>{detail('actions.deleteHistory', { count: preview.history_count })}</p>
  </div>;
}
