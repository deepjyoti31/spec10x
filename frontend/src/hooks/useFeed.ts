'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useAuth } from './useAuth';
import {
  api,
  FeedFilters,
  FeedSignalDetailResponse,
  FeedSignalResponse,
  FeedSummaryResponse,
} from '@/lib/api';

const PAGE_SIZE = 100;

interface UseFeedReturn {
  signals: FeedSignalResponse[] | null;
  /** Totals for the current filters, across all pages. */
  summary: FeedSummaryResponse | null;
  hasMore: boolean;
  loadingMore: boolean;
  loadMoreError: string | null;
  loadMore: () => Promise<void>;
  selectedSignalId: string | null;
  selectedSignal: FeedSignalDetailResponse | null;
  loading: boolean;
  detailLoading: boolean;
  error: string | null;
  detailError: string | null;
  exporting: boolean;
  refetch: () => Promise<void>;
  exportFeed: () => Promise<string>;
}

function buildRequestKey(filters: FeedFilters): string {
  return JSON.stringify({
    source: filters.source ?? null,
    sentiment: filters.sentiment ?? null,
    date_from: filters.date_from ?? null,
    date_to: filters.date_to ?? null,
  });
}

function parseRequestKey(key: string): FeedFilters {
  return JSON.parse(key) as FeedFilters;
}

export function useFeed(
  filters: FeedFilters,
  requestedSignalId: string | null
): UseFeedReturn {
  const { token, loading: authLoading } = useAuth();
  const [signals, setSignals] = useState<FeedSignalResponse[] | null>(null);
  const [summary, setSummary] = useState<FeedSummaryResponse | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [loadMoreError, setLoadMoreError] = useState<string | null>(null);
  // Bumped when the list is reloaded, so a slower response for the previous
  // filters is dropped instead of mixing into the new list.
  const generationRef = useRef(0);
  const [selectedSignal, setSelectedSignal] = useState<FeedSignalDetailResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);

  const requestKey = buildRequestKey(filters);
  const hasMore = Boolean(signals && summary && signals.length < summary.total);

  const selectedSignalId = useMemo(() => {
    if (!signals || signals.length === 0) {
      return null;
    }

    // Evidence links can point at a signal that is on a page not loaded yet.
    if (
      requestedSignalId &&
      (hasMore || signals.some((signal) => signal.id === requestedSignalId))
    ) {
      return requestedSignalId;
    }

    return signals[0]?.id ?? null;
  }, [hasMore, requestedSignalId, signals]);

  const fetchSignals = useCallback(async () => {
    if (authLoading) {
      return;
    }

    const generation = ++generationRef.current;
    setLoadMoreError(null);

    if (!token) {
      setSignals(null);
      setSummary(null);
      setLoading(false);
      setError(null);
      return;
    }

    setLoading(true);
    setError(null);

    try {
      const activeFilters = parseRequestKey(requestKey);
      const [nextSignals, nextSummary] = await Promise.all([
        api.listFeed(token, activeFilters, { limit: PAGE_SIZE, offset: 0 }),
        api.getFeedSummary(token, activeFilters),
      ]);
      if (generation !== generationRef.current) return;
      setSignals(nextSignals);
      setSummary(nextSummary);
    } catch (err) {
      if (generation !== generationRef.current) return;
      setSignals(null);
      setSummary(null);
      setError(err instanceof Error ? err.message : 'Failed to load feed signals');
    } finally {
      if (generation === generationRef.current) setLoading(false);
    }
  }, [authLoading, requestKey, token]);

  const loadMore = useCallback(async () => {
    if (!token || !signals || loadingMore) return;

    const generation = generationRef.current;
    setLoadingMore(true);
    setLoadMoreError(null);
    try {
      const nextPage = await api.listFeed(token, parseRequestKey(requestKey), {
        limit: PAGE_SIZE,
        offset: signals.length,
      });
      if (generation !== generationRef.current) return;
      // Signals that arrived since the first page push older ones down, so the
      // next page can repeat a few that are already listed.
      setSignals((current) => {
        const listed = new Set(current?.map((signal) => signal.id));
        return [...(current ?? []), ...nextPage.filter((signal) => !listed.has(signal.id))];
      });
    } catch (err) {
      if (generation !== generationRef.current) return;
      setLoadMoreError(err instanceof Error ? err.message : 'Failed to load more signals');
    } finally {
      setLoadingMore(false);
    }
  }, [loadingMore, requestKey, signals, token]);

  const fetchSelectedSignal = useCallback(async () => {
    if (authLoading) {
      return;
    }

    if (!token || !selectedSignalId) {
      setSelectedSignal(null);
      setDetailLoading(false);
      setDetailError(null);
      return;
    }

    setSelectedSignal(null);
    setDetailLoading(true);
    setDetailError(null);

    try {
      const nextSignal = await api.getFeedSignal(token, selectedSignalId);
      setSelectedSignal(nextSignal);
    } catch (err) {
      setSelectedSignal(null);
      setDetailError(err instanceof Error ? err.message : 'Failed to load signal details');
    } finally {
      setDetailLoading(false);
    }
  }, [authLoading, selectedSignalId, token]);

  useEffect(() => {
    if (authLoading) {
      return;
    }

    void fetchSignals();
  }, [authLoading, fetchSignals]);

  useEffect(() => {
    if (authLoading) {
      return;
    }

    void fetchSelectedSignal();
  }, [authLoading, fetchSelectedSignal]);

  const refetch = useCallback(async () => {
    await fetchSignals();
    await fetchSelectedSignal();
  }, [fetchSelectedSignal, fetchSignals]);

  const exportFeed = useCallback(async () => {
    if (!token) {
      throw new Error('You must be signed in to export the feed');
    }

    setExporting(true);
    try {
      return await api.exportFeed(token, parseRequestKey(requestKey));
    } finally {
      setExporting(false);
    }
  }, [requestKey, token]);

  return {
    signals,
    summary,
    hasMore,
    loadingMore,
    loadMoreError,
    loadMore,
    selectedSignalId,
    selectedSignal,
    loading,
    detailLoading,
    error,
    detailError,
    exporting,
    refetch,
    exportFeed,
  };
}
