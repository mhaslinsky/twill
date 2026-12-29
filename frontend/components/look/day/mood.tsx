'use client';

import { useState } from 'react';
import { useTranslations } from 'next-intl';
import { Input } from '@/components/ui/input';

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
      <Input
        type="text"
        placeholder={t('moodExample')}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        maxLength={200}
        className="h-11 text-[16px] text-foreground"
      />
    </label>
  );
}
