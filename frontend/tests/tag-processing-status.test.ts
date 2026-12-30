import { describe, it, expect } from 'vitest'
import { tagProcessingLabel, formatAnalyzingElapsed } from '@/lib/hooks/use-items'

describe('tagProcessingLabel', () => {
  it('reports queued until analysis starts', () => {
    expect(tagProcessingLabel({ ai_started_at: null })).toBe('queued')
    expect(tagProcessingLabel({ ai_started_at: undefined })).toBe('queued')
    expect(tagProcessingLabel({ ai_started_at: '2026-08-12T10:00:00Z' })).toBe('analyzing')
  })

  it('reports removing_background regardless of ai_started_at when the kind is background_removal', () => {
    expect(
      tagProcessingLabel({ ai_started_at: null, processing_kind: 'background_removal' })
    ).toBe('removing_background')
    expect(
      tagProcessingLabel({
        ai_started_at: '2026-08-12T10:00:00Z',
        processing_kind: 'background_removal',
      })
    ).toBe('removing_background')
  })
})

describe('formatAnalyzingElapsed', () => {
  it('formats elapsed time and clamps clock skew to zero', () => {
    const started = '2026-08-12T10:00:00.000Z'
    expect(formatAnalyzingElapsed(started, new Date('2026-08-12T10:00:45.000Z').getTime())).toBe('45s')
    expect(formatAnalyzingElapsed(started, new Date('2026-08-12T10:02:30.000Z').getTime())).toBe('2m 30s')
    expect(formatAnalyzingElapsed(started, new Date('2026-08-12T09:59:55.000Z').getTime())).toBe('0s')
  })
})
