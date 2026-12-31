'use client';

import { useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslations } from 'next-intl';
import { FIELD, SELECT_BOX, SettingsPart, SettingsRow, WORD_BUTTON } from '@/components/settings/rows';
import type { Saves } from '@/components/settings/settings-screen';
import { Input } from '@/components/ui/input';
import { api, ApiError } from '@/lib/api';
import { CHAT_CONNECTIONS, chatConnectionsQuery, newChatConnection, type ChatConnection as Connection, type ChatConnectionKind } from '@/lib/chat-connections';
import { cn } from '@/lib/utils';

type ErrorMessage = 'load' | 'save' | 'test' | 'remove' | 'invalid_address' | 'invalid_model' | 'invalid_key' | 'key_storage_unavailable' | 'connection_changed' | 'download';
type ErrorAction = 'load' | 'save' | 'test' | 'remove';
type FormError = { action: ErrorAction; message: ErrorMessage };

const HARBORWALL_CONNECTION = `${CHAT_CONNECTIONS}/harborwall`;

function actionError(error: unknown, fallback: ErrorMessage): ErrorMessage {
  if (error instanceof ApiError) {
    switch (error.message) {
      case 'invalid_address':
      case 'invalid_model':
      case 'invalid_key':
      case 'key_storage_unavailable':
      case 'connection_changed':
        return error.message;
    }
  }
  return fallback;
}

export function ChatSettings({ onSaves }: { onSaves?: (saves: Saves) => void }) {
  const translate = useTranslations('settings.chat');
  const { data: connections, isError: failed, refetch } = useQuery(chatConnectionsQuery);
  const queryClient = useQueryClient();
  const [ownSaves, setOwnSaves] = useState<Saves>({ busy: false, failed: false });
  const [harborwallSaves, setHarborwallSaves] = useState<Saves>({ busy: false, failed: false });
  const [choosing, setChoosing] = useState(false);
  const [choiceFailed, setChoiceFailed] = useState(false);
  const own = connections?.find(({ kind }) => kind === 'own_key') ?? null;
  const harborwall = connections?.find(({ kind }) => kind === 'harborwall') ?? null;

  useEffect(() => {
    onSaves?.({
      busy: ownSaves.busy || harborwallSaves.busy || choosing,
      failed: ownSaves.failed || harborwallSaves.failed || choiceFailed,
      unsaved: ownSaves.unsaved || harborwallSaves.unsaved,
    });
  }, [onSaves, ownSaves, harborwallSaves, choosing, choiceFailed]);

  function update(kind: ChatConnectionKind, next: Connection | null) {
    void queryClient.cancelQueries(chatConnectionsQuery);
    queryClient.setQueryData(chatConnectionsQuery.queryKey, (previous) => {
      const remaining = (previous ?? []).filter((item) => item.kind !== kind);
      if (!next) return remaining;
      const prior = previous?.find((item) => item.kind === kind);
      return [...remaining, { ...next, preferred: prior?.preferred ?? next.preferred }];
    });
  }

  async function choose(kind: ChatConnectionKind) {
    setChoosing(true);
    setChoiceFailed(false);
    try {
      await api.patch(`${HARBORWALL_CONNECTION}/preference`, { kind });
      await queryClient.cancelQueries(chatConnectionsQuery);
      queryClient.setQueryData(chatConnectionsQuery.queryKey, (previous) => previous?.map((item) => item.kind === 'harborwall'
        ? { ...item, preferred: kind === 'harborwall' } : item));
    } catch { setChoiceFailed(true); }
    finally { setChoosing(false); }
  }

  if (!connections) return <SettingsPart title={translate('title')}>
    {failed ? <button type="button" className={WORD_BUTTON} onClick={() => void refetch()}>{translate('retry')}</button>
      : <p className="py-3 text-sm">{translate('loading')}</p>}
    {failed && <p role="alert" className="pt-2 text-sm text-danger">{translate('errors.load')}</p>}
  </SettingsPart>;

  return <>
    <ConnectionForm kind="own_key" connection={own} onChange={update} onSaves={setOwnSaves} reload={refetch} />
    {harborwall && <ConnectionForm kind="harborwall" connection={harborwall} onChange={update} onSaves={setHarborwallSaves} reload={refetch}>
      {own?.key_status === 'saved' && harborwall.key_status === 'saved' && <SettingsRow label={translate('harborwall.newChats')} htmlFor="chat-connection-choice">
        <select id="chat-connection-choice" className={SELECT_BOX} value={newChatConnection(connections)}
          disabled={choosing || ownSaves.busy || harborwallSaves.busy} onChange={(event) => void choose(event.target.value === 'harborwall' ? 'harborwall' : 'own_key')}>
          <option value="harborwall">{translate('harborwall.name')}</option>
          <option value="own_key">{translate('harborwall.ownKey')}</option>
        </select>
      </SettingsRow>}
      {choiceFailed && <p role="alert" className="pt-2 text-sm text-danger">{translate('errors.save')}</p>}
    </ConnectionForm>}
  </>;
}

function ConnectionForm({ kind, connection, onChange, onSaves, reload, children }: {
  kind: ChatConnectionKind;
  connection: Connection | null;
  onChange: (kind: ChatConnectionKind, next: Connection | null) => void;
  onSaves: (saves: Saves) => void;
  reload: ReturnType<typeof useQuery<Connection[]>>['refetch'];
  children?: React.ReactNode;
}) {
  const translate = useTranslations('settings.chat');
  const chatError = useTranslations('dashboard.chat.errors');
  const harborwall = kind === 'harborwall';
  const endpoint = `${CHAT_CONNECTIONS}/${kind}`;
  const [address, setAddress] = useState(connection?.address ?? '');
  const [model, setModel] = useState(connection?.model ?? '');
  const [key, setKey] = useState('');
  const [pending, setPending] = useState<'save' | 'test' | 'remove' | 'download' | 'reload' | null>(null);
  const [error, setError] = useState<FormError | null>(null);
  const busy = pending !== null;
  const unsaved = address !== (connection?.address ?? '') || model !== (connection?.model ?? '') || key !== '';
  const saving = pending === 'save' || pending === 'remove';
  const failed = error?.action === 'save' || error?.action === 'remove';
  const current = connection !== null && key === '' && (harborwall || (address === connection.address && model === connection.model));

  useEffect(() => { onSaves?.({ busy: saving, failed, unsaved }); }, [onSaves, saving, failed, unsaved]);

  const load = async (notice: FormError) => {
    try {
      const { data: connections } = await reload({ throwOnError: true });
      const current = connections?.find((item) => item.kind === kind) ?? null;
      setAddress(current?.address ?? '');
      setModel(current?.model ?? '');
      setError(notice);
    } catch {
      setError({ action: notice.action, message: 'load' });
    }
  };

  const reportError = async (failure: unknown, action: Exclude<ErrorAction, 'load'>) => {
    const notice = { action, message: actionError(failure, action) };
    setError(notice);
    if (notice.message === 'connection_changed') await load(notice);
  };

  async function retryLoad(notice: FormError) {
    setPending('reload');
    try { await load({ ...notice, message: 'connection_changed' }); }
    finally { setPending(null); }
  }

  const save = async () => {
    setPending('save');
    setError(null);
    try {
      const saved = await api.put<Connection>(endpoint, harborwall ? { key } : { address, model, ...(key ? { key } : {}) });
      onChange(kind, saved);
      setAddress(saved.address);
      setModel(saved.model);
      setKey('');
    } catch (error) {
      await reportError(error, 'save');
    } finally {
      setPending(null);
    }
  };

  const test = async () => {
    setPending('test');
    setError(null);
    if (connection) onChange(kind, { ...connection, test_status: null, model_missing: null });
    try {
      onChange(kind, await api.post<Connection>(`${endpoint}/test`));
    } catch (error) {
      await reportError(error, 'test');
    } finally {
      setPending(null);
    }
  };

  const remove = async (onlyKey: boolean) => {
    setPending('remove');
    setError(null);
    try {
      await api.delete(`${endpoint}${onlyKey ? '/key' : ''}`);
      if (onlyKey && connection) {
        onChange(kind, { ...connection, key_status: 'no_key', test_status: null, model_missing: null });
      } else {
        onChange(kind, null);
        setAddress('');
        setModel('');
        setKey('');
      }
    } catch (error) {
      await reportError(error, 'remove');
    } finally {
      setPending(null);
    }
  };

  async function download() {
    setPending('download');
    setError(null);
    try {
      await api.download(`${endpoint}/setup`);
    } catch { setError({ action: 'load', message: 'download' }); }
    finally { setPending(null); }
  }

  const result = connection?.test_status;
  const showResult = current && connection.key_status !== 'enter_key_again' && pending !== 'test';
  const resultMessage = result === 'setup_missing' ? chatError('setup_missing')
    : result === 'setup_outdated' ? translate('harborwall.outdated')
    : harborwall && (result === 'address_not_allowed' || result === 'connection_failed' || result === 'timeout')
      ? chatError('harborwall_unreachable') : result && translate(`results.${result}`);
  return (
    <SettingsPart title={translate(harborwall ? 'harborwall.name' : 'title')}>
      {harborwall ? <SettingsRow label={translate('address')}>
        <span className="min-w-0 flex-1 break-all text-sm" data-posthog-secret>{connection?.address}</span>
      </SettingsRow> : <>
          <SettingsRow label={translate('address')} htmlFor="chat-address">
            <Input id="chat-address" className={cn(FIELD, 'min-w-0 flex-1')} value={address} onChange={(event) => setAddress(event.target.value)} placeholder="https://api.openai.com/v1" disabled={busy} data-posthog-secret />
          </SettingsRow>
          <SettingsRow label={translate('model')} htmlFor="chat-model">
            <Input id="chat-model" className={cn(FIELD, 'min-w-0 flex-1')} value={model} onChange={(event) => setModel(event.target.value)} disabled={busy} />
          </SettingsRow>
      </>}
      <SettingsRow label={translate(harborwall ? 'harborwall.key' : 'key')} htmlFor={`chat-key-${kind}`}>
        <Input id={`chat-key-${kind}`} type="password" autoComplete="new-password" className={cn(FIELD, 'min-w-0 flex-1')} value={key} onChange={(event) => setKey(event.target.value)} disabled={busy} data-posthog-secret />
      </SettingsRow>
      {connection && <p className="pt-2 text-sm text-muted-foreground">{translate(`keyStatus.${connection.key_status}`)}</p>}
      <div className="flex flex-wrap gap-x-5 border-b py-1">
        <button type="button" className={WORD_BUTTON} onClick={save} disabled={busy || (harborwall ? !key.trim() : !address.trim() || !model.trim())}>{translate('save')}</button>
        <button type="button" className={WORD_BUTTON} onClick={test} disabled={busy || !current || (harborwall && connection?.key_status !== 'saved')}>{translate('test')}</button>
        {(connection?.key_status === 'saved' || (harborwall && connection?.key_status === 'enter_key_again')) && <button type="button" className={WORD_BUTTON} onClick={() => remove(true)} disabled={busy}>{translate('removeKey')}</button>}
        {connection && !harborwall && <button type="button" className={WORD_BUTTON} onClick={() => remove(false)} disabled={busy}>{translate('removeAll')}</button>}
        {harborwall && <button type="button" className={WORD_BUTTON} onClick={download} disabled={busy}>{translate('harborwall.download')}</button>}
      </div>
      {showResult && resultMessage && <p role="status" className="pt-2 text-sm">{resultMessage}</p>}
      {showResult && connection.model_missing && <p role="status" className="pt-2 text-sm">{translate('modelMissing')}</p>}
      {children}
      {error?.message === 'load' && <button type="button" className={WORD_BUTTON} disabled={busy} onClick={() => void retryLoad(error)}>{translate('retry')}</button>}
      {error && <p role="alert" className="pt-2 text-sm text-danger">{translate(error.message === 'download' ? 'harborwall.downloadFailed' : harborwall && error.message === 'invalid_key' ? 'harborwall.invalidKey' : `errors.${error.message}`)}</p>}
    </SettingsPart>
  );
}
