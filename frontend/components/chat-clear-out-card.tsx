'use client';

import { useState } from 'react';
import Link from 'next/link';
import { useTranslations } from 'next-intl';
import { ChatCardFrame, ChatCardPieces } from '@/components/chat-card-pieces';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { useEachById } from '@/lib/hooks/use-trips';
import { queryKeys } from '@/lib/hooks/query-keys';
import { clearOutNotice } from '@/lib/hooks/use-clear-out';
import type { Item } from '@/lib/types';

type Outcome = 'keep' | 'not_logged' | 'saving' | 'wear_more' | 'sell' | 'donate';
type Reason = 'doesnt_fit' | 'not_my_style';
type Answer = { outcome: Outcome; reason: Reason | null };
export type ClearOutCard = Answer & { version: 1; kind: 'clear_out'; item_id: string; old_answer: Answer | null };
type Result = { result: null } | { kind: 'clear_out'; undone?: boolean; changed?: boolean };

const outcomes: Record<Outcome, string> = { keep: 'keep', not_logged: 'iWearIt', saving: 'saving', wear_more: 'wearMore', sell: 'sell', donate: 'donate' };
const reasons: Record<Reason, string> = { doesnt_fit: 'doesntFit', not_my_style: 'notMyStyle' };

function isAnswer(value: unknown): value is Answer {
  if (!value || typeof value !== 'object') return false;
  const answer = value as Record<string, unknown>;
  return typeof answer.outcome === 'string' && Object.hasOwn(outcomes, answer.outcome)
    && (answer.reason == null || typeof answer.reason === 'string' && Object.hasOwn(reasons, answer.reason));
}

export function isClearOutCard(value: unknown): value is ClearOutCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'clear_out' && typeof card.item_id === 'string'
    && (card.old_answer === null || isAnswer(card.old_answer)) && isAnswer(card);
}

export function ChatClearOutCard({ id, card, onClose }: { id: number; card: ClearOutCard; onClose: () => void }) {
  const words = useTranslations('wardrobe.clearOut');
  const chat = useTranslations('dashboard.chat');
  const common = useTranslations('common');
  const day = useTranslations('outfits.day');
  const itemWords = useTranslations('wardrobe.itemDetail');
  const pieces = useEachById<Item>([card.item_id], queryKeys.item, '/items', true);
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const missing = pieces.settled && !pieces.failed && !pieces.found.has(card.item_id);
  const done = result.data && 'kind' in result.data ? result.data : null;
  const describe = (answer: Answer) => [words(outcomes[answer.outcome]), answer.reason && words(reasons[answer.reason])].filter(Boolean).join(' · ');
  const run = async (action: 'log' | 'undo') => {
    setError('');
    await send(action, (failure) => setError(failure instanceof ApiError && [404, 409].includes(failure.status)
      ? chat(failure.status === 404 ? 'pieceGone' : 'actionChanged') : chat('networkError')));
  };
  return <ChatCardFrame>
    <ChatCardPieces pieces={Array.from(pieces.found.values())} />
    {missing && <p>{chat('pieceGone')}</p>}
    {card.old_answer && <p>{chat('earlierAnswer', { answer: describe(card.old_answer) })}</p>}
    <p>{describe(card)}</p>
    {done ? <>
      <p>{done.changed ? chat('actionChanged') : done.undone ? chat('actionUndone') : words(clearOutNotice(card.outcome))}</p>
      {!done.changed && !done.undone && card.outcome === 'wear_more' && <Link href={`/dashboard/suggest?item=${card.item_id}`} onClick={onClose} className="inline-flex min-h-11 items-center underline">{itemWords('titles.suggestOutfit')}</Link>}
      {!done.changed && !done.undone && <Button variant="outline" className="min-h-11" disabled={pending} onClick={() => void run('undo')}>{day('undo')}</Button>}
    </> : <Button className="min-h-11 w-full" disabled={!result.data || pending || !pieces.settled || !!pieces.failed || missing} onClick={() => void run('log')}>{common('confirm')}</Button>}
    {(result.isError || pieces.failed || error) && <p role="alert">{error || chat('networkError')}</p>}
  </ChatCardFrame>;
}
