'use client';

import { useState } from 'react';
import Link from 'next/link';
import { useTranslations } from 'next-intl';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { BuyCheckDetails, buyCheckError } from '@/components/considering-buy-check';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { useBuyCheckItems, type BuyCheckSummary } from '@/lib/hooks/use-considering-buy-check';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';

export type BuyCheckCard = {
  version: 1; kind: 'buy_check'; item_id: string; name: string | null; type: string;
};

type Result = { result: null } | ({ may_have_paid: boolean } & (
  | { status: 'running' }
  | { status: 'ready'; answer: BuyCheckSummary }
  | { status: 'failed'; reason: 'piece_unavailable' | 'busy' | 'interrupted' | 'failed' }
));

export function isBuyCheckCard(value: unknown): value is BuyCheckCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'buy_check' && typeof card.item_id === 'string'
    && (card.name === null || typeof card.name === 'string') && typeof card.type === 'string';
}

export function ChatBuyCheckCard({ id, card, onClose }: {
  id: number; card: BuyCheckCard; onClose: () => void;
}) {
  const check = useTranslations('wardrobe.considering.buyCheck');
  const chat = useTranslations('dashboard.chat');
  const typeLabel = useTypeLabel();
  const itemName = card.name || typeLabel(card.type);
  const { result, pending, send } = useChatCardResult<Result>(
    id, value => !!value && 'status' in value && value.status === 'running',
    { invalidateOnSend: false, staleTime: 0 },
  );
  const [error, setError] = useState(false);
  const saved = result.data && 'status' in result.data ? result.data : null;
  const answer = saved?.status === 'ready' ? saved.answer : undefined;
  const itemNames = useBuyCheckItems(answer, card.item_id);
  const checkError = buyCheckError(answer);
  const failure = saved?.status === 'failed' ? {
    piece_unavailable: chat('actionChanged'), busy: chat('daySuggestions.busy'),
    interrupted: chat('daySuggestions.interrupted'), failed: check('unavailable'),
  }[saved.reason] : checkError && check(checkError);

  return <ChatCardFrame>
    <h3 className="font-semibold">{check('title')}</h3>
    <Link href={`/dashboard/considering/${encodeURIComponent(card.item_id)}`} onClick={onClose}
      className="inline-flex min-h-11 items-center underline">{itemName}</Link>
    {!saved && <>
      <p>{chat('buyCheckCost')}</p>
      <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => {
        setError(false);
        void send('log', () => setError(true));
      }}>{check('check')}</Button>
    </>}
    {saved?.status === 'running' && <p role="status">{check('loading')}</p>}
    {failure && <p role="alert">{failure}</p>}
    {answer && !failure && <BuyCheckDetails result={answer} itemId={card.item_id}
      itemName={itemName} itemNames={itemNames} onClose={onClose} />}
    {saved && saved.status !== 'running' && <p>{chat(saved.may_have_paid ? 'paid.maybePaid' : 'paid.free')}</p>}
    {!saved && (result.isError || error) && <p role="alert">{chat('networkError')}</p>}
  </ChatCardFrame>;
}
