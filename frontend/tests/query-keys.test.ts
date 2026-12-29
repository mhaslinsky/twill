import { describe, it, expect } from 'vitest'
import { queryKeys } from '@/lib/hooks/query-keys'
import { sourceFiles } from './source-files'

const FACTORY = 'lib/hooks/query-keys.ts'

describe('queryKeys equal the literal keys they replaced', () => {

  it('keeps detail keys out of the list prefixes the optimistic updaters rewrite', () => {
    expect(queryKeys.item('i1')[0]).not.toBe(queryKeys.items.all[0])
    expect(queryKeys.outfit('o1')[0]).not.toBe(queryKeys.outfits.all[0])
  })
})
