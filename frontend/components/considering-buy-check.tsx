'use client';

import { useEffect, useRef, useState, type ReactNode } from 'react';
import Link from 'next/link';
import { useTranslations } from 'next-intl';
import { useConsideringBuyCheck, useBuyCheckItems, type BuyCheckSummary } from '@/lib/hooks/use-considering-buy-check';
import { useColorLabel } from '@/lib/hooks/use-translated-constants';
import { Button } from '@/components/ui/button';

const OUTFIT_PREVIEW = 3;

export function buyCheckError(result: BuyCheckSummary | undefined) {
  if (result?.status !== 'error') return null;
  return result.error === 'missing_key' || result.error === 'disabled' ? 'notConfigured' : 'unavailable';
}

export function BuyCheckDetails({ result, itemId, itemName, itemNames, onClose, children }: {
  result: BuyCheckSummary; itemId: string; itemName: string; itemNames: Map<string, string | null | undefined>;
  onClose?: () => void; children?: ReactNode;
}) {
  const t = useTranslations('wardrobe.considering.buyCheck');
  const colorLabel = useColorLabel();
  function reasons(group: 'pluses' | 'minuses' | 'unknowns') {
    const rows = result[group];
    if (!rows.length) return null;
    return <div><h4 className="font-medium">{t(group)}</h4><ul className="space-y-2">
      {rows.map((reason, reasonIndex) => <li key={`${reason.kind}:${reasonIndex}`} className="text-sm">
        <span>{t(reason.kind === 'skip' ? 'skipReason' : reason.kind === 'wrong_size' ? 'wrongSizeReason' : reason.kind === 'duplicate' ? 'duplicateReason' : reason.kind)}</span>
        {reason.citations.map((citation, citationIndex) => <span key={citationIndex} className="block text-muted-foreground">
          {citation.item_id === itemId ? itemName : citation.item_id ? <Link onClick={onClose} className="underline" href={`/dashboard/wardrobe?item=${encodeURIComponent(citation.item_id)}`}>{itemNames.get(citation.item_id) || t('item')}</Link>
            : <Link onClick={onClose} className="underline" href="/dashboard/fit-profile">{t('profile')}</Link>}
          {citation.quote && <>: “{reason.kind === 'avoid_color' ? colorLabel(citation.quote) : citation.quote}”</>}
          {citation.value != null && <>: {citation.value}</>}
        </span>)}
      </li>)}
    </ul></div>;
  }
  return <div role="status" className="space-y-3">
    {result.near_duplicate && <p className="text-sm font-medium">{t('nearDuplicate')}</p>}
    <p className="text-sm font-medium">{result.status === 'scored' ? t('scored', { percentage: result.percentage! }) : t(result.status)}</p>
    {reasons('pluses')}
    {reasons('minuses')}
    {reasons('unknowns')}
    {children}
  </div>;
}

export function ConsideringBuyCheck({ itemId, itemName, disabled }: { itemId: string; itemName: string; disabled?: boolean }) {
  const t = useTranslations('wardrobe.considering.buyCheck');
  const check = useConsideringBuyCheck(itemId);
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const result = check.data;
  const itemNames = useBuyCheckItems(result, itemId);
  const [showAll, setShowAll] = useState(false);
  const ideas = result?.outfits.ideas ?? [];
  const error = check.isError ? 'unavailable' : buyCheckError(result);
  return <section className="min-w-0 space-y-3 break-words rounded-md border p-3" aria-label={t('title')}>
    <div className="flex flex-wrap items-center gap-2">
      <h3 className="text-sm font-semibold">{t('title')}</h3>
      <Button variant="outline" aria-label={t('checkItem', { item: itemName })} disabled={disabled || check.isPending} onClick={() => {
        if (disabled || request.current) return;
        const controller = new AbortController();
        request.current = controller;
        check.reset();
        setShowAll(false);
        check.mutate(controller.signal, { onSettled: () => {
          if (request.current === controller) request.current = null;
        } });
      }}>{t('check')}</Button>
    </div>
    {check.isPending && <p role="status" className="text-sm">{t('loading')}</p>}
    {error && <p role="alert" className="text-sm">{t(error)}</p>}
    {result && !error && <BuyCheckDetails result={result} itemId={itemId} itemName={itemName} itemNames={itemNames}>
      <div className="space-y-2 text-sm"><h4 className="font-medium">{t('outfits')}</h4>
        {result.outfits.status === 'known' ? <>
          <p>{t('outfitCount', { count: result.outfits.count! })}</p>
          <ul className="space-y-1" aria-label={t('outfits')}>{ideas.slice(0, showAll ? undefined : OUTFIT_PREVIEW).map((idea, ideaIndex) => <li key={ideaIndex}>
            {idea.item_ids.filter((id) => id !== itemId).map((id, itemIndex) => <span key={id}>{itemIndex > 0 && ' + '}<Link className="underline" href={`/dashboard/wardrobe?item=${encodeURIComponent(id)}`}>{itemNames.get(id) || t('outfitItem', { number: itemIndex + 1 })}</Link></span>)}
          </li>)}</ul>
          {ideas.length > OUTFIT_PREVIEW && <Button variant="link" className="h-auto p-0" onClick={() => setShowAll(!showAll)}>{t(showAll ? 'showFewerOutfits' : 'showAllOutfits')}</Button>}
          {(showAll || ideas.length <= OUTFIT_PREVIEW) && (result.outfits.pool_truncated || result.outfits.idea_limit_truncated) && <p className="text-muted-foreground">{t('sampled')}</p>}
        </> : <p>{t(result.outfits.status === 'not_applicable' ? 'outfitsNotApplicable' : 'outfitsUnknown')}</p>}
      </div>
    </BuyCheckDetails>}
  </section>;
}
