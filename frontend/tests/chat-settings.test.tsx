import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render as renderComponent, screen, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import AccountPage from '@/app/dashboard/settings/account/page';
import { ChatScreen } from '@/components/chat-screen';
import { ApiError } from '@/lib/api';

const client = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({ ...await importOriginal<typeof import('@/lib/api')>(), api: client }));
vi.mock('next-intl', () => ({ useLocale: () => 'en', useTranslations: () => (key: string) => key }));
vi.mock('@/lib/hooks/use-features', () => ({ useFeatures: () => ({ data: { chat: true } }) }));
vi.mock('@/lib/hooks/use-preference-fields', () => ({ usePreferenceFields: () => ({ busy: false, failed: false }) }));
vi.mock('@/lib/hooks/use-profile-fields', () => ({ useProfileFields: () => ({ busy: false, failed: false, errors: {} }) }));
vi.mock('@/components/access-token-settings', () => ({ AccessTokenSettings: () => null }));
vi.mock('@/components/settings/account-settings', () => ({ AccountSettings: () => null }));
vi.mock('@/components/settings/ai-endpoint-settings', () => ({ AIEndpointSettings: () => null }));
vi.mock('@/components/settings/location-settings', () => ({ LocationSettings: () => null }));
vi.mock('@/components/settings/reset-settings', () => ({ ResetSettings: () => null }));

const connection = { kind: 'own_key', address: 'https://example.com/v1', model: 'model', key_status: 'saved', test_status: null, model_missing: null };

function render(element: React.ReactElement) {
  const client = new QueryClient();
  return renderComponent(<QueryClientProvider client={client}>{element}</QueryClientProvider>);
}

it('lets the Harborwall owner save and test a key', async () => {
  const harborwall = { ...connection, kind: 'harborwall', address: 'https://harborwall.example', key_status: 'no_key' };
  const saved = { ...harborwall, key_status: 'saved' };
  client.get.mockResolvedValueOnce([connection, harborwall]);
  client.put.mockResolvedValueOnce(saved);
  client.post.mockResolvedValueOnce({ ...saved, test_status: 'setup_outdated' });
  const owner = render(<AccountPage />);
  await screen.findByLabelText('address');
  const key = screen.getByLabelText('harborwall.key');
  const section = within(key.closest('section')!);
  expect(section.getByText(harborwall.address)).toBeInTheDocument();
  fireEvent.change(key, { target: { value: 'hwapp_v1_test' } });
  fireEvent.click(section.getByRole('button', { name: 'save' }));
  expect(await section.findByText('keyStatus.saved')).toBeInTheDocument();
  expect(key).toHaveValue('');
  expect(client.put).toHaveBeenCalledWith('/users/me/chat-connections/harborwall', { key: 'hwapp_v1_test' });
  fireEvent.click(section.getByRole('button', { name: 'test' }));
  expect(await section.findByRole('status')).toBeInTheDocument();
  expect(client.post).toHaveBeenCalledWith('/users/me/chat-connections/harborwall/test');
  const choice = section.getByRole('combobox');
  fireEvent.change(choice, { target: { value: 'harborwall' } });
  expect(client.patch).toHaveBeenCalledWith('/users/me/chat-connections/harborwall/preference', { kind: 'harborwall' });
  await act(async () => {});
  expect(choice).toHaveValue('harborwall');
  owner.unmount();
  client.get.mockResolvedValueOnce([connection]);
  render(<AccountPage />);
  await screen.findByLabelText('address');
  expect(screen.queryByLabelText('harborwall.key')).not.toBeInTheDocument();
  expect(screen.queryByText(harborwall.address)).not.toBeInTheDocument();
});

beforeEach(() => {
  vi.clearAllMocks();
  Object.values(client).forEach((method) => method.mockReset());
  client.get.mockResolvedValue([]);
});

it('uses the new connection when Settings changes it beside an open chat', async () => {
  const harborwall = { ...connection, kind: 'harborwall', address: 'https://harborwall.example', preferred: false };
  client.get.mockImplementation(async (path: string) => path === '/users/me/chat-connections'
    ? [connection, { ...harborwall }] : path.endsWith('/events') ? { events: [], has_more: false } : []);
  client.patch.mockImplementation(async () => { harborwall.preferred = true; });
  client.post.mockResolvedValue({ turn_id: 'new-turn' });
  render(<><AccountPage /><ChatScreen open onOpenChange={vi.fn()} /></>);
  const choice = await screen.findByRole('combobox');
  const message = await screen.findByRole('textbox', { name: 'message' });
  await act(async () => { fireEvent.change(choice, { target: { value: 'harborwall' } }); });
  expect(choice).toHaveValue('harborwall');
  fireEvent.change(message, { target: { value: 'Hello' } });
  fireEvent.click(screen.getByRole('button', { name: 'send' }));
  expect(client.post).toHaveBeenCalledWith('/chats', expect.objectContaining({ connection_kind: 'harborwall' }));
});

async function enterConnection() {
  const view = render(<AccountPage />);
  fireEvent.change(await screen.findByLabelText('address'), { target: { value: connection.address } });
  fireEvent.change(screen.getByLabelText('model'), { target: { value: connection.model } });
  fireEvent.change(screen.getByLabelText('key'), { target: { value: 'private-key' } });
  expect(screen.queryByText('autosave.saved')).not.toBeInTheDocument();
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
  client.get.mockResolvedValue([{ ...connection, test_status: 'key_works', model_missing: true }]);
  const savedView = render(<AccountPage />);
  expect(await screen.findByText('keyStatus.saved')).toBeInTheDocument();
  expect(screen.getByLabelText('key')).toHaveValue('');
  expect(screen.getByText('results.key_works')).toBeInTheDocument();
  expect(screen.getByText('modelMissing')).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('address'), { target: { value: 'https://another.example/v1' } });
  expect(screen.queryByText('results.key_works')).not.toBeInTheDocument();
  expect(screen.queryByText('modelMissing')).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('address'), { target: { value: connection.address } });
  fireEvent.change(screen.getByLabelText('key'), { target: { value: 'replacement-key' } });
  expect(screen.queryByText('results.key_works')).not.toBeInTheDocument();
  client.delete.mockResolvedValue(undefined);
  fireEvent.click(screen.getByRole('button', { name: 'removeKey' }));
  expect(await screen.findByText('keyStatus.no_key')).toBeInTheDocument();
  expect(screen.getByLabelText('key')).toHaveValue('replacement-key');
  expect(screen.queryByRole('button', { name: 'removeKey' })).not.toBeInTheDocument();

  savedView.unmount();
  client.get.mockResolvedValue([{ ...connection, key_status: 'enter_key_again', test_status: 'key_works', model_missing: true }]);
  const unavailableView = render(<AccountPage />);
  expect(await screen.findByText('keyStatus.enter_key_again')).toBeInTheDocument();
  expect(screen.queryByText('results.key_works')).not.toBeInTheDocument();
  expect(screen.queryByText('modelMissing')).not.toBeInTheDocument();
  unavailableView.unmount();

  client.get.mockResolvedValue([{ ...connection, test_status: 'key_works', model_missing: true }]);
  let rejectTest!: (reason: Error) => void;
  client.post.mockImplementation(() => new Promise((_resolve, reject) => { rejectTest = reject; }));
  render(<AccountPage />);
  expect(await screen.findByText('results.key_works')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'test' }));
  expect(screen.queryByText('results.key_works')).not.toBeInTheDocument();
  expect(screen.queryByText('modelMissing')).not.toBeInTheDocument();
  await act(async () => { rejectTest(new Error('failed')); });
  expect(await screen.findByText('errors.test')).toBeInTheDocument();
  expect(screen.queryByText('autosave.error')).not.toBeInTheDocument();
  expect(screen.queryByText('results.key_works')).not.toBeInTheDocument();
});

it('keeps the entered values after a failed save', async () => {
  client.put.mockRejectedValue(new ApiError('invalid_address', 422, { detail: 'invalid_address' }));
  await enterConnection();
  expect(await screen.findByText('errors.invalid_address')).toBeInTheDocument();
  expect(screen.queryByText('autosave.saved')).not.toBeInTheDocument();
  expect(screen.getByLabelText('address')).toHaveValue(connection.address);
  expect(screen.getByLabelText('model')).toHaveValue(connection.model);
  expect(screen.getByLabelText('key')).toHaveValue('private-key');
  const changed = { ...connection, address: 'https://changed.example/v1', model: 'updated-model', test_status: 'key_works' };
  client.get.mockResolvedValue([changed]);
  client.get.mockRejectedValueOnce(new Error('Reload failed'));
  client.put.mockRejectedValueOnce(new ApiError('connection_changed', 409, { detail: 'connection_changed' }));
  fireEvent.click(screen.getByRole('button', { name: 'save' }));
  await screen.findByText('errors.load');
  fireEvent.click(screen.getByRole('button', { name: 'retry' }));
  expect(await screen.findByDisplayValue(changed.address)).toBeInTheDocument();
  expect(screen.getByLabelText('model')).toHaveValue(changed.model);
  expect(screen.getByLabelText('key')).toHaveValue('private-key');
  expect(screen.getByText('errors.connection_changed')).toBeInTheDocument();
  expect(screen.queryByText('results.key_works')).not.toBeInTheDocument();
  expect(screen.queryByText('autosave.saved')).not.toBeInTheDocument();
});
