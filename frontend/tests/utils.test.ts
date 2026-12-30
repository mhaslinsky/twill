import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import {
  chunkArray,
  formatDate,
  formatDateKey,
  formatRelativeDate,
  formatShortDate,
  formatWornAgo,
  getTodayDateStringInTimezone,
  isDeliverableEmail,
} from '@/lib/utils'

const mockT = vi.fn((key: string, params?: Record<string, unknown>) =>
  params ? `${key}:${JSON.stringify(params)}` : key
)

describe('formatWornAgo', () => {
  it('labels whole days across a daylight-saving change in the browser zone', () => {
    const originalTz = process.env.TZ
    process.env.TZ = 'Australia/Sydney'
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-10-05T03:00:00Z'))
    try {
      mockT.mockClear()
      expect(formatWornAgo('2026-10-05', 'Australia/Sydney', mockT)).toBe('wornAgo.today')
      expect(formatWornAgo('2026-10-04', 'Australia/Sydney', mockT)).toBe('wornAgo.yesterday')
      expect(formatWornAgo('2026-09-30', 'Australia/Sydney', mockT)).toBe(
        'wornAgo.daysAgo:{"days":5}'
      )
      expect(formatWornAgo('2026-10-05', 'UTC', mockT)).toBe('wornAgo.today')
      expect(formatWornAgo('2026-10-04', 'UTC', mockT)).toBe('wornAgo.yesterday')
      expect(formatWornAgo('2026-09-30', 'UTC', mockT)).toBe('wornAgo.daysAgo:{"days":5}')
      expect(mockT).toHaveBeenCalledWith('wornAgo.today')
      expect(mockT).toHaveBeenCalledWith('wornAgo.yesterday')
      expect(mockT).toHaveBeenCalledWith('wornAgo.daysAgo', { days: 5 })
    } finally {
      vi.useRealTimers()
      process.env.TZ = originalTz
    }
  })
})

describe('chunkArray utility', () => {
  it('splits items into chunks without losing or duplicating them', () => {
    const items = Array.from({ length: 45 }, (_, i) => i)
    const result = chunkArray(items, 20)
    expect(result).toEqual([
      items.slice(0, 20),
      items.slice(20, 40),
      items.slice(40, 45),
    ])
    expect(result.flat()).toEqual(items)
    expect(chunkArray([1, 2, 3, 4], 2)).toEqual([[1, 2], [3, 4]])
    expect(chunkArray([1, 2, 3], 20)).toEqual([[1, 2, 3]])
    expect(chunkArray([], 20)).toEqual([])
  })
})

describe('isDeliverableEmail', () => {
  it.each([
    ['user@example.com', true],
    ['abc@detached.invalid', false],
    [' ABC@Detached.INVALID ', false],
    ['', false],
    [undefined, false],
  ])('%j -> %s', (email, expected) => {
    expect(isDeliverableEmail(email)).toBe(expected)
  })
})

describe('date helpers', () => {
  const originalTz = process.env.TZ

  const inTimezone = (tz: string) => {
    process.env.TZ = tz
  }

  afterEach(() => {
    process.env.TZ = originalTz
    vi.useRealTimers()
  })

  describe('formatDateKey', () => {
    beforeEach(() => {
      vi.useFakeTimers()
    })

    it('formats the local day on either side of UTC with zero padding', () => {
      inTimezone('America/New_York')
      vi.setSystemTime(new Date('2026-03-15T03:30:00Z'))
      expect(formatDateKey(new Date())).toBe('2026-03-14')
      inTimezone('Asia/Kathmandu')
      vi.setSystemTime(new Date('2026-03-14T20:00:00Z'))
      expect(formatDateKey(new Date())).toBe('2026-03-15')
      expect(formatDateKey(new Date(2026, 0, 5))).toBe('2026-01-05')
    })
  })

  describe('formatShortDate', () => {
    it('formats date keys and Date objects in the given locale', () => {
      inTimezone('America/Los_Angeles')
      expect(formatShortDate('2026-10-05', 'en')).toBe('Mon, Oct 5')
      expect(formatShortDate('2026-10-05', 'de')).toBe('Mo., 5. Okt.')
      expect(formatShortDate(new Date(2026, 9, 5), 'en')).toBe('Mon, Oct 5')
    })
  })

  describe('formatDate', () => {

    it('reads a timestamp as an instant', () => {
      inTimezone('Asia/Kathmandu')
      expect(formatDate('2026-10-05T20:00:00Z', 'en-US')).toBe('10/6/2026')
    })

  })

  describe('formatRelativeDate', () => {
    const today = '2026-10-05'

    it.each([
      ['en', ['in 3 days', '3 days ago', 'tomorrow', 'today']],
      ['de', ['in 3 Tagen', 'vor 3 Tagen', 'morgen', 'heute']],
      ['ja', ['3 日後', '3 日前', '明日', '今日']],
    ])('words the distance in calendar days on the %s locale', (locale, expected) => {
      expect(
        ['2026-10-08', '2026-10-02', '2026-10-06', '2026-10-05'].map((key) =>
          formatRelativeDate(key, locale as string, today)
        )
      ).toEqual(expected)
    })

    it('switches to weeks, months and years as the distance grows', () => {
      expect(formatRelativeDate('2026-10-19', 'en', today)).toBe('in 2 weeks')
      expect(formatRelativeDate('2026-08-05', 'en', today)).toBe('2 months ago')
      expect(formatRelativeDate('2025-10-05', 'en', today)).toBe('last year')
    })

    it('counts a day across a daylight-saving change as one day', () => {
      inTimezone('America/New_York')
      expect(formatRelativeDate('2026-03-08', 'en', '2026-03-09')).toBe('yesterday')
    })

    it('counts from the given today, not the browser day', () => {
      inTimezone('America/Los_Angeles')
      vi.useFakeTimers()
      vi.setSystemTime(new Date('2026-10-06T03:00:00Z'))
      const today = getTodayDateStringInTimezone('America/Los_Angeles')
      expect(formatRelativeDate('2026-10-05', 'en', today)).toBe('today')
      expect(formatRelativeDate('2026-10-06', 'en', today)).toBe('tomorrow')
    })
  })
})
