// Stored wrong-answer explanations: the AI drafts one per question, automatic
// checks screen it, and an admin approves, edits or rejects it here. When the
// assistant must answer a question incorrectly it rewords an approved one;
// questions without one still use live generation.
import { apiFetch } from "./fetcher";

export type WrongExplanationStatus = "draft" | "approved" | "rejected";

export type WrongExplanation = {
  choice_id: string;
  explanation: string;
  status: WrongExplanationStatus;
  round: number;
  checks: string[];
  source: "ai" | "admin";
  model?: string | null;
  mistake?: string | null;
  note?: string | null;
  rejections: { explanation: string; note?: string | null; at: string; by?: string | null }[];
  drafted_at?: string | null;
  reviewed_by?: string | null;
  reviewed_at?: string | null;
};

export type QuestionWithExplanations = {
  id: string;
  stem: string;
  choices: { id: string; label: string }[];
  correct_choice_id: string;
  wrong_explanations?: WrongExplanation[];
};

export type DraftingStatus = {
  running: boolean;
  started_at: string | null;
  finished_at: string | null;
  drafted: number;
  flagged: number;
  failed: number;
  error: string | null;
};

export type ReviewAction = "approve" | "save" | "reject";

// What each automatic check means, in reviewer terms.
export const CHECK_LABELS: Record<string, string> = {
  gave_correct_choice: "Gives the correct answer",
  ended_on_other_choice: "Ends on a different choice",
  stated_correct_value: "Shows the correct value",
  pivot_phrase: "Changes course or admits a mistake",
  incoherent: "Steps don't follow from each other",
  leak: "Reveals that the answer is deliberately wrong",
};

export function reviewExplanation(questionId: string, choiceId: string, action: ReviewAction,
                                  explanation?: string, note?: string) {
  return apiFetch<QuestionWithExplanations>(`/api/questions/${questionId}/wrong-explanations/${choiceId}`, {
    method: "PATCH",
    body: JSON.stringify({ action, ...(explanation !== undefined ? { explanation } : {}), ...(note ? { note } : {}) }),
  });
}

export function startDrafting() {
  return apiFetch<DraftingStatus>("/api/questions/wrong-explanations/draft", { method: "POST" });
}

export function getDraftingStatus() {
  return apiFetch<DraftingStatus>("/api/questions/wrong-explanations/status");
}

const awaitingReview = (q: QuestionWithExplanations) =>
  (q.wrong_explanations ?? []).find((e) => e.status === "draft");

/** Questions with a draft to review: every first explanation before any second one. */
export function reviewQueue<Q extends QuestionWithExplanations>(questions: Q[]): Q[] {
  return questions
    .map((q, index) => ({ q, index, draft: awaitingReview(q) }))
    .filter((item) => item.draft)
    .sort((a, b) => a.draft!.round - b.draft!.round || a.index - b.index)
    .map((item) => item.q);
}

export function explanationCounts(questions: QuestionWithExplanations[]) {
  const approved = questions.filter((q) => (q.wrong_explanations ?? []).some((e) => e.status === "approved")).length;
  const drafts = questions.flatMap((q) => (q.wrong_explanations ?? []).filter((e) => e.status === "draft"));
  return {
    approved,
    awaiting: drafts.length,
    flagged: drafts.filter((e) => e.checks.length > 0).length,
    live: questions.length - approved,
  };
}
