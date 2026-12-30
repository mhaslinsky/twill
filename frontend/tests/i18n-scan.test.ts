// @vitest-environment node
import { createRequire } from 'node:module'
import { describe, expect, it } from 'vitest'

// Vite's SSR transform leaves the CLI shebang in the function body it evaluates.
const { scanSource, scanMessages } = createRequire(import.meta.url)('../scripts/i18n-scan.mjs') as {
  scanSource: (source: string, fileName: string) => { kind: string; value: string }[]
  scanMessages: (messages: object, fileName: string) => { kind: string; value: string }[]
}

function kinds(source: string) {
  return scanSource(source, 'component.tsx').map(({ kind, value }) => [kind, value])
}

describe('i18n scan', () => {
  it.each(['aria-label', 'title', 'alt', 'placeholder'])(
    'flags a one-word literal in %s, which the reader hears or sees as is',
    (attr) => {
      expect(kinds(`const A = () => <span ${attr}="required">*</span>`)).toEqual([
        [`attr:${attr}`, 'required'],
      ])
    },
  )

  it('flags literals in expressions and templates', () => {
    expect(kinds('const A = () => <img alt={"photo"} />')).toEqual([['attr:alt', 'photo']])
    expect(kinds('const A = () => <img alt={`photo`} />')).toEqual([['attr:alt', 'photo']])
    expect(kinds('const A = ({ n }) => <img alt={`Photo of ${n}`} />')).toEqual([
      ['attr:alt', 'Photo of'],
    ])
  })

  it('leaves translated, symbolic, brand and non-text attributes alone', () => {
    expect(
      kinds(`const A = ({ t }) => (
        <>
          <img alt={t('photo')} />
          <a title="https://example.com" />
          <span aria-label="Twill" />
          <span title="--" />
          <img alt={\`\${name}\`} />
          <div className="required" data-state="open" />
        </>
      )`),
    ).toEqual([])
  })

  it('flags the old product name in code and in message files', () => {
    expect(kinds('const A = () => <h1>wardrowbe</h1>')).toEqual([['jsx-text', 'wardrowbe']])
    expect(scanMessages({ nav: { brandName: 'Twill', greeting: 'Welcome to Wardrowbe!' } }, 'nav.json')).toEqual([
      expect.objectContaining({ kind: 'old-name', value: 'nav.greeting: Welcome to Wardrowbe!' }),
    ])
  })

})
