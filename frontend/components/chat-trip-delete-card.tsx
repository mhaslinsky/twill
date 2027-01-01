'use client';

import { useState } from 'react';
import { useTranslations } from 'next-intl';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';

export type TripDeleteCard = {
  version: 1; kind: 'trip_delete'; trip_id: string; destination: string;
  start_date: string; end_date: string; planned_days: number; unused_outfits: number;
};
type Result = { result: null } | { kind: 'trip_delete' };

export function isTripDeleteCard(value: unknown): value is TripDeleteCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'trip_delete' && typeof card.trip_id === 'string'
    && typeof card.destination === 'string' && typeof card.start_date === 'string'
    && typeof card.end_date === 'string' && typeof card.planned_days === 'number'
    && typeof card.unused_outfits === 'number';
}

export function ChatTripDeleteCard({ id, card }: { id: number; card: TripDeleteCard }) {
  const chat = useTranslations('dashboard.chat');
  const common = useTranslations('common');
  const trips = useTranslations('trips');
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const done = result.data && 'kind' in result.data;
  const run = async () => {
    setError('');
    await send('log', (failure) => {
      setError(failure instanceof ApiError && [404, 409].includes(failure.status)
        ? chat('actionChanged') : chat('networkError'));
    });
  };
  return <ChatCardFrame>
    <h3 className="font-semibold">{done ? chat('tripDeleted') : trips('deleteConfirm')}</h3>
    <p>{card.destination}</p>
    <p>{card.start_date} - {card.end_date}</p>
    {!done && <>
      <p>{chat('tripDays', { count: card.planned_days })}</p>
      <p>{chat('tripOutfits', { count: card.unused_outfits })}</p>
      <p>{chat('deleteFinal')}</p>
      <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => void run()}>{common('confirm')}</Button>
    </>}
    {!done && (result.isError || error) && <p role="alert">{error || chat('networkError')}</p>}
  </ChatCardFrame>;
}
