import {
  explanationCounts,
  getDraftingStatus,
  reviewExplanation,
  reviewQueue,
  startDrafting,
  type QuestionWithExplanations,
  type WrongExplanation,
} from "../../lib/wrongExplanations";
import { apiFetch } from "../../lib/fetcher";

jest.mock("../../lib/fetcher", () => ({ apiFetch: jest.fn() }));
const mockApiFetch = apiFetch as jest.Mock;

const entry = (choice_id: string, status: WrongExplanation["status"], round = 1, checks: string[] = []): WrongExplanation => ({
  choice_id, status, round, checks, explanation: `Reasoning for ${choice_id}.`, source: "ai", rejections: [],
});
const question = (id: string, ...entries: WrongExplanation[]): QuestionWithExplanations => ({
  id, stem: `Q ${id}`, choices: [{ id: "a", label: "1" }, { id: "b", label: "2" }], correct_choice_id: "a", wrong_explanations: entries,
});

beforeEach(() => mockApiFetch.mockReset().mockResolvedValue({}));

test("review sends the action, an edit and a note", async () => {
  await reviewExplanation("q1", "b", "approve", "Edited text");
  await reviewExplanation("q1", "b", "reject", undefined, "Too obvious");
  await reviewExplanation("q1", "b", "save");
  expect(mockApiFetch.mock.calls.map(([url, init]) => [url, JSON.parse(init.body)])).toEqual([
    ["/api/questions/q1/wrong-explanations/b", { action: "approve", explanation: "Edited text" }],
    ["/api/questions/q1/wrong-explanations/b", { action: "reject", note: "Too obvious" }],
    ["/api/questions/q1/wrong-explanations/b", { action: "save" }],
  ]);
  expect(mockApiFetch.mock.calls[0][1].method).toBe("PATCH");
});

test("drafting is started and watched through the questions API", async () => {
  await startDrafting();
  await getDraftingStatus();
  expect(mockApiFetch).toHaveBeenNthCalledWith(1, "/api/questions/wrong-explanations/draft", { method: "POST" });
  expect(mockApiFetch).toHaveBeenNthCalledWith(2, "/api/questions/wrong-explanations/status");
});

test("the review queue lists every first explanation before any second one", () => {
  const questions = [
    question("second-round", entry("b", "approved"), entry("c", "draft", 2)),
    question("done", entry("b", "approved")),
    question("first-a", entry("b", "draft")),
    question("nothing"),
    question("first-b", entry("b", "draft")),
  ];
  expect(reviewQueue(questions).map((q) => q.id)).toEqual(["first-a", "first-b", "second-round"]);
});

test("counts approved, awaiting, flagged and live questions", () => {
  const questions = [
    question("approved", entry("b", "approved")),
    question("both", entry("b", "approved"), entry("c", "draft", 2, ["pivot_phrase"])),
    question("draft", entry("b", "draft")),
    question("rejected", entry("b", "rejected")),
    question("none"),
  ];
  expect(explanationCounts(questions)).toEqual({ approved: 2, awaiting: 2, flagged: 1, live: 3 });
});

test("questions without the field count as live", () => {
  expect(explanationCounts([{ ...question("old"), wrong_explanations: undefined }])).toEqual({ approved: 0, awaiting: 0, flagged: 0, live: 1 });
});
