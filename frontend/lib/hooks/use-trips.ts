'use client';

import { useMutation, useQueries, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { useSession } from 'next-auth/react';
import { queryKeys } from '@/lib/hooks/query-keys';
import { api, ApiError } from '@/lib/api';
import { invalidateOutfitCaches } from '@/lib/hooks/cache-invalidation';
import type { Outfit } from '@/lib/hooks/use-outfits';
import { applySessionToken, useSetTokenIfAvailable } from '@/lib/hooks/use-session-token';
import type { Item } from '@/lib/types';

export const MAX_TRIP_DAYS = 14; // Matches TripRequest on the server.

export interface TripRequest {
  destination: string;
  start_date: string;
  end_date: string;
  occasions: string[];
}
export interface Trip extends TripRequest {
  id: string;
  days: { date: string; outfit_id?: string; weather_source: 'forecast' | 'climate'; low: number; high: number }[];
  packing: { item_id: string; name: string | null; count: number; days_worn: number }[];
}
export interface TripDeletePreview {
  revision: string;
  outfits_hash: string;
  planned_days: number;
  unused_outfits: number;
}

export function isTripDeletePreview(value: unknown): value is TripDeletePreview {
  if (!value || typeof value !== 'object') return false;
  const preview = value as Record<string, unknown>;
  return typeof preview.revision === 'string' && preview.revision.length > 0
    && typeof preview.outfits_hash === 'string' && preview.outfits_hash.length > 0
    && Number.isInteger(preview.planned_days) && Number(preview.planned_days) >= 0
    && Number.isInteger(preview.unused_outfits) && Number(preview.unused_outfits) >= 0;
}

export function invalidateTripViews(client: QueryClient) {
  void client.invalidateQueries({ queryKey: queryKeys.trips.all });
  void invalidateOutfitCaches(client);
}

export function useTrips() {
  const { data: session, status } = useSession();
  const client = useQueryClient();
  useSetTokenIfAvailable();
  const trips = useQuery({
    queryKey: queryKeys.trips.list(session?.user?.email),
    queryFn: () => api.get<Trip[]>('/trips'),
    enabled: status !== 'loading',
    meta: { toastsOwnErrors: true },
  });
  const refresh = () => invalidateTripViews(client);
  const plan = useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: (request: TripRequest) => {
      applySessionToken(session);
      return api.post<Trip>('/trips', request);
    },
    onSuccess: refresh,
  });
  const remove = useMutation({
    meta: { toastsOwnErrors: true },
    mutationFn: (request: string | { id: string; preview: TripDeletePreview }) => {
      applySessionToken(session);
      if (typeof request === 'string') return api.delete<void>(`/trips/${request}`);
      const params = new URLSearchParams({ revision: request.preview.revision, outfits_hash: request.preview.outfits_hash });
      return api.delete<void>(`/trips/${request.id}?${params}`);
    },
    onSuccess: refresh,
  });
  return { trips, plan, remove };
}

/** Reads each ID on its own. One that cannot be read is left out, as is one deleted since it was. */
export function useEachById<T>(
  ids: string[],
  queryKey: (id: string) => readonly unknown[],
  path: string,
  enabled: boolean,
) {
  const { status } = useSession();
  const results = useQueries({
    queries: ids.map((id) => ({
      queryKey: queryKey(id),
      queryFn: () => api.get<T>(`${path}/${id}`),
      enabled: enabled && status !== 'loading',
      meta: { toastsOwnErrors: true },
    })),
  });
  return {
    found: new Map(results.flatMap(({ data, error }, index) => (
      data && !(error instanceof ApiError && error.status === 404) ? [[ids[index], data] as const] : []
    ))),
    settled: results.every((result) => !result.isPending),
    failed: results.some(({ error }) => error && !(error instanceof ApiError && error.status === 404)),
  };
}

/** The outfits of a trip's days, for their pictures. */
export function useTripOutfits(trip: Trip, enabled: boolean) {
  const ids = Array.from(new Set(trip.days.flatMap((day) => day.outfit_id ?? [])));
  return useEachById<Outfit>(ids, queryKeys.outfit, '/outfits', enabled);
}

/** Packed pieces read on their own, for the ones no day outfit holds. */
export function useTripPieces(ids: string[], enabled: boolean) {
  return useEachById<Item>(ids, queryKeys.item, '/items', enabled).found;
}
