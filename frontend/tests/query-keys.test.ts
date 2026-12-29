import { describe, it, expect } from 'vitest'
import { queryKeys } from '@/lib/hooks/query-keys'
import { sourceFiles } from './source-files'

const FACTORY = 'lib/hooks/query-keys.ts'

describe('queryKeys equal the literal keys they replaced', () => {
  it.each([
    ['familyOutfits.all', queryKeys.familyOutfits.all, ['familyOutfits']],
    [
      'familyOutfits.list',
      queryKeys.familyOutfits.list('m1', 1, 20),
      ['familyOutfits', 'm1', 1, 20],
    ],
    ['familyOutfits.wearsAll', queryKeys.familyOutfits.wearsAll, ['familyOutfits', 'wears']],
    [
      'familyOutfits.wears',
      queryKeys.familyOutfits.wears('m1', 1, 20),
      ['familyOutfits', 'wears', 'm1', 1, 20],
    ],
    ['familyRatings', queryKeys.familyRatings('o1'), ['familyRatings', 'o1']],
  ])('%s', (_name, actual, expected) => {
    expect(actual).toStrictEqual(expected)
  })

  it('keeps detail keys out of the list prefixes the optimistic updaters rewrite', () => {
    expect(queryKeys.item('i1')[0]).not.toBe(queryKeys.items.all[0])
    expect(queryKeys.outfit('o1')[0]).not.toBe(queryKeys.outfits.all[0])
  })
})

describe('query keys come only from the factory', () => {
  it('no source file outside the factory writes a literal query key array', () => {
    const literalKey = /queryKey:\s*\[|(?:setQueryData|getQueryData)(?:<[^>]*>)?\(\s*\[/
    const offenders = sourceFiles()
      .filter(({ path }) => path !== FACTORY)
      .flatMap(({ path, text }) =>
        text
          .split('\n')
          .map((line, i) => ({ line, n: i + 1 }))
          .filter(({ line }) => literalKey.test(line))
          .map(({ n }) => `${path}:${n}`),
      )
    expect(offenders).toEqual([])
  })
})
