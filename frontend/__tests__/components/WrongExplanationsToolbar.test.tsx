import type { ComponentProps } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import WrongExplanationsToolbar from "../../components/WrongExplanationsToolbar";
import { getDraftingStatus, startDrafting, type QuestionWithExplanations } from "../../lib/wrongExplanations";

jest.mock("../../lib/wrongExplanations", () => ({
  ...jest.requireActual("../../lib/wrongExplanations"),
  getDraftingStatus: jest.fn(),
  startDrafting: jest.fn(),
}));
const mockStatus = getDraftingStatus as jest.Mock;
const mockStart = startDrafting as jest.Mock;

const idle = { running: false, started_at: null, finished_at: null, drafted: 0, flagged: 0, failed: 0, error: null };
const questions: QuestionWithExplanations[] = [
  { id: "q1", stem: "A", choices: [], correct_choice_id: "a", wrong_explanations: [
    { choice_id: "b", explanation: "x", status: "approved", round: 1, checks: [], source: "ai", rejections: [] }] },
  { id: "q2", stem: "B", choices: [], correct_choice_id: "a", wrong_explanations: [
    { choice_id: "c", explanation: "y", status: "draft", round: 1, checks: ["pivot_phrase"], source: "ai", rejections: [] }] },
  { id: "q3", stem: "C", choices: [], correct_choice_id: "a" },
];

function renderToolbar(overrides: Partial<ComponentProps<typeof WrongExplanationsToolbar>> = {}) {
  const props = { questions, reviewOnly: false, onReviewOnlyChange: jest.fn(), onDrafted: jest.fn(), ...overrides };
  render(<WrongExplanationsToolbar {...props} />);
  return props;
}

beforeEach(() => {
  jest.useRealTimers();
  mockStatus.mockReset().mockResolvedValue(idle);
  mockStart.mockReset();
});

test("shows the counts", async () => {
  renderToolbar();
  expect(screen.getByText("Approved 1")).toBeInTheDocument();
  expect(screen.getByText("Awaiting review 1")).toBeInTheDocument();
  expect(screen.getByText("Flagged by checks 1")).toBeInTheDocument();
  expect(screen.getByText("Using live generation 2")).toBeInTheDocument();
  await waitFor(() => expect(mockStatus).toHaveBeenCalled());
});

test("the review filter is a checkbox the panel controls", async () => {
  const props = renderToolbar();
  fireEvent.click(screen.getByRole("checkbox", { name: /Show only questions awaiting review/ }));
  expect(props.onReviewOnlyChange).toHaveBeenCalledWith(true);
  await waitFor(() => expect(mockStatus).toHaveBeenCalled());
});

test("drafting runs in the background, is polled, and reloads the questions when done", async () => {
  jest.useFakeTimers();
  mockStart.mockResolvedValue({ ...idle, running: true, started_at: "2026-12-03T00:00:00Z" });
  mockStatus.mockResolvedValueOnce(idle)
    .mockResolvedValueOnce({ ...idle, running: true, drafted: 3 })
    .mockResolvedValueOnce({ ...idle, running: false, drafted: 5, flagged: 1, finished_at: "2026-12-03T00:01:00Z" });
  const props = renderToolbar();
  await act(async () => {});
  fireEvent.click(screen.getByRole("button", { name: "Draft explanations now" }));
  expect(await screen.findByRole("button", { name: "Drafting…" })).toBeDisabled();
  await act(async () => { jest.advanceTimersByTime(3000); });
  expect(await screen.findByText(/Drafting in the background: 3 drafted/)).toBeInTheDocument();
  expect(props.onDrafted).not.toHaveBeenCalled();
  await act(async () => { jest.advanceTimersByTime(3000); });
  expect(await screen.findByText(/Last run: 5 drafted, 1 flagged by checks, 0 failed/)).toBeInTheDocument();
  expect(props.onDrafted).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "Draft explanations now" })).toBeEnabled();
});

test("a run already going elsewhere is picked up on load", async () => {
  mockStatus.mockResolvedValueOnce({ ...idle, running: true, drafted: 2 });
  renderToolbar();
  expect(await screen.findByRole("button", { name: "Drafting…" })).toBeDisabled();
});

test("a run that stopped on an error says so", async () => {
  mockStatus.mockResolvedValueOnce({ ...idle, finished_at: "2026-12-03T00:01:00Z", error: "RuntimeError" });
  renderToolbar();
  expect(await screen.findByText(/stopped: RuntimeError/)).toBeInTheDocument();
});

test("a failed start shows the server message", async () => {
  mockStart.mockRejectedValue(new Error("Admin only"));
  renderToolbar();
  fireEvent.click(screen.getByRole("button", { name: "Draft explanations now" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Admin only");
});
