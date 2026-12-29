import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { expect } from 'vitest';

export async function checkPhotoDismissals(open: () => void, question: () => HTMLElement, parentClosed?: () => void) {
  open();
  fireEvent.click(within(question()).getByRole('button', { name: /^(cancel)$/i }));
  expect(question).toThrow();

  open();
  fireEvent.keyDown(question(), { key: 'Escape' });
  expect(question).toThrow();
  parentClosed?.();

  open();
  await waitFor(() => {
    const overlay = question().previousElementSibling!;
    fireEvent.pointerDown(overlay, { button: 0 });
    fireEvent.click(overlay);
    expect(question).toThrow();
  });
  parentClosed?.();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
}
