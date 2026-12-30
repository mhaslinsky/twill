import { toast } from 'sonner';
import { render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { OutfitCard } from '@/components/outfits/outfit-card'
import type { Outfit } from '@/lib/hooks/use-outfits'

vi.mock('@/lib/hooks/use-user', () => ({ useUserToday: () => () => '2026-10-24' }))
vi.mock('@/lib/hooks/use-outfit-title', () => ({ useOutfitTitle: () => () => 'Look' }))
vi.mock('@/lib/hooks/use-translated-constants', () => ({ useTypeLabel: () => (value: string) => value, useOccasionLabel: () => (value: string) => value }))

const outfit = (count: number) => ({
  id: 'look', source: 'manual', occasion: 'casual',
  items: Array.from({ length: count }, (_, index) => ({ id: `piece-${index}`, type: 'shirt', needs_wash: true })),
}) as Outfit


it('shows the selected outfit photo on the card', () => {
  const { container } = render(<OutfitCard outfit={{ ...outfit(1), card_image_url: '/private-photo.jpg' }} />);
  expect(container.querySelector('img')).toHaveAttribute('src', '/private-photo.jpg');
});

import { checkPhotoDismissals } from './photo-dismissals';
import { fireEvent, waitFor, within } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import { createQueryClient } from '@/lib/query-client';
import { OutfitPhoto, PictureChoice } from '@/components/outfit-photo';
import { LightboxProvider } from '@/lib/lightbox-context';
import { queryKeys } from '@/lib/hooks/query-keys';

it('attaches, chooses, deletes and reports failures', async () => {
  vi.mocked(fetch).mockResolvedValue({ ok: true, status: 200, json: async () => ({}) } as Response);
  const client = createQueryClient();
  client.setQueryData(queryKeys.outfit('look'), { before: true });
  render(<QueryClientProvider client={client}><LightboxProvider><OutfitPhoto outfit={{ ...outfit(1), selfie_photo: { image_url: '/me.jpg', medium_url: '/small.jpg' }, card_image_choice: 'automatic' }} /><PictureChoice outfit={{ ...outfit(1), card_image_choice: 'automatic' }} /></LightboxProvider></QueryClientProvider>);
  expect(screen.getByAltText('title')).toHaveAttribute('src', '/small.jpg');
  fireEvent.change(screen.getByLabelText('add'), { target: { files: [new File(['photo'], 'me.jpg', { type: 'image/jpeg' })] } });
  await waitFor(() => expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/look/photo'), expect.objectContaining({ method: 'PUT', body: expect.any(FormData) })));
  await waitFor(() => expect(screen.getByLabelText('choice')).toBeEnabled());
  expect(client.getQueryState(queryKeys.outfit('look'))?.isInvalidated).toBe(true);
  fireEvent.change(screen.getByLabelText('choice'), { target: { value: 'preview' } });
  await waitFor(() => expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/photo-choice'), expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ choice: 'preview' }) })));
  await waitFor(() => expect(screen.getByRole('button', { name: 'remove' })).toBeEnabled());
  const open = () => fireEvent.click(screen.getByRole('button', { name: 'remove' }));
  const question = () => screen.getByRole('dialog', { name: 'confirmAngle' });
  const deletes = () => vi.mocked(fetch).mock.calls.filter(([, options]) => options?.method === 'DELETE');
  await checkPhotoDismissals(open, question);
  open();
  expect(deletes()).toHaveLength(0);
  expect(within(question()).getByRole('img')).toHaveAttribute('src', '/small.jpg');
  const confirm = () => fireEvent.click(within(question()).getByRole('button', { name: 'remove' }));
  vi.mocked(fetch).mockResolvedValueOnce({ ok: false, status: 400, json: async () => ({}) } as Response);
  confirm();
  expect(await within(question()).findByRole('alert')).toHaveTextContent('failed');
  expect(within(question()).getByRole('img')).toHaveAttribute('src', '/small.jpg');
  confirm();
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  expect(deletes()).toHaveLength(2);
  await waitFor(() => expect(fetch).toHaveBeenCalledWith(expect.stringContaining('/look/photo?shown=me.jpg'), expect.objectContaining({ method: 'DELETE' })));
  await waitFor(() => expect(screen.getByLabelText('choice')).toBeEnabled());
  vi.mocked(fetch).mockResolvedValue({ ok: false, status: 400, json: async () => ({}) } as Response);
  fireEvent.change(screen.getByLabelText('choice'), { target: { value: 'photo' } });
  expect(await screen.findByRole('alert')).toHaveTextContent('failed');
});

import { act, renderHook } from '@testing-library/react';
import { useOutfitPreview } from '@/lib/hooks/use-outfit-preview';

it.each(['draw', 'remove'] as const)('refreshes outfit cards after preview %s', async (action) => {
  const client = createQueryClient();
  client.setQueryData(queryKeys.outfit('look'), { before: true });
  client.setQueryData(queryKeys.outfits.all, { before: true });
  vi.mocked(fetch).mockResolvedValue({ ok: true, status: 200, json: async () => ({ image_url: '/ai.jpg', created_at: '2026-10-27T00:00:00Z' }) } as Response);
  const { result } = renderHook(() => useOutfitPreview('look'), { wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> });
  await waitFor(() => expect(result.current.preview).toBeDefined());
  await act(async () => { if (action === 'draw') await result.current.draw(true); else await result.current.remove(); });
  expect(client.getQueryState(queryKeys.outfit('look'))?.isInvalidated).toBe(true);
  expect(client.getQueryState(queryKeys.outfits.all)?.isInvalidated).toBe(true);
});

import { useOutfit } from '@/lib/hooks/use-outfits';

it('keeps the selfie URL without a background expiry refresh', async () => {
  vi.mocked(fetch).mockClear();
  vi.useFakeTimers();
  const client = createQueryClient();
  vi.mocked(fetch).mockResolvedValue({ ok: true, status: 200, json: async () => ({ ...outfit(1), selfie_photo: { image_url: '/me.jpg?fresh=1' } }) } as Response);
  try {
    const hook = renderHook(() => useOutfit('look'), { wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> });
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(hook.result.current.data?.selfie_photo?.image_url).toBe('/me.jpg?fresh=1');
    vi.mocked(fetch).mockResolvedValue({ ok: true, status: 200, json: async () => ({ ...outfit(1), selfie_photo: { image_url: '/me.jpg?fresh=2' } }) } as Response);
    await act(async () => { await vi.advanceTimersByTimeAsync(9 * 60_000); });
    expect(hook.result.current.data?.selfie_photo?.image_url).toBe('/me.jpg?fresh=1');
    expect(fetch).toHaveBeenCalledTimes(1);
    hook.unmount();
  } finally {
    client.clear();
    vi.useRealTimers();
  }
});


it.each([409, 404])('closes a stale photo question and refreshes the outfit on %s', async (status) => {
  vi.mocked(toast.info).mockClear();
  vi.mocked(fetch).mockReset().mockResolvedValue({
    ok: false, status, json: async () => ({ detail: { error_code: 'PHOTO_CHANGED' } }),
  } as Response);
  const client = createQueryClient();
  client.setQueryData(queryKeys.outfit('look'), {});
  render(<QueryClientProvider client={client}><LightboxProvider>
    <OutfitPhoto outfit={{ ...outfit(1), selfie_photo: { image_url: '/older.jpg?size=original' } }} />
  </LightboxProvider></QueryClientProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'remove' }));
  const question = within(screen.getByRole('dialog'));
  expect(question.getByRole('img', { name: 'title' })).toHaveAttribute('src', '/older.jpg?size=original');
  fireEvent.click(question.getByRole('button', { name: 'remove' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  expect(toast.info).toHaveBeenCalledExactlyOnceWith('changed');
  expect(fetch).toHaveBeenCalledExactlyOnceWith('/api/v1/outfits/look/photo?shown=older.jpg', expect.objectContaining({ method: 'DELETE' }));
  expect(client.getQueryState(queryKeys.outfit('look'))?.isInvalidated).toBe(true);
});

vi.mock('sonner', async (original) => ({ ...(await original<typeof import('sonner')>()), toast: { ...(await original<typeof import('sonner')>()).toast, info: vi.fn() } }));
