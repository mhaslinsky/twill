// Generated from backend/app/data/scales.json by scripts/gen-shared-data.mjs.
// Do not edit by hand; run `npm run vocab:gen`.
export const RATING_MIN = 1;
export const RATING_MAX = 5;

export const TEMPERATURE_THRESHOLDS_CELSIUS = {
  cold: { min: -20, max: 30, default: 10 },
  hot: { min: 10, max: 45, default: 25 },
} as const;

export const AVOID_REPEAT_DAYS = { min: 0, max: 30, default: 7 } as const;
export const STYLE_SCORE = { min: 0, max: 100, default: 50 } as const;
export const MEASUREMENT_CONVERSION = {"cm_per_inch":2.54,"in_per_cm":0.393701,"kg_per_lb":0.453592,"lb_per_kg":2.20462} as const;
export const TEMPERATURE_CONVERSION = {"offset":32,"fahrenheit_scale":9,"celsius_scale":5} as const;
