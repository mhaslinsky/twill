import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { ChatSettings } from '@/components/settings/chat-settings';
import { ApiError } from '@/lib/api';

const client = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({ ...await importOriginal<typeof import('@/lib/api')>(), api: client }));
vi.mock('next-intl', () => ({ useTranslations: () => (key: string) => key }));

const connection = { kind: 'own_key', address: 'https://example.com/v1', model: 'model', key_status: 'saved', test_status: null, model_missing: null };

beforeEach(() => {
  vi.clearAllMocks();
  client.get.mockResolvedValue([]);
});

async function enterConnection() {
  const view = render(<ChatSettings />);
  fireEvent.change(await screen.findByLabelText('address'), { target: { value: connection.address } });
  fireEvent.change(screen.getByLabelText('model'), { target: { value: connection.model } });
  fireEvent.change(screen.getByLabelText('key'), { target: { value: 'private-key' } });
  fireEvent.click(screen.getByRole('button', { name: 'save' }));
  return view;
}

it('clears the key after saving and never fills it from the saved connection', async () => {
  client.put.mockResolvedValue(connection);
  const view = await enterConnection();
  expect(await screen.findByText('keyStatus.saved')).toBeInTheDocument();
  expect(screen.getByLabelText('key')).toHaveValue('');
  expect(screen.queryByDisplayValue('private-key')).not.toBeInTheDocument();
  view.unmount();
  client.get.mockResolvedValue([connection]);
  render(<ChatSettings />);
  expect(await screen.findByText('keyStatus.saved')).toBeInTheDocument();
  expect(screen.getByLabelText('key')).toHaveValue('');
});

it('keeps the entered values after a failed save', async () => {
  client.put.mockRejectedValue(new ApiError('invalid_address', 422, { detail: 'invalid_address' }));
  await enterConnection();
  expect(await screen.findByRole('alert')).toHaveTextContent('errors.invalid_address');
  expect(screen.getByLabelText('address')).toHaveValue(connection.address);
  expect(screen.getByLabelText('model')).toHaveValue(connection.model);
  expect(screen.getByLabelText('key')).toHaveValue('private-key');
});
