'use client';

import { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useLocale, useTranslations } from 'next-intl';
import { api, ApiError } from '@/lib/api';
import { useEachById } from '@/lib/hooks/use-trips';
import { queryKeys } from '@/lib/hooks/query-keys';
import { useWearUndone } from '@/lib/hooks/use-undo-wear';
import { useSetTokenIfAvailable } from '@/lib/hooks/use-session-token';
import type { Item } from '@/lib/types';
import { isDay } from '@/components/look/plan/plan-day';
import { usePlanProblem } from '@/components/look/plan/use-plan-problem';
import { ChatCardFrame, ChatCardPieces } from '@/components/chat-card-pieces';
import { UndoSingleWear } from '@/components/undo-single-wear';
import { Button } from '@/components/ui/button';
import { LAUNDRY } from '@/lib/places';

export type LogCard = { version: 1; kind: 'wear' | 'wash'; piece_ids: string[]; day?: string };
type Result = { result: null; day_logged: boolean } | { kind: 'wash' } | {
  kind: 'wear'; outfit_id: string; wear_id: string | null; day: string; undone?: boolean; already_logged?: boolean;
};

export function isLogCard(value: unknown): value is LogCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && (card.kind === 'wash' || (card.kind === 'wear' && typeof card.day === 'string' && isDay(card.day)))
    && Array.isArray(card.piece_ids) && card.piece_ids.length > 0 && card.piece_ids.every((id) => typeof id === 'string');
}

function LoggedWear({ id, result, onClose }: { id: number; result: Extract<Result, { kind: 'wear' }>; onClose: () => void }) {
  const translate = useTranslations('dashboard.chat');
  const client = useQueryClient();
  const undone = useWearUndone(result.wear_id || '', 'complete');
  useEffect(() => {
    if (undone) void client.invalidateQueries({ queryKey: ['chat-card-result', id] });
  }, [client, id, undone]);
  if (result.undone || undone) return <p>{translate('wearUndone')}</p>;
  return <>
    <Link href={`/dashboard/suggest?date=${result.day}`} onClick={onClose} className="inline-flex min-h-11 items-center underline">{translate('wearLogged')}</Link>
    {result.wear_id && result.already_logged === false && <div className="[&_button]:min-h-11"><UndoSingleWear wearId={result.wear_id} outfitId={result.outfit_id} date={result.day} /></div>}
  </>;
}

export function ChatLogCard({ id, card, onClose }: { id: number; card: LogCard; onClose: () => void }) {
  const translate = useTranslations('dashboard.chat');
  const locale = useLocale();
  useSetTokenIfAvailable();
  const problem = usePlanProblem();
  const client = useQueryClient();
  const pieces = useEachById<Item>(card.piece_ids, queryKeys.item, '/items', true);
  const missing = pieces.settled && !pieces.failed && pieces.found.size !== card.piece_ids.length;
  const key = ['chat-card-result', id];
  const result = useQuery({ queryKey: key, queryFn: () => api.get<Result>(`/chats/cards/${id}/result`), meta: { toastsOwnErrors: true } });
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);
  const sending = useRef(false);
  const dayLabel = card.day && new Intl.DateTimeFormat(locale, { weekday: 'long', month: 'short', day: 'numeric', timeZone: 'UTC' }).format(new Date(`${card.day}T12:00:00Z`));

  async function log() {
    if (sending.current) return;
    sending.current = true;
    setPending(true);
    setError('');
    try {
      const saved = await api.post<Result>(`/chats/cards/${id}/log`);
      client.setQueryData(key, saved);
      void client.invalidateQueries();
    } catch (failure) {
      const detail = failure instanceof ApiError ? (failure.data as { detail?: string | { error_code?: string; pieces?: string[] } })?.detail : undefined;
      const names = Array.from(pieces.found.values()).map((piece) => piece.name || piece.type).join(', ');
      const reason = detail === 'Outfit cannot be worn' ? translate('outfitCannotBeWorn')
        : detail === 'Wear date cannot be in the future' ? translate('wearDateInFuture') : problem(failure);
      setError(typeof detail === 'object' && detail?.error_code === 'NOTHING_TO_WASH'
        ? translate('nothingToWash', { pieces: detail.pieces?.join(', ') || names })
        : `${reason} ${translate('couldNotLogPieces', { pieces: names })}`);
    } finally {
      sending.current = false;
      setPending(false);
    }
  }

  return <ChatCardFrame>
    <h3 className="font-semibold">{translate(card.kind === 'wear' ? 'offerWear' : 'offerWash')}</h3>
    {dayLabel && <time dateTime={card.day}>{dayLabel}</time>}
    <ChatCardPieces pieces={Array.from(pieces.found.values())} />
    {missing && <p>{translate('pieceGone')}</p>}
    {result.data && 'kind' in result.data ? result.data.kind === 'wear'
      ? <LoggedWear id={id} result={result.data} onClose={onClose} />
      : <Link href={LAUNDRY} onClick={onClose} className="inline-flex min-h-11 items-center underline">{translate('washLogged')}</Link>
      : <>
        {result.data?.day_logged && <p>{translate('dayAlreadyLogged')}</p>}
        <Button className="min-h-11 w-full" disabled={!result.data || !pieces.settled || !!pieces.failed || missing || pending} onClick={() => void log()}>{translate(card.kind === 'wear' ? 'logWear' : 'logWash')}</Button>
      </>}
    {(result.isError || pieces.failed) && <p role="alert">{translate('networkError')}</p>}
    {error && <p role="alert">{error}</p>}
  </ChatCardFrame>;
}
