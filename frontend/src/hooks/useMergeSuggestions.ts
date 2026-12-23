/**
 * Spec10x: useMergeSuggestions Hook
 *
 * Pairs of themes that seem to describe the same problem, with the two ways to
 * answer each one.
 */

'use client';

import { useCallback, useEffect, useState } from 'react';

import { useAuth } from './useAuth';
import { api, ThemeMergeSuggestion } from '@/lib/api';

export function useMergeSuggestions() {
  const { token } = useAuth();
  const [suggestions, setSuggestions] = useState<ThemeMergeSuggestion[]>([]);
  const [busyId, setBusyId] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (!token) return;
    try {
      setSuggestions(await api.listThemeMergeSuggestions(token));
    } catch {
      // Suggestions are an extra. The page works without them.
      setSuggestions([]);
    }
  }, [token]);

  useEffect(() => {
    void load();
  }, [load]);

  /** Runs one answer, then reloads: a merge can settle other pairs as well. */
  const answer = useCallback(
    async (suggestion: ThemeMergeSuggestion, send: (authToken: string) => Promise<unknown>) => {
      if (!token) return;
      setBusyId(suggestion.id);
      try {
        await send(token);
        await load();
      } finally {
        setBusyId(null);
      }
    },
    [load, token]
  );

  const accept = useCallback(
    (suggestion: ThemeMergeSuggestion) =>
      answer(suggestion, (authToken) =>
        api.mergeTheme(authToken, suggestion.target.id, suggestion.source.id)
      ),
    [answer]
  );

  const dismiss = useCallback(
    (suggestion: ThemeMergeSuggestion) =>
      answer(suggestion, (authToken) =>
        api.dismissThemeMergeSuggestion(authToken, suggestion.id)
      ),
    [answer]
  );

  return { suggestions, busyId, accept, dismiss };
}
