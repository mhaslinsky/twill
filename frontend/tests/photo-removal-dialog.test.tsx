import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { PhotoRemovalDialog } from '@/components/photo-removal-dialog';

it('keeps the success lock through the exit animation and unlocks on reopening', async () => {
  const remove = vi.fn(async () => {});
  render(<>
    <style>{'[role=dialog][data-state=closed] { animation-name: exit; }'}</style>
    <PhotoRemovalDialog trigger={<button>Open</button>} onRemove={remove} />
  </>);
  const trigger = screen.getByRole('button', { name: 'Open' });
  const open = () => fireEvent.click(trigger);
  open();
  const dialog = screen.getByRole('dialog');
  const confirm = within(dialog).getByRole('button', { name: 'remove' });
  fireEvent.click(confirm);
  await waitFor(() => expect(dialog).toHaveAttribute('data-state', 'closed'));
  expect(confirm).toBeInTheDocument();
  fireEvent.click(confirm);
  expect(remove).toHaveBeenCalledTimes(1);
  open();
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'remove' }));
  expect(remove).toHaveBeenCalledTimes(2);
});


it('waits for the photo list before returning focus to its heading', async () => {
  let finish!: () => void;
  const remove = () => new Promise<void>((resolve) => { finish = resolve; });
  const view = (show: boolean) => <main><h1>Outfit</h1><section><h2>Photos</h2>
    {show && <PhotoRemovalDialog trigger={<button>Open</button>} onRemove={remove} />}
  </section></main>;
  const { rerender } = render(view(true));
  fireEvent.click(screen.getByRole('button', { name: 'Open' }));
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'remove' }));
  expect(screen.getByRole('dialog')).toBeInTheDocument();
  await act(async () => { rerender(view(false)); finish(); });
  await waitFor(() => expect(screen.getByRole('heading', { name: 'Photos' })).toHaveFocus());
});
