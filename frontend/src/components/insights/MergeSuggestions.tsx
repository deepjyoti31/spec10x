'use client';

import { useToast } from '@/components/ui/Toast';
import { useMergeSuggestions } from '@/hooks/useMergeSuggestions';
import type { ThemeMergeSuggestion } from '@/lib/api';

// More than a few at once turns a quick decision into a chore.
const MAX_VISIBLE = 3;

function mentions(count: number): string {
  return `${count} ${count === 1 ? 'mention' : 'mentions'}`;
}

export function MergeSuggestions({ onMerged }: { onMerged: () => void }) {
  const { suggestions, busyId, accept, dismiss } = useMergeSuggestions();
  const { showToast } = useToast();

  if (suggestions.length === 0) return null;

  async function handleAccept(suggestion: ThemeMergeSuggestion) {
    try {
      await accept(suggestion);
      showToast(`Merged into "${suggestion.target.name}"`, 'success');
      onMerged();
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Failed to merge themes', 'error');
    }
  }

  async function handleDismiss(suggestion: ThemeMergeSuggestion) {
    try {
      await dismiss(suggestion);
    } catch (err) {
      showToast(err instanceof Error ? err.message : 'Failed to dismiss suggestion', 'error');
    }
  }

  return (
    <section
      aria-label="Suggested merges"
      className="mb-8 rounded-xl p-5"
      style={{ backgroundColor: '#161820', border: '1px solid rgba(175,198,255,0.16)' }}
    >
      <h2 className="text-sm font-semibold text-[#F0F0F3]">
        These themes may be the same problem
        {suggestions.length > MAX_VISIBLE ? ` (${MAX_VISIBLE} of ${suggestions.length})` : ''}
      </h2>
      <p className="mt-1 text-xs text-[#8B8D97]">
        Suggested by AI. Merging counts their evidence together and cannot be undone.
      </p>

      <ul className="mt-4 space-y-3">
        {suggestions.slice(0, MAX_VISIBLE).map((suggestion) => (
          <li
            key={suggestion.id}
            className="flex flex-wrap items-center justify-between gap-4 rounded-lg px-4 py-3"
            style={{ backgroundColor: '#1e1f26' }}
          >
            <div className="min-w-0 flex-1">
              <p className="text-[13px] text-[#F0F0F3]">
                <strong>{suggestion.source.name}</strong>
                <span className="text-[#8B8D97]"> ({mentions(suggestion.source.mention_count)}) into </span>
                <strong>{suggestion.target.name}</strong>
                <span className="text-[#8B8D97]"> ({mentions(suggestion.target.mention_count)})</span>
              </p>
              {suggestion.reason ? (
                <p className="mt-1 text-xs text-[#8B8D97]">{suggestion.reason}</p>
              ) : null}
              {suggestion.source_has_specs ? (
                <p className="mt-1 text-xs text-[#ffb95f]">
                  Specs made from &quot;{suggestion.source.name}&quot; will lose their outcome readout.
                </p>
              ) : null}
            </div>
            <div className="flex flex-shrink-0 items-center gap-2">
              <button
                type="button"
                disabled={busyId !== null}
                onClick={() => void handleDismiss(suggestion)}
                aria-label={`Keep "${suggestion.source.name}" and "${suggestion.target.name}" separate`}
                className="rounded px-3 py-2 text-xs font-medium text-[#c8cad6] transition-colors hover:bg-[#282a30] disabled:cursor-not-allowed disabled:opacity-60"
              >
                Keep separate
              </button>
              <button
                type="button"
                disabled={busyId !== null}
                onClick={() => void handleAccept(suggestion)}
                aria-label={`Merge "${suggestion.source.name}" into "${suggestion.target.name}"`}
                className="rounded px-3 py-2 text-xs font-bold transition-all hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-60"
                style={{ backgroundColor: '#afc6ff', color: '#002d6c' }}
              >
                {busyId === suggestion.id ? 'Saving...' : 'Merge'}
              </button>
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}
