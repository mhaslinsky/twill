'use client';

import { useEffect, useState } from 'react';
import { useTranslations } from 'next-intl';
import { FIELD, SettingsPart, SettingsRow, WORD_BUTTON } from '@/components/settings/rows';
import type { Saves } from '@/components/settings/settings-screen';
import { Input } from '@/components/ui/input';
import { api, ApiError } from '@/lib/api';
import { cn } from '@/lib/utils';

type TestStatus = 'address_works_key_not_checked' | 'key_works' | 'key_rejected' | 'address_not_allowed' | 'connection_failed' | 'invalid_models' | 'timeout' | 'no_key' | 'enter_key_again';
type KeyStatus = 'saved' | 'no_key' | 'enter_key_again';
type ErrorMessage = 'load' | 'save' | 'test' | 'remove' | 'invalid_address' | 'invalid_model' | 'invalid_key' | 'key_storage_unavailable' | 'connection_changed';
type ErrorAction = 'load' | 'save' | 'test' | 'remove';
type FormError = { action: ErrorAction; message: ErrorMessage };
interface Connection {
  kind: 'own_key' | 'harborwall';
  address: string;
  model: string;
  key_status: KeyStatus;
  test_status: TestStatus | null;
  model_missing: boolean | null;
}

const CONNECTIONS = '/users/me/chat-connections';
const OWN_CONNECTION = `${CONNECTIONS}/own_key`;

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
  const t = useTranslations('settings.chat');
  const [connection, setConnection] = useState<Connection | null>(null);
  const [address, setAddress] = useState('');
  const [model, setModel] = useState('');
  const [key, setKey] = useState('');
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState<'save' | 'test' | 'remove' | null>(null);
  const [error, setError] = useState<FormError | null>(null);
  const busy = pending !== null;
  const unsaved = address !== (connection?.address ?? '') || model !== (connection?.model ?? '') || key !== '';
  const saving = pending === 'save' || pending === 'remove';
  const failed = error?.action === 'save' || error?.action === 'remove';
  const current = connection !== null && address === connection.address && model === connection.model && key === '';

  useEffect(() => { onSaves?.({ busy: saving, failed, unsaved }); }, [onSaves, saving, failed, unsaved]);

  const load = async (notice: FormError | null = null) => {
    setLoading(true);
    setError(notice);
    try {
      const connections = await api.get<Connection[]>(CONNECTIONS);
      const own = connections.find((item) => item.kind === 'own_key') ?? null;
      setConnection(own);
      setAddress(own?.address ?? '');
      setModel(own?.model ?? '');
    } catch {
      setError({ action: notice?.action ?? 'load', message: 'load' });
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { void load(); }, []);

  const reportError = async (failure: unknown, action: Exclude<ErrorAction, 'load'>) => {
    const notice = { action, message: actionError(failure, action) };
    setError(notice);
    if (notice.message === 'connection_changed') await load(notice);
  };

  const save = async () => {
    setPending('save');
    setError(null);
    try {
      const saved = await api.put<Connection>(OWN_CONNECTION, { address, model, ...(key ? { key } : {}) });
      setConnection(saved);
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
    setConnection((previous) => previous && { ...previous, test_status: null, model_missing: null });
    try {
      setConnection(await api.post<Connection>(`${OWN_CONNECTION}/test`));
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
      await api.delete(`${OWN_CONNECTION}${onlyKey ? '/key' : ''}`);
      if (onlyKey && connection) {
        setConnection({ ...connection, key_status: 'no_key', test_status: null, model_missing: null });
      } else {
        setConnection(null);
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

  return (
    <SettingsPart title={t('title')}>
      {loading ? <p className="py-3 text-sm">{t('loading')}</p> : error?.message === 'load' ? (
        <button type="button" className={WORD_BUTTON} onClick={() => void load()}>{t('retry')}</button>
      ) : (
        <>
          <SettingsRow label={t('address')} htmlFor="chat-address">
            <Input id="chat-address" className={cn(FIELD, 'min-w-0 flex-1')} value={address} onChange={(event) => setAddress(event.target.value)} placeholder="https://api.openai.com/v1" disabled={busy} data-posthog-secret />
          </SettingsRow>
          <SettingsRow label={t('model')} htmlFor="chat-model">
            <Input id="chat-model" className={cn(FIELD, 'min-w-0 flex-1')} value={model} onChange={(event) => setModel(event.target.value)} disabled={busy} />
          </SettingsRow>
          <SettingsRow label={t('key')} htmlFor="chat-key">
            <Input id="chat-key" type="password" autoComplete="new-password" className={cn(FIELD, 'min-w-0 flex-1')} value={key} onChange={(event) => setKey(event.target.value)} disabled={busy} data-posthog-secret />
          </SettingsRow>
          {connection && <p className="pt-2 text-sm text-muted-foreground">{t(`keyStatus.${connection.key_status}`)}</p>}
          <div className="flex flex-wrap gap-x-5 border-b py-1">
            <button type="button" className={WORD_BUTTON} onClick={save} disabled={busy || !address.trim() || !model.trim()}>{t('save')}</button>
            <button type="button" className={WORD_BUTTON} onClick={test} disabled={busy || !current}>{t('test')}</button>
            {connection?.key_status === 'saved' && <button type="button" className={WORD_BUTTON} onClick={() => remove(true)} disabled={busy}>{t('removeKey')}</button>}
            {connection && <button type="button" className={WORD_BUTTON} onClick={() => remove(false)} disabled={busy}>{t('removeAll')}</button>}
          </div>
          {current && connection.key_status !== 'enter_key_again' && connection.test_status && <p role="status" className="pt-2 text-sm">{t(`results.${connection.test_status}`)}</p>}
          {current && connection.key_status !== 'enter_key_again' && connection.model_missing && <p role="status" className="pt-2 text-sm">{t('modelMissing')}</p>}
        </>
      )}
      {error && <p role="alert" className="pt-2 text-sm text-danger">{t(`errors.${error.message}`)}</p>}
    </SettingsPart>
  );
}
