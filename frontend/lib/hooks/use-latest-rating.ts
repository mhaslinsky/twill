'use client';

import { skipToken, useMutationState, useQuery, useQueryClient } from '@tanstack/react-query';
import { acceptedRatingKey, ratingKey, useRateHistoryOutfit } from '@/lib/hooks/use-history';

/** The stars of one outfit: the newest choice still being saved, else the saved rating. */
export function useLatestRating(outfitId: string, saved: number | null, onError: () => void) {
  const client = useQueryClient();
  const rate = useRateHistoryOutfit(outfitId);
  const { data: accepted } = useQuery<{ rating: number | null } | null>({
    queryKey: acceptedRatingKey(outfitId), queryFn: skipToken,
  });
  const unsettled = useMutationState({
    filters: {
      mutationKey: ratingKey(outfitId), exact: true, status: 'pending',
      predicate: (mutation) => !(mutation.state.context as { written?: boolean } | undefined)?.written,
    },
    select: (mutation) => mutation.state.variables as number | null,
  });

  const save = async (rating: number | null) => {
    const choices = () => client.getMutationCache().findAll({ mutationKey: ratingKey(outfitId), exact: true });
    const saving = rate.mutateAsync(rating);
    const mine = choices().at(-1);
    // A failure matters only while nothing newer has replaced the choice.
    await saving.catch(() => { if (choices().at(-1) === mine) onError(); });
  };

  return { rating: unsettled.length ? unsettled[unsettled.length - 1] : accepted ? accepted.rating : saved, save };
}
