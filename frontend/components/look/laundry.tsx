'use client';

import { useCallback, useEffect, useState, type ReactNode } from 'react';
import Image from 'next/image';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { ItemPicker } from '@/components/shared/item-picker';
import { PieceCaption } from '@/components/look/piece-caption';
import { clothesClass, CUT_OUT, PiecePlate } from '@/components/look/tile';
import { SettingsScreen } from '@/components/settings/settings-screen';
import { garmentImageUrl } from '@/lib/garment-image';
import { ITEM_ROLE } from '@/lib/generated/garment-vocabulary';
import { useItemPages, useItems, useLaundryDone, usePutInWash } from '@/lib/hooks/use-items';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import { LAUNDRY, MORE } from '@/lib/places';
import type { Item, ItemFilter } from '@/lib/types';
import { cn, formatDate } from '@/lib/utils';

const IN_WASH = { in_wash: true };
const WORN = { worn_since_wash: true };
const NEVER = 999;
const itemType = (item: Item) => (item.type ?? '').trim().toLowerCase();
const canAdd = (item: Item) => !item.needs_wash && item.clean_count > 0 && itemType(item) !== 'glasses';
const due = (item: Item) => item.effective_wash_interval === NEVER ? -1 : item.wears_since_wash / item.effective_wash_interval;

function useLaundryList(filters: ItemFilter) {
  const [pages, setPages] = useState(1);
  const list = useItemPages(filters, pages);
  const more = list.hasMore && list.loadedPages === pages;
  useEffect(() => {
    if (more && !list.isFetching && !list.isError) setPages(pages + 1);
  }, [more, list.isFetching, list.isError, pages]);
  return { ...list, loading: list.isLoading || list.loadedPages < pages || more };
}

function Piece({ item, name, extra, children }: { item: Item; name: string; extra?: string; children: ReactNode }) {
  const image = garmentImageUrl(item, 'card');
  return (
    <li className="flex min-w-0 flex-wrap items-center justify-between gap-x-4 gap-y-1 border-b py-2">
      <Link href={`/dashboard/wardrobe?item=${encodeURIComponent(item.id)}`} aria-label={name}
        className="flex min-w-0 flex-1 items-center gap-3">
        <PiecePlate className="size-14 shrink-0" picture={image && (
          <Image src={image} alt="" fill sizes="56px" className={cn(clothesClass(image), CUT_OUT, '!p-1')} />
        )} />
        <PieceCaption name={name} extra={extra} />
      </Link>
      {children}
    </li>
  );
}

export function Laundry() {
  const t = useTranslations('wardrobe.laundry');
  const wardrobe = useTranslations('wardrobe');
  const common = useTranslations('common');
  const locale = useLocale();
  const typeLabel = useTypeLabel();
  const wash = useLaundryList(IN_WASH);
  const worn = useLaundryList(WORN);
  const mark = useLaundryDone();
  const put = usePutInWash();
  const [choices, setChoices] = useState<Record<string, boolean>>({});
  const [picker, setPicker] = useState(false);
  const [picked, setPicked] = useState<Set<string>>(() => new Set());
  const [notice, setNotice] = useState<{ count: number } | 'washError' | 'addError' | null>(null);
  const [adding, setAdding] = useState(false);
  const canPick = useCallback((item: Item) => {
    const current = wash.items.find((dirty) => dirty.id === item.id);
    return canAdd(current ?? item);
  }, [wash.items]);
  const selected = (item: Item) => choices[item.id] ?? ITEM_ROLE[itemType(item)] !== 'footwear';
  const checkedIds = wash.items.filter(selected).map((item) => item.id);
  const ordered = [...worn.items].sort((first, second) =>
    due(second) - due(first) || (second.last_worn_at ?? '').localeCompare(first.last_worn_at ?? ''),
  );
  const name = (item: Item) => item.name || typeLabel(item.type);

  async function add(ids: string[]) {
    setAdding(true);
    setNotice(null);
    try {
      for (const id of ids) {
        await put.mutateAsync(id);
        setPicked((previous) => {
          const remaining = new Set(previous);
          remaining.delete(id);
          return remaining;
        });
      }
      setPicker(false);
    } catch {
      setNotice('addError');
    } finally {
      setAdding(false);
    }
  }

  const error = typeof notice === 'string' ? (
    <p role="alert" className="text-destructive">
      {notice === 'washError' ? t('washError') : wardrobe('itemDetail.actions.putInWashError')}
    </p>
  ) : null;

  return (
    <SettingsScreen place="laundry" back={MORE}>
      {(wash.isError || worn.isError) ? <p role="alert">{t('loadError')}</p> :
        (wash.loading || worn.loading) ? <p role="status">{common('loading')}</p> : (
          <>
            <section className="space-y-2">
              <h2 className="font-title text-lg">{t('inWash')}</h2>
              {wash.items.length === 0 ? <p>{t('empty')}</p> : (
                <ul>
                  {wash.items.map((item) => (
                    <Piece key={item.id} item={item} name={name(item)}
                      extra={item.quantity > 1 ? t('cleanCount', { count: item.clean_count, total: item.quantity }) : undefined}>
                      <label className="flex size-11 items-center justify-center">
                        <input type="checkbox" className="size-5 accent-primary" aria-label={name(item)}
                          checked={selected(item)} disabled={mark.isPending}
                          onChange={(event) => setChoices({ ...choices, [item.id]: event.target.checked })} />
                      </label>
                    </Piece>
                  ))}
                </ul>
              )}
              <Button className="min-h-11" disabled={checkedIds.length === 0 || mark.isPending} onClick={() => {
                setNotice(null);
                mark.mutate(checkedIds, {
                  onSuccess: (result) => setNotice({ count: result.washed_ids.length }),
                  onError: () => setNotice('washError'),
                });
              }}>{t('markWashed', { count: checkedIds.length })}</Button>
              {notice && typeof notice === 'object' && <p role="status">{t('washed', notice)}</p>}
              {!picker && error}
            </section>
            <section className="space-y-2">
              <h2 className="font-title text-lg">{t('wornSinceWash')}</h2>
              {ordered.length === 0 ? <p>{t('noneWorn')}</p> : (
                <ul>
                  {ordered.map((item) => (
                    <Piece key={item.id} item={item} name={name(item)} extra={t('wears', { count: item.wears_since_wash })}>
                      {item.last_worn_at && <span className="text-sm text-muted-foreground">{formatDate(item.last_worn_at, locale)}</span>}
                      <Button variant="outline" className="min-h-11" disabled={adding}
                        onClick={() => void add([item.id])}>{wardrobe('itemDetail.actions.putInWash')}</Button>
                    </Piece>
                  ))}
                </ul>
              )}
            </section>
            <Button variant="outline" className="min-h-11 justify-self-start" disabled={adding} onClick={() => {
              setNotice(null);
              setPicked(new Set());
              setPicker(true);
            }}>{t('addPieces')}</Button>
            <Dialog open={picker} onOpenChange={(open) => !adding && setPicker(open)}>
              <DialogContent>
                <DialogTitle>{t('addPieces')}</DialogTitle>
                <ItemPicker hideNeedsWash={false} canPick={canPick} selectedIds={picked} onToggle={(item) => {
                  if (!adding) setPicked((previous) => {
                    const next = new Set(previous);
                    if (next.has(item.id)) next.delete(item.id);
                    else next.add(item.id);
                    return next;
                  });
                }} />
                {error}
                <Button className="min-h-11" disabled={adding || picked.size === 0}
                  onClick={() => void add(Array.from(picked))}>{wardrobe('itemDetail.actions.putInWash')}</Button>
              </DialogContent>
            </Dialog>
          </>
        )}
    </SettingsScreen>
  );
}

export function ClosetLaundryLink() {
  const t = useTranslations('wardrobe.laundry');
  const { data, isError } = useItems(IN_WASH, 1, 1);
  if (isError || !data?.total) return null;
  return <Link href={LAUNDRY} className="inline-flex min-h-11 items-center text-sm text-muted-foreground hover:underline">
    {t('closetCount', { count: data.total })}
  </Link>;
}
