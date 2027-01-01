'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { useQueryClient } from '@tanstack/react-query';
import { ChatCardFrame, ChatCardPieces } from '@/components/chat-card-pieces';
import { isDay, planPath } from '@/components/look/plan/plan-day';
import { usePlanProblem } from '@/components/look/plan/use-plan-problem';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { cancelDaySuggestions, invalidateOutfitViews } from '@/lib/hooks/cache-invalidation';
import { useDaySuggestions, useLogDayWear, usePlanOutfit } from '@/lib/hooks/use-day-outfits';
import { useUserToday } from '@/lib/hooks/use-user';
import { useSuggestionCards } from '@/lib/hooks/use-wears';

export type DaySuggestionsCard = {
  version: 1;
  kind: 'day_suggestions';
  mode: 'more' | 'new';
  day: string;
  replace_count: number;
};

type Result = { result: null } | ({ may_have_paid: boolean } & (
  | { status: 'running' }
  | { status: 'ready'; suggestion_ids: string[] }
  | { status: 'failed'; reason: 'full' | 'logged' | 'busy' | 'no_location' | 'ai_off'
    | 'nothing_found' | 'day_out_of_range' | 'options_changed' | 'interrupted' | 'failed' }
));

export function isDaySuggestionsCard(value: unknown): value is DaySuggestionsCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'day_suggestions'
    && (card.mode === 'more' || card.mode === 'new')
    && typeof card.day === 'string' && isDay(card.day)
    && typeof card.replace_count === 'number' && Number.isSafeInteger(card.replace_count)
    && card.replace_count >= 0;
}

export function ChatDaySuggestionsCard({ id, card, onClose }: {
  id: number; card: DaySuggestionsCard; onClose: () => void;
}) {
  const chat = useTranslations('dashboard.chat');
  const words = useTranslations('dashboard.chat.daySuggestions');
  const paid = useTranslations('dashboard.chat.paid');
  const suggest = useTranslations('suggest');
  const outfits = useTranslations('outfits');
  const locale = useLocale();
  const today = useUserToday()();
  const client = useQueryClient();
  const { result, pending, send } = useChatCardResult<Result>(
    id, (value) => !!value && 'status' in value && value.status === 'running',
    { invalidateOnSend: false, staleTime: 0 },
  );
  const saved = result.data && 'status' in result.data ? result.data : null;
  const ready = saved?.status === 'ready';
  const options = useSuggestionCards(card.day, ready);
  const day = useDaySuggestions(card.day, ready && card.day >= today);
  const wear = useLogDayWear();
  const plan = usePlanOutfit();
  const planProblem = usePlanProblem();
  const [error, setError] = useState(false);
  const [action, setAction] = useState('');
  const logged = options.data?.some((row) => row.status === 'worn');
  const planned = day.data?.find((look) => look.isPlan);
  const dayLabel = new Intl.DateTimeFormat(locale, {
    weekday: 'long', month: 'short', day: 'numeric', timeZone: 'UTC',
  }).format(new Date(`${card.day}T12:00:00Z`));

  useEffect(() => {
    if (ready) void cancelDaySuggestions(client).then(() => invalidateOutfitViews(client));
  }, [client, ready]);

  const title = card.mode === 'new' ? suggest('options.generateNew') : words('more');
  const failure = saved?.status === 'failed' ? {
    full: words('full'), logged: chat('dayAlreadyLogged'), busy: words('busy'),
    no_location: words('location'), ai_off: suggest('aiOff'), nothing_found: suggest('nothingNew'),
    day_out_of_range: words('date'), options_changed: chat('actionChanged'),
    interrupted: words('interrupted'), failed: outfits('day.generateFailed'),
  }[saved.reason] : null;

  return <ChatCardFrame>
    <h3 className="font-semibold">{title}</h3>
    <time dateTime={card.day}>{dayLabel}</time>
    {!saved && <>
      {card.mode === 'new' && <p>{words('replace', { count: card.replace_count })}</p>}
      <p>{words('cost')}</p>
      <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => {
        setError(false);
        void send('log', () => setError(true));
      }}>{title}</Button>
    </>}
    {saved?.status === 'running' && <p role="status">{suggest('generating')}</p>}
    {failure && <p>{failure}</p>}
    {saved?.status === 'ready' && <>
      <p role="status">{words('ready')}</p>
      {options.data?.filter((row) => saved.suggestion_ids.includes(row.id)).map((row) => {
        const open = row.status === 'suggested' || row.status === 'viewed';
        const input = { outfitId: row.outfit_id, suggestionId: row.id, date: card.day };
        const isPlanned = planned?.outfit.id === row.outfit_id
          && planned.proposed.length === row.proposed_items.length
          && row.proposed_items.every(({ item_id }) =>
            planned.proposed.some((piece) => piece.item_id === item_id));
        return <section key={row.id} className="space-y-2 border-t pt-2">
          <Link href={`/dashboard/outfits/${row.outfit_id}`} onClick={onClose}
            className="inline-flex min-h-11 items-center underline">{row.outfit.name || row.occasion}</Link>
          <ChatCardPieces pieces={row.outfit.items} />
          {isPlanned && <p>{outfits('plan.planned')}</p>}
          {open && !logged && card.day >= today && <div className="flex flex-wrap gap-2">
            {card.day === today && <Button className="min-h-11" disabled={wear.isPending || plan.isPending}
              onClick={() => {
                setAction('');
                wear.mutate(input, { onSuccess: onClose, onError: (error) => setAction(planProblem(error)) });
              }}>{outfits('detail.wearToday')}</Button>}
            {!isPlanned && <Button className="min-h-11" disabled={!day.data || wear.isPending || plan.isPending}
              onClick={() => {
                setAction('');
                plan.mutate(input, { onError: (error) => setAction(planProblem(error)) });
              }}>{outfits('plan.plan')}</Button>}
            {!isPlanned && planned && <p>{chat('replacesPlan')}</p>}
          </div>}
        </section>;
      })}
      <Link href={card.day === today ? '/dashboard' : planPath(card.day)} onClick={onClose}
        className="inline-flex min-h-11 items-center underline">{words('open')}</Link>
    </>}
    {saved && saved.status !== 'running' && <p>{paid(saved.may_have_paid ? 'maybePaid' : 'free')}</p>}
    {((!saved && (result.isError || error)) || options.isError) && <p role="alert">{chat('networkError')}</p>}
    {action && <p role="alert">{action}</p>}
  </ChatCardFrame>;
}
