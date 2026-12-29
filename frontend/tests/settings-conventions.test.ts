import { readFileSync } from 'node:fs';
import { expect, it } from 'vitest';

it.each(['en', 'de', 'fr', 'it', 'ja', 'ko', 'zh-CN', 'zh-TW'])('R1-7: %s approximate location notice includes the reason', (locale) => {
  const catalog = JSON.parse(readFileSync(`messages/${locale}/settings.json`, 'utf8'));
  expect(catalog.location.approximateDetectedWithReason).toContain('{reason}');
});
