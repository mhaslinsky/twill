'use client';

import { useState } from 'react';
import { useTranslations } from 'next-intl';

export function useDayMood(day: string) {
  const [moods, setMoods] = useState<Record<string, string>>({});
  return {
    mood: moods[day] ?? '',
    setMood: (value: string) => setMoods((before) => ({ ...before, [day]: value })),
  };
}

export function moodRequest(value: string) {
  const mood = value.trim();
  return mood ? { mood } : {};
}

export function MoodField({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const t = useTranslations('suggest');
  return (
    <label className="block w-full text-left">
      <span className="mb-1 block text-label text-muted-foreground">{t('mood')}</span>
      <input
        type="text"
        placeholder={t('moodExample')}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        maxLength={200}
        className="min-h-11 w-full rounded-md border border-input bg-background px-3 text-[16px] text-foreground"
      />
    </label>
  );
}
