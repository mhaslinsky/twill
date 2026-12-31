'use client';

import { useEffect } from 'react';
import { usePathname, useRouter } from 'next/navigation';
import { Loader2 } from 'lucide-react';
import { useTranslations } from 'next-intl';
import { PhoneNav } from '@/components/phone-nav';
import { TopNav } from '@/components/top-nav';
import { OfflineIndicator } from '@/components/offline-indicator';
import { UploadQueueIndicator } from '@/components/upload-queue-indicator';
import { ImageLightbox } from '@/components/image-lightbox';
import { LightboxProvider } from '@/lib/lightbox-context';
import { RatingProvider } from '@/components/outfits/rating-provider';
import { useAuth } from '@/lib/hooks/use-auth';
import { useDropHandedOnWear } from '@/lib/hooks/use-logged-wear';
import { PictureFollower } from '@/components/picture-follower';
import { Chat } from '@/components/chat';

export default function DashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const router = useRouter();
  const pathname = usePathname();
  const t = useTranslations('dashboard');

  useDropHandedOnWear();
  const { user, isAuthenticated, isLoading, error } = useAuth();

  useEffect(() => {
    // If auth check completed and user is not authenticated, redirect to login
    if (!isLoading && !isAuthenticated) {
      router.push('/login');
    }
  }, [isLoading, isAuthenticated, router]);

  // Check onboarding status from API user
  useEffect(() => {
    if (user && user.onboarding_completed === false) {
      router.push('/onboarding');
    }
  }, [user, router]);

  if (isLoading) {
    return (
      <div className="flex min-h-screen items-center justify-center">
        <div className="flex flex-col items-center gap-3">
          <Loader2 className="h-8 w-8 animate-spin text-primary" />
          <p className="text-sm text-muted-foreground">{t('layout.loading')}</p>
        </div>
      </div>
    );
  }

  if (!isAuthenticated) {
    return null;
  }

  return (
    <PictureFollower key={user!.id} accountId={user!.id}>
    <LightboxProvider>
      <div className="min-h-screen bg-background">
        <TopNav />
        <main className="overflow-x-clip px-4 pb-[calc(var(--dock)+1.5rem)] pt-[calc(1.5rem+env(safe-area-inset-top))] sm:px-6 lg:px-6 lg:pt-6 xl:px-10">
          <RatingProvider scope={JSON.stringify([user?.id, pathname])}>{children}</RatingProvider>
        </main>
        <PhoneNav />
        <OfflineIndicator />
        <UploadQueueIndicator />
        <ImageLightbox />
        <Chat />
      </div>
    </LightboxProvider>
    </PictureFollower>
  );
}
