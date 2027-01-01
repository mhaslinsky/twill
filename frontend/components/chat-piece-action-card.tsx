'use client';

import { useState } from 'react';
import { useTranslations } from 'next-intl';
import { ChatCardFrame, ChatCardPieces } from '@/components/chat-card-pieces';
import { ItemDeleteEffects, type ItemDeletePreview } from '@/components/item-delete-preview';
import { REFUSALS } from '@/components/item-rules';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { useEachById } from '@/lib/hooks/use-trips';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import { queryKeys } from '@/lib/hooks/query-keys';
import type { Item } from '@/lib/types';

type Action =
  | { kind: 'edit'; piece_id: string; changes: Record<string, unknown> }
  | { kind: 'favorite'; piece_id: string; value: boolean }
  | { kind: 'archive' | 'restore' | 'in_the_wash' | 'still_clean' | 'delete'; piece_id: string }
  | { kind: 'add_rule'; piece_id: string; rule_kind: 'with' | 'never'; target_piece_id?: string | null; target_type?: string | null }
  | { kind: 'remove_rule'; piece_id: string; rule_id: string };
export type PieceActionCard = {
  version: 1; kind: 'piece_action'; action: Action;
  old_values: Record<string, unknown>; effects?: Record<string, unknown>; piece_name: string;
};
type Result = { result: null } | { kind: 'piece_action'; action: Action['kind']; combined?: number; split?: number };

export function isPieceActionCard(value: unknown): value is PieceActionCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  if (card.version !== 1 || card.kind !== 'piece_action'
    || !card.action || typeof card.action !== 'object'
    || !card.old_values || typeof card.old_values !== 'object'
    || Array.isArray(card.old_values) || typeof card.piece_name !== 'string') return false;
  const action = card.action as Record<string, unknown>;
  if (typeof action.piece_id !== 'string') return false;
  switch (action.kind) {
    case 'edit': return !!action.changes && typeof action.changes === 'object' && !Array.isArray(action.changes);
    case 'favorite': return typeof action.value === 'boolean';
    case 'archive': case 'restore': case 'in_the_wash': case 'still_clean': return true;
    case 'delete': return Array.isArray((card.old_values as Record<string, unknown>).outfits)
      && Array.isArray((card.old_values as Record<string, unknown>).members)
      && Array.isArray((card.old_values as Record<string, unknown>).images)
      && Array.isArray((card.old_values as Record<string, unknown>).washes)
      && Array.isArray((card.old_values as Record<string, unknown>).history);
    case 'add_rule': return ['with', 'never'].includes(String(action.rule_kind)) && (typeof action.target_piece_id === 'string' || typeof action.target_type === 'string');
    case 'remove_rule': {
      const old = card.old_values as Record<string, unknown>;
      return typeof action.rule_id === 'string' && typeof old.piece_id === 'string' && (old.kind === 'with' || old.kind === 'never');
    }
    default: return false;
  }
}

const labels: Record<string, string> = {
  name: 'name', type: 'type', subtype: 'subtype', brand: 'brand', notes: 'notes',
  primary_color: 'primaryColor', quantity: 'quantity', wash_interval: 'washInterval',
  always_in_preview: 'alwaysInPreview', indoor_only: 'indoorOnly',
  material: 'tagsEditor.material', pattern: 'tagsEditor.pattern', style: 'tagsEditor.style',
  season: 'tagsEditor.season', formality: 'tagsEditor.formality', fit: 'tagsEditor.fit',
  leg_length: 'legLength', sock_height: 'sockHeight', colors: 'colors',
};
const vocabularies: Record<string, string> = {
  type: 'types', subtype: 'subtypes', primary_color: 'colors', colors: 'colors',
  material: 'materials', pattern: 'patterns', style: 'styles', season: 'seasons',
  formality: 'formalities', fit: 'fits', leg_length: 'legLengths', sock_height: 'sockHeights',
};

export function ChatPieceActionCard({ id, card }: { id: number; card: PieceActionCard }) {
  const chat = useTranslations('dashboard.chat');
  const wardrobe = useTranslations('wardrobe');
  const detail = useTranslations('wardrobe.itemDetail');
  const common = useTranslations('common');
  const settings = useTranslations('settings');
  const constants = useTranslations('constants');
  const typeLabel = useTypeLabel();
  const action = card.action;
  const oldOwner = typeof card.old_values.piece_id === 'string' ? card.old_values.piece_id : null;
  let targetId = action.kind === 'add_rule' ? action.target_piece_id : null;
  if (!targetId && oldOwner && oldOwner !== action.piece_id) targetId = oldOwner;
  if (!targetId && typeof card.old_values.target_piece_id === 'string') targetId = card.old_values.target_piece_id;
  const pieces = useEachById<Item>([action.piece_id, ...(targetId ? [targetId] : [])], queryKeys.item, '/items', true);
  const missing = pieces.settled && !pieces.failed && (!pieces.found.has(action.piece_id) || Boolean(targetId && !pieces.found.has(targetId)));
  const targetPiece = targetId ? pieces.found.get(targetId) : undefined;
  const targetType = action.kind === 'add_rule' ? action.target_type : typeof card.old_values.target_type === 'string' ? card.old_values.target_type : null;
  const targetName = targetPiece ? targetPiece.name || typeLabel(targetPiece.type) : targetType ? detail('rules.anyType', { type: typeLabel(targetType) }) : '';
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const done = result.data && 'kind' in result.data ? result.data : null;
  const titles: Record<Action['kind'], string> = {
    edit: detail('actions.editItem'), favorite: wardrobe('favorite'), archive: wardrobe('archive.action'),
    restore: wardrobe('archive.restore'), in_the_wash: detail('actions.putInWash'),
    still_clean: detail('actions.stillClean'),
    add_rule: detail('rules.add'), remove_rule: detail('rules.remove', { name: targetName }),
    delete: detail('actions.deleteConfirm'),
  };
  const completed: Record<Action['kind'], string> = {
    edit: settings('autosave.saved'), favorite: settings('autosave.saved'),
    archive: wardrobe('archive.done'), restore: wardrobe('archive.restored'),
    in_the_wash: detail('actions.putInWashSuccess'), still_clean: detail('actions.stillCleanSuccess'),
    add_rule: settings('autosave.saved'), remove_rule: settings('autosave.saved'),
    delete: detail('actions.deleted'),
  };
  const changes = action.kind === 'favorite' ? { favorite: action.value } : action.kind === 'edit' ? action.changes : {};
  const flattened = Object.entries(changes).flatMap(([field, value]) => field === 'tags' && value && typeof value === 'object'
    ? Object.entries(value as Record<string, unknown>).map(([tag, next]) => ({ field: tag, next, old: (card.old_values.tags as Record<string, unknown> | undefined)?.[tag] }))
    : [{ field, next: value, old: card.old_values[field] }]);
  flattened.push(...Object.entries(card.effects || {}).filter(([field]) => field !== 'clean_count').map(([field, next]) => ({ field, next, old: card.old_values[field] })));
  function display(value: unknown, field: string): string {
    if (value == null && field === 'wash_interval') return detail('washDefault');
    if (value == null || value === '') return detail('tagsEditor.none');
    if (typeof value === 'boolean') return chat(value ? 'preferenceOn' : 'preferenceOff');
    if (Array.isArray(value)) return value.map((entry) => display(entry, field)).join(', ');
    const key = vocabularies[field] ? `${vocabularies[field]}.${value}` : '';
    return key && constants.has(key) ? constants(key) : String(value);
  }
  const old = card.old_values;
  return <ChatCardFrame>
    <h3 className="font-semibold">{titles[action.kind]}</h3>
    <ChatCardPieces pieces={Array.from(pieces.found.values())} />
    {action.kind === 'delete' && done && <p>{card.piece_name}</p>}
    {missing && !(action.kind === 'delete' && done) && <p>{chat('pieceGone')}</p>}
    {pieces.failed && <p role="alert">{chat('networkError')}</p>}
    {flattened.map(({ field, old: before, next }) => <div key={field}>
      <p>{field === 'favorite' ? wardrobe('favorite') : detail(labels[field] || field)}</p>
      <p>{chat('preferenceBefore', { value: display(before, field) })}</p>
      <p>{chat('preferenceAfter', { value: display(next, field) })}</p>
    </div>)}
    {action.kind === 'edit' && 'quantity' in action.changes && typeof card.old_values.clean_count === 'number' && <div>
      <p>{chat('preferenceBefore', { value: wardrobe('cleanCount', { clean: Number(card.old_values.clean_count), total: Number(card.old_values.quantity) }) })}</p>
      <p>{chat('preferenceAfter', { value: wardrobe('cleanCount', { clean: typeof card.effects?.clean_count === 'number' ? card.effects.clean_count : card.old_values.clean_count, total: Number(action.changes.quantity) }) })}</p>
    </div>}
    {action.kind === 'edit' && 'type' in action.changes && <p>{detail('typeChangeWarning')}</p>}
    {action.kind === 'delete' && !done && <>
      <p>{detail('actions.deleteDescription', { name: card.piece_name })}</p>
      <ItemDeleteEffects preview={card.old_values as ItemDeletePreview} pieceId={action.piece_id} />
    </>}
    {(action.kind === 'add_rule' || action.kind === 'remove_rule') && <p>{detail(`rules.${action.kind === 'add_rule' ? action.rule_kind : old.kind}`)} {targetType && targetName}</p>}
    {action.kind === 'remove_rule' && oldOwner !== action.piece_id && targetType && <p>{detail('rules.theirsForType', { type: detail('rules.anyType', { type: typeLabel(targetType) }) })}</p>}
    {done ? <>
      <p>{completed[action.kind]}</p>
      {Boolean(done.combined || done.split) && <p>{detail('actions.outfitsRegrouped', { combined: done.combined || 0, split: done.split || 0 })}</p>}
    </> : <Button className="min-h-11 w-full" disabled={!result.data || pending || !pieces.settled || Boolean(pieces.failed) || missing} onClick={() => {
      setError('');
      void send('log', (failure) => {
        if (!(failure instanceof ApiError)) {
          setError(chat('networkError'));
          return;
        }
        const problem = (failure.data as { detail?: { error_code?: string } })?.detail?.error_code;
        if (problem === 'REGROUP_BUSY') setError(detail('actions.busy'));
        else if (problem === 'INVALID_TAG_VALUE') setError(detail('tagsEditor.invalidValue'));
        else if (problem && REFUSALS[problem]) setError(detail(`rules.refusals.${REFUSALS[problem]}`));
        else if (failure.status === 409) setError(chat('actionChanged'));
        else if (failure.status === 404) setError(chat('actionUnavailable'));
        else setError(chat('networkError'));
      });
    }}>{action.kind === 'delete' ? common('delete') : common('confirm')}</Button>}
    {(result.isError || error) && <p role="alert">{error || chat('networkError')}</p>}
  </ChatCardFrame>;
}
