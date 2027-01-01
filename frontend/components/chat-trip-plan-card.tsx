'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { useQueryClient } from '@tanstack/react-query';
import { ChatCardFrame, ChatCardPieces } from '@/components/chat-card-pieces';
import { isDay } from '@/components/look/plan/plan-day';
import { shiftDay } from '@/components/look/week-strip';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { OCCASION_VALUES } from '@/lib/generated/garment-vocabulary';
import { cancelDaySuggestions } from '@/lib/hooks/cache-invalidation';
import type { Outfit } from '@/lib/hooks/use-outfits';
import { queryKeys } from '@/lib/hooks/query-keys';
import { invalidateTripViews, MAX_TRIP_DAYS, useEachById, type TripRequest } from '@/lib/hooks/use-trips';
import { formatShortDate } from '@/lib/utils';

export type TripPlanCard = TripRequest & { version: 1; kind: 'trip_plan' };

type Result = { result: null }
  | { status: 'running' }
  | { status: 'ready'; days: { date: string; outfit_id: string | null }[] }
  | { status: 'failed'; may_have_paid: boolean; reason: 'ai_off' | 'day_out_of_range'
    | 'trip_overlap' | 'destination_not_found' | 'wardrobe_incomplete' | 'weather_unavailable'
    | 'busy' | 'interrupted' | 'failed' };

export function isTripPlanCard(value: unknown): value is TripPlanCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'trip_plan' && typeof card.destination === 'string'
    && typeof card.start_date === 'string' && isDay(card.start_date)
    && typeof card.end_date === 'string' && isDay(card.end_date)
    && card.end_date >= card.start_date && card.end_date <= shiftDay(card.start_date, MAX_TRIP_DAYS - 1)
    && Array.isArray(card.occasions) && card.occasions.length > 0
    && card.occasions.every((occasion) => OCCASION_VALUES.some((known) => known === occasion));
}

export function ChatTripPlanCard({ id, card, onClose }: {
  id: number; card: TripPlanCard; onClose: () => void;
}) {
  const chat = useTranslations('dashboard.chat');
  const words = useTranslations('dashboard.chat.tripPlan');
  const trips = useTranslations('trips');
  const constants = useTranslations('constants');
  const locale = useLocale();
  const client = useQueryClient();
  const [error, setError] = useState(false);
  const { result, pending, send } = useChatCardResult<Result>(
    id, (value) => !!value && 'status' in value && value.status === 'running',
    { invalidateOnSend: false, staleTime: 0 },
  );
  const saved = result.data && 'status' in result.data ? result.data : null;
  const ready = saved?.status === 'ready';
  const ids = ready ? Array.from(new Set(saved.days.flatMap(({ outfit_id }) => outfit_id ?? []))) : [];
  const { found } = useEachById<Outfit>(ids, queryKeys.outfit, '/outfits', ready);

  useEffect(() => {
    if (ready) void cancelDaySuggestions(client).then(() => invalidateTripViews(client));
  }, [client, ready]);

  const days = [];
  for (let date = card.start_date; date <= card.end_date; date = shiftDay(date, 1)) days.push(date);
  const failure = saved?.status === 'failed' ? {
    ai_off: trips('aiDisabled'), day_out_of_range: words('past'),
    trip_overlap: trips('overlap'), destination_not_found: words('destination'),
    wardrobe_incomplete: words('wardrobe'), weather_unavailable: trips('weatherUnavailable'),
    busy: chat('daySuggestions.busy'), interrupted: words('interrupted'), failed: trips('unavailable'),
  }[saved.reason] : null;

  return <ChatCardFrame>
    <h3 className="break-words font-semibold">{card.destination}</h3>
    <ul className="space-y-2">
      {days.map((date, index) => {
        const outfitId = ready ? saved.days[index]?.outfit_id : null;
        const outfit = outfitId ? found.get(outfitId) : undefined;
        const occasion = constants(`occasions.${card.occasions[index % card.occasions.length]}`);
        return <li key={date}>
          <time dateTime={date}>{formatShortDate(date, locale)}</time>{' · '}{occasion}
          {ready && (outfitId ? <>
            <div><Link className="inline-flex min-h-11 items-center underline"
              href={`/dashboard/outfits/${outfitId}`} onClick={onClose}>{outfit?.name || words('viewOutfit')}</Link></div>
            {outfit && <ChatCardPieces pieces={outfit.items} />}
          </> : <p>{trips('noOutfit')}</p>)}
        </li>;
      })}
    </ul>
    {!saved && <>
      <p>{words('cost', { count: days.length })}</p>
      <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => {
        setError(false);
        void send('log', () => setError(true));
      }}>{trips('plan')}</Button>
      {(error || result.isError) && <p role="alert">{chat('networkError')}</p>}
    </>}
    {saved?.status === 'running' && <p role="status">{trips('planning')}</p>}
    {saved?.status === 'failed' && <>
      <p role="status">{failure}</p>
      <p>{chat(saved.may_have_paid ? 'paid.maybePaid' : 'paid.free')}</p>
    </>}
    {ready && <Link href="/dashboard/trips" onClick={onClose}
      className="inline-flex min-h-11 items-center underline">{trips('title')}</Link>}
  </ChatCardFrame>;
}
