// Questions panel summary for stored wrong-answer explanations: counts, the
// "draft now" button with progress, and the review-queue filter.
import { useEffect, useRef, useState } from "react";
import {
  explanationCounts,
  getDraftingStatus,
  startDrafting,
  type DraftingStatus,
  type QuestionWithExplanations,
} from "../lib/wrongExplanations";

const POLL_MS = 3000;

export default function WrongExplanationsToolbar({ questions, reviewOnly, onReviewOnlyChange, onDrafted }: {
  questions: QuestionWithExplanations[];
  reviewOnly: boolean;
  onReviewOnlyChange: (value: boolean) => void;
  onDrafted: () => void | Promise<void>;
}) {
  const [status, setStatus] = useState<DraftingStatus | null>(null);
  const [error, setError] = useState("");
  const wasRunning = useRef(false);
  // The panel passes a new function each render; polling must not restart for that.
  const drafted = useRef(onDrafted);
  drafted.current = onDrafted;
  const counts = explanationCounts(questions);

  // Pick up a run started elsewhere (another admin, or the scheduler).
  useEffect(() => {
    getDraftingStatus().then(setStatus).catch(() => {});
  }, []);

  // While a run is going, poll it; when it ends, reload the questions once.
  useEffect(() => {
    if (!status?.running) {
      if (wasRunning.current) {
        wasRunning.current = false;
        void drafted.current();
      }
      return;
    }
    wasRunning.current = true;
    const timer = setTimeout(() => {
      getDraftingStatus().then(setStatus).catch(() => setError("Lost track of the drafting run. Reload to check."));
    }, POLL_MS);
    return () => clearTimeout(timer);
  }, [status]);

  async function draftNow() {
    setError("");
    try {
      setStatus(await startDrafting());
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to start drafting.");
    }
  }

  return (
    <section aria-label="Wrong-answer explanations" className="mb-4 rounded-lg border bg-white p-3 text-left text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold uppercase tracking-wide text-gray-500">Wrong-answer explanations</span>
        <span className="rounded-full bg-green-100 px-2 py-0.5 font-medium text-green-800">Approved {counts.approved}</span>
        <span className="rounded-full bg-amber-100 px-2 py-0.5 font-medium text-amber-800">Awaiting review {counts.awaiting}</span>
        {counts.flagged > 0 && (
          <span className="rounded-full bg-red-100 px-2 py-0.5 font-medium text-red-800">Flagged by checks {counts.flagged}</span>
        )}
        <span className="rounded-full bg-gray-100 px-2 py-0.5 font-medium text-gray-600">Using live generation {counts.live}</span>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-3">
        <button type="button" onClick={draftNow} disabled={!!status?.running} className="btn-secondary disabled:opacity-60">
          {status?.running ? "Drafting…" : "Draft explanations now"}
        </button>
        <label className="flex items-center gap-1">
          <input type="checkbox" checked={reviewOnly} onChange={(e) => onReviewOnlyChange(e.target.checked)} />
          Show only questions awaiting review (first explanations first)
        </label>
      </div>
      {status && (status.running || status.finished_at) && (
        <p role="status" className="mt-2 text-gray-600">
          {status.running ? "Drafting in the background: " : "Last run: "}
          {status.drafted} drafted, {status.flagged} flagged by checks, {status.failed} failed
          {status.error ? ` (stopped: ${status.error})` : ""}.
        </p>
      )}
      {error && <p role="alert" className="mt-2 text-red-700">{error}</p>}
      <p className="mt-2 text-gray-500">
        The AI drafts one wrong choice per question; once you approve it, the next wrong choice is drafted.
        Questions without an approved explanation keep using live generation.
      </p>
    </section>
  );
}
