import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ChatButton } from '@/components/chat-button';

const originalPointerCapture = Element.prototype.setPointerCapture;

afterEach(() => {
  localStorage.clear();
  Element.prototype.setPointerCapture = originalPointerCapture;
  vi.unstubAllGlobals();
});

it('opens on a tap and stays closed after a drag', () => {
  vi.stubGlobal('PointerEvent', MouseEvent);
  Element.prototype.setPointerCapture = vi.fn();
  const open = vi.fn();
  render(<ChatButton onOpen={open} />);
  const button = screen.getByRole('button', { name: 'open' });

  fireEvent.pointerDown(button, { button: 0, clientX: 100, clientY: 100 });
  fireEvent.pointerUp(button, { button: 0, clientX: 100, clientY: 100 });
  fireEvent.click(button);
  expect(open).toHaveBeenCalledTimes(1);

  fireEvent.pointerDown(button, { button: 0, clientX: 100, clientY: 100 });
  fireEvent.pointerMove(button, { button: 0, clientX: 130, clientY: 130 });
  fireEvent.pointerUp(button, { button: 0, clientX: 130, clientY: 130 });
  fireEvent.click(button);
  expect(open).toHaveBeenCalledTimes(1);
});
