import { clothesClass } from '@/components/look/tile';
import { readFileSync } from 'node:fs';
import postcss from 'postcss';
import tailwindcss from 'tailwindcss';
import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { ActionBar } from '@/components/look/action-bar';
import { PieceCaption } from '@/components/look/piece-caption';
import { ScreenTitle } from '@/components/look/screen-title';
import { cn } from '@/lib/utils';


it('allows either action to be missing, and draws nothing with neither', () => {
  const view = render(<ActionBar second={{ label: 'Save', disabled: true, href: '/x' }} />);
  expect(screen.getAllByRole('button')).toHaveLength(1);
  expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
  view.rerender(<ActionBar />);
  expect(view.container).toBeEmptyDOMElement();
});


it('names the screen and links to its neighbor', () => {
  render(<ScreenTitle titles={[{ label: 'Closet', count: 179 }, { label: 'Wishlist', count: 0, href: '/w' }]} action={<button type="button">View</button>} />);
  expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Closet179');
  expect(screen.getByRole('link', { name: /Wishlist/ })).toHaveTextContent('Wishlist0');
  expect(screen.getByRole('button', { name: 'View' })).toBeInTheDocument();
});

it('keeps a named size beside a color, and lets a later size win', () => {
  for (const size of ['label', 'action', 'text', 'title', 'display']) {
    expect(cn(`text-${size}`, 'text-highlight')).toBe(`text-${size} text-highlight`);
  }
  expect(cn('text-label', 'text-title')).toBe('text-title');
});


it.each([
  ['/photos/images/u/a_thumb.webp', 'clothes-picture clothes-lifted'],
  ['/photos/images/u/a.png?expires=1&sig=x.jpg', 'clothes-picture clothes-lifted'],
  ['/photos/images/u/a_medium.jpg', 'clothes-picture'],
])('lifts only a see-through picture: %s', (src, classes) => {
  expect(clothesClass(src)).toBe(classes);
});
