// Review of one question's stored wrong-answer explanations (questions panel).
import { useState } from "react";
import {
  CHECK_LABELS,
  reviewExplanation,
  type QuestionWithExplanations,
  type ReviewAction,
  type WrongExplanation,
} from "../lib/wrongExplanations";

const STATUS: Record<WrongExplanation["status"], { label: string; className: string }> = {
  draft: { label: "Awaiting review", className: "bg-amber-100 text-amber-800" },
  approved: { label: "Approved", className: "bg-green-100 text-green-800" },
  rejected: { label: "Rejected, will be redrafted", className: "bg-gray-200 text-gray-700" },
};

function Entry<Q extends QuestionWithExplanations>({ question, entry, onUpdated }: {
  question: Q;
  entry: WrongExplanation;
  onUpdated: (question: Q) => void;
}) {
  const [text, setText] = useState(entry.explanation);
  const [note, setNote] = useState("");
  const [editing, setEditing] = useState(entry.status !== "approved");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const choice = question.choices.find((c) => c.id === entry.choice_id);
  const name = `choice ${entry.choice_id.toUpperCase()} of ${question.stem}`;

  async function act(action: ReviewAction) {
    setBusy(true); setError("");
    try {
      const edited = text.trim() !== entry.explanation ? text.trim() : undefined;
      const updated = await reviewExplanation(question.id, entry.choice_id, action,
        action === "reject" ? undefined : edited, action === "reject" ? note.trim() || undefined : undefined);
      setNote("");
      setEditing(action !== "approve");
      onUpdated(updated as Q);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to save the review.");
    } finally {
      setBusy(false);
    }
  }

  const lastRejection = entry.rejections[entry.rejections.length - 1];
  return (
    <li className="rounded border bg-white p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-gray-900">
          Choice {entry.choice_id.toUpperCase()}{choice ? ` (${choice.label})` : ""}
        </span>
        <span className={`rounded-full px-2 py-0.5 font-medium ${STATUS[entry.status].className}`}>{STATUS[entry.status].label}</span>
        <span className="text-gray-400">Round {entry.round}{entry.source === "admin" ? " · edited by an admin" : ""}</span>
      </div>

      {entry.checks.length > 0 && (
        <ul role="alert" aria-label={`Check warnings for ${name}`} className="mt-2 list-disc pl-5 text-red-700">
          {entry.checks.map((check) => <li key={check}>{CHECK_LABELS[check] ?? check}</li>)}
        </ul>
      )}
      {entry.note && <p className="mt-1 text-amber-800">{entry.note}</p>}
      {entry.mistake && <p className="mt-1 italic text-gray-500">Intended mistake: {entry.mistake}</p>}
      {entry.status === "rejected" && lastRejection?.note && (
        <p className="mt-1 text-gray-600">Rejected: {lastRejection.note}</p>
      )}

      {editing ? (
        <textarea
          aria-label={`Wrong explanation for ${name}`}
          value={text}
          onChange={(e) => setText(e.target.value)}
          rows={4}
          className="mt-2 w-full rounded border px-2 py-1"
        />
      ) : (
        <p className="mt-2 whitespace-pre-wrap text-gray-800">{entry.explanation}</p>
      )}

      {error && <p role="alert" className="mt-2 text-red-700">{error}</p>}

      <div className="mt-2 flex flex-wrap items-center gap-2">
        {editing ? (
          <>
            <button type="button" disabled={busy || !text.trim()} onClick={() => act("approve")}
              className="rounded bg-green-600 px-3 py-1 font-medium text-white disabled:opacity-60">Approve</button>
            <button type="button" disabled={busy || !text.trim() || text.trim() === entry.explanation} onClick={() => act("save")}
              className="rounded border px-3 py-1 disabled:opacity-60">Save edit</button>
          </>
        ) : (
          <button type="button" disabled={busy} onClick={() => setEditing(true)} className="rounded border px-3 py-1">Edit</button>
        )}
        {entry.status !== "rejected" && (
          <>
            <input
              aria-label={`Reason for rejecting ${name}`}
              placeholder="Reason (guides the redraft)"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              className="min-w-[12rem] flex-1 rounded border px-2 py-1"
            />
            <button type="button" disabled={busy} onClick={() => act("reject")}
              className="rounded border border-red-300 px-3 py-1 text-red-700 disabled:opacity-60">Reject</button>
          </>
        )}
      </div>
    </li>
  );
}

export default function WrongExplanations<Q extends QuestionWithExplanations>({ question, onUpdated }: {
  question: Q;
  onUpdated: (question: Q) => void;
}) {
  const entries = question.wrong_explanations ?? [];
  return (
    <section aria-label={`Wrong-answer explanations for ${question.stem}`} className="mt-3 text-xs">
      <div className="font-semibold text-gray-700">Wrong-answer explanations</div>
      {entries.length === 0 ? (
        <p className="mt-1 text-gray-500">None yet: when this question needs a wrong answer, the assistant writes one live.</p>
      ) : (
        <ul className="mt-2 space-y-2">
          {entries.map((entry) => (
            // Keyed by text too, so a redraft resets the editor.
            <Entry key={`${entry.choice_id}:${entry.status}:${entry.explanation}`} question={question} entry={entry} onUpdated={onUpdated} />
          ))}
        </ul>
      )}
    </section>
  );
}
