'use client';

import { useState } from 'react';
import { AccessTokenSettings } from '@/components/access-token-settings';
import { AccountSettings } from '@/components/settings/account-settings';
import { AIEndpointSettings } from '@/components/settings/ai-endpoint-settings';
import { ChatSettings } from '@/components/settings/chat-settings';
import { LocationSettings } from '@/components/settings/location-settings';
import { ResetSettings } from '@/components/settings/reset-settings';
import { SettingsScreen, type Saves } from '@/components/settings/settings-screen';
import { usePreferenceFields } from '@/lib/hooks/use-preference-fields';
import { useProfileFields } from '@/lib/hooks/use-profile-fields';
import { useFeatures } from '@/lib/hooks/use-features';

export default function AccountPage() {
  const preferences = usePreferenceFields('account');
  const profile = useProfileFields('account');
  const { data: features } = useFeatures();
  const [resetting, setResetting] = useState(false);
  const [chatSaves, setChatSaves] = useState<Saves>({ busy: false, failed: false });
  return (
    <SettingsScreen place="account" saves={[preferences, profile, ...(features?.chat ? [chatSaves] : [])]} errors={profile.errors} disabled={resetting}>
      <AccountSettings profile={profile.profile} />
      <LocationSettings profile={profile} />
      <AccessTokenSettings />
      <AIEndpointSettings preferences={preferences} />
      {features?.chat && <ChatSettings onSaves={setChatSaves} />}
      <ResetSettings preferences={preferences} waitFor={profile.wait} onRunning={setResetting} />
    </SettingsScreen>
  );
}
