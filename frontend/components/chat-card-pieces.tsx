'use client';

import type { ReactNode } from 'react';
import Image from 'next/image';
import { garmentImageUrl } from '@/lib/garment-image';
import { useTypeLabel } from '@/lib/hooks/use-translated-constants';
import type { Item } from '@/lib/types';

export function ChatCardFrame({ children }: { children: ReactNode }) {
  return <article className="space-y-2 rounded-xl border p-3" data-posthog-secret>{children}</article>;
}

type CardPiece = Pick<Item, 'id' | 'type'> & Parameters<typeof garmentImageUrl>[0] & {
  name?: string | null;
};

export function ChatCardPieces({ pieces }: { pieces: CardPiece[] }) {
  const typeLabel = useTypeLabel();
  return <div className="grid grid-cols-2 gap-2">
    {pieces.map((piece) => {
      const src = garmentImageUrl(piece, 'card');
      return <div key={piece.id} className="min-w-0 text-center">
        {src && <div className="relative h-28"><Image src={src} alt={piece.name || typeLabel(piece.type)} fill className="object-contain" sizes="160px" /></div>}
        <p>{piece.name || typeLabel(piece.type)}</p>
      </div>;
    })}
  </div>;
}
