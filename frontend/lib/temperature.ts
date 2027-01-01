import { TEMPERATURE_CONVERSION } from '@/lib/generated/scales';

export type TempUnit = 'celsius' | 'fahrenheit';

export function toF(celsius: number): number {
  return celsius * TEMPERATURE_CONVERSION.fahrenheit_scale / TEMPERATURE_CONVERSION.celsius_scale + TEMPERATURE_CONVERSION.offset;
}

export function toCelsius(fahrenheit: number): number {
  return (fahrenheit - TEMPERATURE_CONVERSION.offset) * TEMPERATURE_CONVERSION.celsius_scale / TEMPERATURE_CONVERSION.fahrenheit_scale;
}

export function formatTemp(celsius: number, unit: TempUnit): string {
  if (unit === 'fahrenheit') {
    return `${Math.round(toF(celsius))}°F`;
  }
  return `${Math.round(celsius)}°C`;
}

export function tempSymbol(unit: TempUnit): string {
  return unit === 'fahrenheit' ? '°F' : '°C';
}

export function displayValue(celsius: number, unit: TempUnit): number {
  return unit === 'fahrenheit' ? Math.round(toF(celsius)) : Math.round(celsius);
}
