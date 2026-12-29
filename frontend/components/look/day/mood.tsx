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
    <input
      type="text"
      aria-label={t('mood')}
      placeholder={t('mood')}
      value={value}
      onChange={(event) => onChange(event.target.value)}
      maxLength={200}
      className="min-h-11 min-w-0 flex-1 rounded-md border border-input bg-background px-3 text-[16px]"
    />
  );
}
