import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import SuggestionsPage from '@/app/dashboard/settings/suggestions/page'

const state = vi.hoisted(() => ({
  preferences: { standing_rules: ['Never a polo under an overshirt'] } as { standing_rules: string[] } | undefined,
  save: vi.fn().mockImplementation(async (patch) => patch),
}))
vi.mock('@/lib/hooks/use-preferences', () => ({
  usePreferences: () => ({ data: state.preferences, isLoading: false }),
  useUpdatePreferences: () => ({ mutateAsync: state.save, isPending: false }),
  useResetPreferences: () => ({ mutateAsync: vi.fn() }),
  useTestAIEndpoint: () => ({ mutateAsync: vi.fn() }),
}))
vi.mock('@/lib/hooks/use-user', () => ({
  useUserProfile: () => ({ data: undefined, isLoading: false }),
  useUpdateUserProfile: () => ({ mutateAsync: vi.fn() }),
}))
vi.mock('@/components/ui/select', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/components/ui/select')>(),
  Select: () => null,
}))
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }))

beforeEach(() => {
  state.save.mockClear()
  vi.stubGlobal('localStorage', { getItem: vi.fn(), setItem: vi.fn() })
})
afterEach(() => vi.unstubAllGlobals())

it('rejects too many standing rules', async () => {
  render(<SuggestionsPage />)
  fireEvent.change(screen.getByLabelText('standingRules.label'), { target: { value: Array(21).fill('rule').join('\n') } })
  fireEvent.blur(screen.getByLabelText('standingRules.label'))
  expect(screen.getByText('standingRules.limit')).toBeInTheDocument()
  expect(state.save).not.toHaveBeenCalled()
})

it.each([false, true])('omits unseeded standing rules when saving another field (late load: %s)', async (lateLoad) => {
  const original = state.preferences;
  try {
    state.preferences = undefined;
    const { rerender } = render(<SuggestionsPage />);
    const input = screen.getByText('recommendations.avoidRepeatDays').parentElement!.querySelector('input')!;
    fireEvent.change(input, { target: { value: '4' } });
    if (lateLoad) {
      state.preferences = original;
      rerender(<SuggestionsPage />);
    }
    fireEvent.blur(input);
    await waitFor(() => expect(state.save).toHaveBeenCalledWith({ avoid_repeat_days: 4 }));
  } finally { state.preferences = original; }
});

it('allows explicitly clearing rules before the server data arrives', async () => {
  const original = state.preferences;
  try {
    state.preferences = undefined;
    render(<SuggestionsPage />);
    fireEvent.change(screen.getByLabelText('standingRules.label'), { target: { value: '   ' } });
    fireEvent.blur(screen.getByLabelText('standingRules.label'));
    await waitFor(() => expect(state.save).toHaveBeenCalledWith({ standing_rules: [] }));
  } finally { state.preferences = original; }
});
