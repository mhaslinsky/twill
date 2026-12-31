'use client';

import { useRef, useState } from 'react';
import Image from 'next/image';
import Link from 'next/link';
import { useSession } from 'next-auth/react';
import { useLocale, useTranslations } from 'next-intl';
import { ApiError } from '@/lib/api';
import { garmentImageUrl } from '@/lib/garment-image';
import { useDaySuggestions, usePlanOutfit } from '@/lib/hooks/use-day-outfits';
import { useEachById } from '@/lib/hooks/use-trips';
import type { ConsideringEntry } from '@/lib/hooks/use-considering';
import { useUserToday } from '@/lib/hooks/use-user';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import { queryKeys } from '@/lib/hooks/query-keys';
import type { Item } from '@/lib/types';
import { usePlanProblem } from '@/components/look/plan/use-plan-problem';
import { isDay, planPath } from '@/components/look/plan/plan-day';
import { Button } from '@/components/ui/button';

export type OutfitCard = {
  version: 1;
  kind: 'outfit';
  day: string;
  name: string;
  reason: string;
  piece_ids: string[];
};

export function isOutfitCard(value: unknown): value is OutfitCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'outfit' && typeof card.day === 'string' && isDay(card.day)
    && typeof card.name === 'string' && typeof card.reason === 'string'
    && Array.isArray(card.piece_ids) && card.piece_ids.length > 0 && card.piece_ids.every((id) => typeof id === 'string');
}

export function ChatOutfitCard({ id, card, onClose }: { id: number; card: OutfitCard; onClose: () => void }) {
  const translate = useTranslations('dashboard.chat');
  const common = useTranslations('common');
  const locale = useLocale();
  const typeLabel = useTypeLabel();
  const { data: session } = useSession();
  const today = useUserToday()();
  const pieces = useEachById<Item>(card.piece_ids, queryKeys.item, '/items', true);
  const purchases = useEachById<ConsideringEntry>(card.piece_ids,
    (itemId) => queryKeys.considering.entry(session?.user?.email, itemId), '/considering', true);
  const day = useDaySuggestions(card.day, true);
  const plan = usePlanOutfit();
  const problem = usePlanProblem();
  const [error, setError] = useState('');
  const sending = useRef(false);
  const current = day.data?.find((look) => look.isPlan);
  const planned = current && current.proposed.length === card.piece_ids.length
    && current.proposed.every((piece) => card.piece_ids.includes(piece.item_id));
  const date = new Date(`${card.day}T12:00:00Z`);
  const dayName = new Intl.DateTimeFormat(locale, { weekday: 'long', timeZone: 'UTC' }).format(date);
  const dayLabel = new Intl.DateTimeFormat(locale, { weekday: 'long', month: 'short', day: 'numeric', timeZone: 'UTC' }).format(date);
  const settled = pieces.settled && purchases.settled;
  const failed = pieces.failed || purchases.failed;
  const available = settled && !failed ? Array.from(pieces.found.values()).filter((piece) =>
    !piece.is_archived && (!purchases.found.has(piece.id) || purchases.found.get(piece.id)?.state === 'bought')) : [];
  const missing = settled && !failed && available.length !== card.piece_ids.length;

  async function save() {
    if (sending.current) return;
    sending.current = true;
    setError('');
    try {
      await plan.mutateAsync({ cardId: id, date: card.day });
    } catch (failure) {
      const detail = failure instanceof ApiError ? (failure.data as { detail?: { error_code?: string; pieces?: string[] } })?.detail : undefined;
      setError(detail?.error_code === 'OUTFIT_PIECES_IN_WASH'
        ? translate('piecesInWash', { pieces: detail.pieces?.join(', ') || '' }) : problem(failure));
    } finally {
      sending.current = false;
    }
  }

  return <article className="space-y-2 rounded-xl border p-3" data-posthog-secret>
    <h3 className="font-semibold">{card.name}</h3>
    <p>{card.reason}</p>
    <time dateTime={card.day}>{dayLabel}</time>
    <div className="grid grid-cols-2 gap-2">
      {available.map((piece) => {
        const src = garmentImageUrl(piece, 'card');
        return <div key={piece.id} className="min-w-0 text-center">
          {src && <div className="relative h-28"><Image src={src} alt={piece.name || typeLabel(piece.type)} fill className="object-contain" sizes="160px" /></div>}
          <p>{piece.name || typeLabel(piece.type)}</p>
        </div>;
      })}
      {missing && <p>{translate('pieceGone')}</p>}
    </div>
    {planned ? <Link href={card.day === today ? '/dashboard' : planPath(card.day)} onClick={onClose} className="inline-flex min-h-11 items-center underline">{translate('planned')}</Link> : card.day >= today ? <>
      {current && <p>{translate('replacesPlan')}</p>}
      <Button className="min-h-11 w-full" disabled={!day.data || !settled || !!failed || missing || plan.isPending} onClick={() => void save()}>{translate('planFor', { day: dayName })}</Button>
    </> : null}
    {failed && <p role="alert">{common('unexpectedError')}</p>}
    {error && <p role="alert">{error}</p>}
  </article>;
}
