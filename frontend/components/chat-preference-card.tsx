'use client';

import { useState } from 'react';
import { useTranslations } from 'next-intl';
import { ChatCardFrame } from '@/components/chat-card-pieces';
import { useChatCardResult } from '@/components/use-chat-card-result';
import { NEVER_WASH_INTERVAL } from '@/components/washing-settings';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/lib/api';
import { useMeasurementUnits } from '@/lib/hooks/use-profile-fields';
import { usePreferences } from '@/lib/hooks/use-preferences';
import { useSettingsOwner } from '@/lib/hooks/use-settings-saves';
import { BODY_MEASUREMENT_FIELDS, convertMeasurement } from '@/lib/measurements';
import { formatTemp, tempSymbol } from '@/lib/temperature';

type Change = { kind: string; name?: string; value?: string | number | boolean | null; operation?: 'add' | 'remove'; scope?: string; active_start_hour?: number | null; active_end_hour?: number | null; location_name?: string | null; location_lat?: string | null; location_lon?: string | null };
export type PreferenceCard = { version: 1; kind: 'preference_change'; change: Change; old_value: unknown; new_value?: unknown; resolved_location?: Record<string, unknown>; found_place?: string };
type Result = { result: null } | { kind: 'preference_change' };

export function isPreferenceCard(value: unknown): value is PreferenceCard {
  if (!value || typeof value !== 'object') return false;
  const card = value as Record<string, unknown>;
  return card.version === 1 && card.kind === 'preference_change' && 'old_value' in card
    && !!card.change && typeof card.change === 'object' && typeof (card.change as Change).kind === 'string';
}

const labels: Record<string, string> = {
  options_per_day: 'recommendations.optionsPerDay', temperature_unit: 'temperature.unit',
  temperature_sensitivity: 'temperature.sensitivity', cold_threshold: 'temperature.coldThreshold',
  hot_threshold: 'temperature.hotThreshold', layering_preference: 'temperature.layering',
  avoid_repeat_days: 'recommendations.avoidRepeatDays', prefer_underused_items: 'recommendations.preferUnderused',
  suggest_underwear: 'recommendations.suggestUnderwear', variety_level: 'recommendations.varietyLevel',
  default_occasion: 'recommendations.defaultOccasion', color_season: 'colorSeason.label',
  active_hours: 'activeHours.title', style_score: 'styleProfile.title', wash_interval: 'washing.columns.wears',
  laundry_mode: 'washing.columns.mode', standing_rule: 'standingRules.title', favorite_color: 'colors.favoriteColors',
  avoided_color: 'colors.colorsToAvoid', body_measurement: 'body.title', fit_measurement: 'fitProfile.measurements',
  location: 'location.title',
};

export function ChatPreferenceCard({ id, card }: { id: number; card: PreferenceCard }) {
  const chat = useTranslations('dashboard.chat');
  const settings = useTranslations('settings');
  const constants = useTranslations('constants');
  const common = useTranslations('common');
  const { owner } = useSettingsOwner();
  const { unitSystem } = useMeasurementUnits(owner);
  const preferences = usePreferences();
  const { result, pending, send } = useChatCardResult<Result>(id);
  const [error, setError] = useState('');
  const change = card.change;
  const done = result.data && 'kind' in result.data;
  const threshold = change.kind === 'cold_threshold' || change.kind === 'hot_threshold';
  const temperatureUnit = preferences.data?.temperature_unit;
  if (threshold && !temperatureUnit) return <ChatCardFrame><p>{preferences.isError ? chat('networkError') : common('loading')}</p></ChatCardFrame>;
  const labelKey = labels[change.kind];
  const label = labelKey ? settings(labelKey, { unit: temperatureUnit ? tempSymbol(temperatureUnit) : '' }) : change.kind;
  const nameKey = change.kind === 'body_measurement' ? `body.fields.${change.name}`
    : change.kind === 'fit_measurement' ? `fitProfile.${change.name}` : '';
  const name = nameKey && settings.has(nameKey) ? settings(nameKey)
    : change.name && constants.has(`${change.kind === 'style_score' ? 'styles' : 'types'}.${change.name}`)
      ? constants(`${change.kind === 'style_score' ? 'styles' : 'types'}.${change.name}`) : change.name;
  const color = String(change.value);
  const entry = ['favorite_color', 'avoided_color'].includes(change.kind) && constants.has(`colors.${color}`)
    ? constants(`colors.${color}`) : ['favorite_color', 'avoided_color', 'standing_rule'].includes(change.kind) ? color : name;

  function display(value: unknown): string {
    if (value === null || value === undefined) return settings('colorSeason.notSet');
    if (typeof value === 'boolean') return chat(value ? 'preferenceOn' : 'preferenceOff');
    if (Array.isArray(value)) return value.map(display).join(' - ');
    if (typeof value === 'object') {
      const location = value as Record<string, unknown>;
      return [
        'location_name' in location ? display(location.location_name) : null,
        'location_lat' in location ? `${settings('location.latitude')}: ${display(location.location_lat)}` : null,
        'location_lon' in location ? `${settings('location.longitude')}: ${display(location.location_lon)}` : null,
      ].filter((part) => part !== null).join(' / ');
    }
    const raw = String(value);
    const key = change.kind === 'temperature_sensitivity' ? `temperature.sensitivityOptions.${raw}`
      : change.kind === 'layering_preference' ? `temperature.layeringOptions.${raw}`
      : change.kind === 'variety_level' ? `recommendations.varietyOptions.${raw}`
      : change.kind === 'temperature_unit' ? `temperature.${raw}`
      : change.kind === 'color_season' ? `colorSeason.${raw}`
      : change.kind === 'avoided_color' ? `colors.scope.${raw}`
      : change.kind === 'laundry_mode' ? `washing.${raw === 'count' ? 'countWears' : 'markManually'}` : '';
    if (key && settings.has(key)) return settings(key);
    if (change.kind === 'wash_interval' && value === NEVER_WASH_INTERVAL) return settings('washing.never');
    if (change.kind === 'body_measurement' && typeof value === 'number') {
      const field = BODY_MEASUREMENT_FIELDS.find((item) => item.key === change.name);
      return `${convertMeasurement(value, change.name || '', 'metric', unitSystem)} ${unitSystem === 'metric' ? field?.unitMetric : field?.unitImperial}`;
    }
    if (change.kind === 'fit_measurement') return `${raw} cm`;
    if (threshold && temperatureUnit && typeof value === 'number') return formatTemp(value, temperatureUnit);
    return raw;
  }
  const next = change.kind === 'active_hours' ? [change.active_start_hour, change.active_end_hour]
    : change.kind === 'location' ? card.resolved_location
      : change.kind === 'avoided_color' ? (change.operation === 'add' ? change.scope : null)
        : change.operation ? change.operation === 'add' : 'new_value' in card ? card.new_value : change.value;

  return <ChatCardFrame>
    <h3 className="font-semibold">{chat('preferenceTitle')}</h3>
    <p>{label}{entry ? `: ${entry}` : ''}</p>
    <p>{chat('preferenceBefore', { value: display(card.old_value) })}</p>
    <p>{chat('preferenceAfter', { value: display(next) })}</p>
    {change.kind === 'location' && <><p>{card.found_place}</p><p>{chat('preferenceTimezone')}</p></>}
    {done ? <p>{settings('autosave.saved')}</p> : <Button className="min-h-11 w-full" disabled={!result.data || pending} onClick={() => {
      setError('');
      void send('log', (failure) => setError(failure instanceof ApiError && failure.status === 409 ? chat('actionChanged') : chat('networkError')));
    }}>{common('confirm')}</Button>}
    {(result.isError || error) && <p role="alert">{error || chat('networkError')}</p>}
  </ChatCardFrame>;
}
