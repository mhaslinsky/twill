import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { useState, type ReactNode } from 'react'
import { beforeAll, describe, expect, it, vi } from 'vitest'
import { ItemTagsEditor } from '@/components/item-tags-editor'
import { draftFromTags, type TagDraft } from '@/lib/tag-edits'
import type { ItemTags } from '@/lib/types'

// tests/setup.ts stubs next-intl to echo keys; these assertions need the real catalog.
vi.unmock('next-intl')

const messages = Object.fromEntries(
  ['wardrobe', 'constants', 'common'].map((ns) => [
    ns,
    JSON.parse(readFileSync(resolve(__dirname, '..', 'messages', 'en', `${ns}.json`), 'utf8')),
  ]),
)

function Wrapper({ children }: { children: ReactNode }) {
  return (
    <NextIntlClientProvider locale="en" messages={messages} onError={() => {}}>
      {children}
    </NextIntlClientProvider>
  )
}

beforeAll(() => {
  // Radix Select calls these on open; jsdom does not implement them.
  Element.prototype.scrollIntoView = vi.fn()
  Element.prototype.hasPointerCapture = vi.fn(() => false)
  Element.prototype.releasePointerCapture = vi.fn()
})

const tags: ItemTags = {
  colors: ['navy', 'white'],
  primary_color: 'navy',
  pattern: 'striped',
  material: 'cotton',
  formality: 'casual',
  fit: 'slim',
  style: ['preppy'],
  season: ['spring'],
}

function renderEditor(initial: ItemTags = tags, primaryColor: string | undefined = 'navy') {
  const seen: TagDraft[] = []
  function Harness() {
    const [draft, setDraft] = useState(draftFromTags(initial))
    return (
      <ItemTagsEditor
        draft={draft}
        primaryColor={primaryColor}
        onChange={(next) => {
          seen.push(next)
          setDraft(next)
        }}
      />
    )
  }
  render(<Harness />, { wrapper: Wrapper })
  return { last: () => seen[seen.length - 1], seen }
}

function pick(label: string, option: string) {
  fireEvent.keyDown(screen.getByLabelText(label), { key: 'Enter' })
  fireEvent.click(screen.getByRole('option', { name: option }))
}

describe('ItemTagsEditor', () => {

  it('clears a tag with None', () => {
    const { last } = renderEditor()
    pick('Material', 'None')
    expect(last().material).toBeNull()
  })

  it('still shows a value the list no longer offers', () => {
    renderEditor({ ...tags, pattern: 'paisley' })
    expect(screen.getByLabelText('Pattern')).toHaveTextContent('Paisley')
  })

  it('switches style chips on and off', () => {
    const { last } = renderEditor()
    const group = screen.getByRole('group', { name: 'Style' })
    const sporty = within(group).getByRole('button', { name: 'Sporty' })
    expect(sporty).toHaveAttribute('aria-pressed', 'false')

    fireEvent.click(sporty)
    expect(last().style).toEqual(['preppy', 'sporty'])
    expect(sporty).toHaveAttribute('aria-pressed', 'true')

    fireEvent.click(sporty)
    expect(last().style).toEqual(['preppy'])
  })

  it('can switch off a season the list does not offer', () => {
    const { last } = renderEditor({ ...tags, season: ['monsoon'] })
    const group = screen.getByRole('group', { name: 'Season' })
    fireEvent.click(within(group).getByRole('button', { name: 'Monsoon' }))
    expect(last().season).toEqual([])
  })

  it('offers additional colours only once and excludes selected colours', () => {
    const { last } = renderEditor({ ...tags, colors: ['navy'] })
    expect(screen.queryByLabelText('Tertiary color')).not.toBeInTheDocument()
    fireEvent.keyDown(screen.getByLabelText('Secondary color'), { key: 'Enter' })
    const options = screen.getAllByRole('option').map((option) => option.textContent)
    expect(options).not.toContain('Navy')
    expect(options).toContain('White')
    fireEvent.click(screen.getByRole('option', { name: 'Red' }))
    expect(last().extraColors).toEqual(['red'])
    expect(screen.getByLabelText('Tertiary color')).toBeInTheDocument()
    fireEvent.keyDown(screen.getByLabelText('Tertiary color'), { key: 'Enter' })
    const tertiaryOptions = screen.getAllByRole('option').map((option) => option.textContent)
    expect(tertiaryOptions).not.toContain('Red')
    expect(tertiaryOptions).not.toContain('Navy')
    fireEvent.click(screen.getByRole('option', { name: 'Gray' }))
    expect(last().extraColors).toEqual(['red', 'gray'])
  })

  it.each([
    ['removed', ['navy', 'red', 'gray'], 'None', ['gray']],
    ['changed', ['navy', 'red', 'gray', 'gold'], 'Green', ['green', 'gray', 'gold']],
  ] as const)('preserves later colours when the secondary colour is %s', (action, colors, choice, expected) => {
    const { last } = renderEditor({ ...tags, colors: [...colors] })
    pick('Secondary color', choice)
    expect(last().extraColors).toEqual(expected)
    if (action === 'removed') {
      expect(screen.getByLabelText('Secondary color')).toHaveTextContent('Gray')
      expect(screen.queryByLabelText('Tertiary color')).toHaveTextContent('None')
    }
  })
})
