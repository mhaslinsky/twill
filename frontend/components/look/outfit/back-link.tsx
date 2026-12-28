'use client';

import { useRef } from 'react';
import Link from 'next/link';
import { useTranslations } from 'next-intl';
import { ArrowLeft } from 'lucide-react';

import { goBackToWhereCameFrom, useCameFrom } from '@/lib/came-from';
import { placeAt } from '@/lib/places';

export function BackLink() {
  const t = useTranslations('nav');
  const from = useCameFrom();
  const href = from ?? '/dashboard/history';
  // A second press while the first is still landing would go back twice as far.
  const leaving = useRef(false);

  const back = (event: React.MouseEvent) => {
    const modified = event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey;
    if (!from || modified) return;
    event.preventDefault();
    if (leaving.current) return;
    leaving.current = true;
    goBackToWhereCameFrom();
  };

  return (
    <Link href={href} onClick={back} className="flex min-h-11 items-center gap-2 font-title text-action uppercase">
      <ArrowLeft className="h-4 w-4" aria-hidden="true" />
      {t(placeAt(href).messageKey)}
    </Link>
  );
}
