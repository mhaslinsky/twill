import type { ReactNode } from 'react';
import { FramedPicture } from '@/components/look/outfit/picture-frame';

export function OutfitPictureBeside({ src, alt, drawn = false, children }: {
  src?: string | null; alt: string; drawn?: boolean; children: ReactNode;
}) {
  if (!src) return <>{children}</>;
  return (
    <div data-layout="picture-beside" className="grid min-w-0 grid-cols-2 items-start gap-3 md:gap-4">
      <div className="min-w-0">{children}</div>
      <FramedPicture src={src} alt={alt} drawn={drawn} className="rounded-lg [--tall:24rem]" />
    </div>
  );
}
