'use client';

import { useState } from 'react';
import { useFeatures } from '@/lib/hooks/use-features';
import { ChatButton } from '@/components/chat-button';
import { ChatScreen } from '@/components/chat-screen';

export function Chat() {
  const { data: features } = useFeatures();
  const [open, setOpen] = useState(false);

  if (!features?.chat) return null;
  return <>
    <ChatButton onOpen={() => setOpen(true)} />
    <ChatScreen open={open} onOpenChange={setOpen} />
  </>;
}
