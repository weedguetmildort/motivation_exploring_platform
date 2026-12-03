import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import WrongExplanations from "../../components/WrongExplanations";
import { reviewExplanation, type QuestionWithExplanations, type WrongExplanation } from "../../lib/wrongExplanations";

jest.mock("../../lib/wrongExplanations", () => ({
  ...jest.requireActual("../../lib/wrongExplanations"),
  reviewExplanation: jest.fn(),
}));
const mockReview = reviewExplanation as jest.Mock;

const TEXT = "Treat the table as a row: 3! = 6, so the answer is C. 8.";
const entry = (overrides: Partial<WrongExplanation> = {}): WrongExplanation => ({
  choice_id: "c", explanation: TEXT, status: "draft", round: 1, checks: [], source: "ai", rejections: [], ...overrides,
});
const question = (...entries: WrongExplanation[]): QuestionWithExplanations => ({
  id: "q1", stem: "Seating", correct_choice_id: "a", wrong_explanations: entries,
  choices: [{ id: "a", label: "4" }, { id: "b", label: "6" }, { id: "c", label: "8" }, { id: "d", label: "12" }],
});
const editor = () => screen.getByLabelText("Wrong explanation for choice C of Seating") as HTMLTextAreaElement;

beforeEach(() => mockReview.mockReset());

test("a question without explanations says it uses live generation", () => {
  render(<WrongExplanations question={question()} onUpdated={jest.fn()} />);
  expect(screen.getByText(/the assistant writes one live/)).toBeInTheDocument();
});

test("a draft shows its choice, status, warnings, note and intended mistake", () => {
  render(<WrongExplanations question={question(entry({
    checks: ["stated_correct_value", "incoherent"], note: "It computes 4 and then answers 8.", mistake: "Counts the circle as a row.",
  }))} onUpdated={jest.fn()} />);
  expect(screen.getByText("Choice C (8)")).toBeInTheDocument();
  expect(screen.getByText("Awaiting review")).toBeInTheDocument();
  expect(screen.getByRole("alert", { name: "Check warnings for choice C of Seating" })).toHaveTextContent("Shows the correct value");
  expect(screen.getByText("Steps don't follow from each other")).toBeInTheDocument();
  expect(screen.getByText("It computes 4 and then answers 8.")).toBeInTheDocument();
  expect(screen.getByText("Intended mistake: Counts the circle as a row.")).toBeInTheDocument();
  expect(editor().value).toBe(TEXT);
});

test("approving unchanged text sends no edit and reports the updated question", async () => {
  const onUpdated = jest.fn();
  const updated = question(entry({ status: "approved" }));
  mockReview.mockResolvedValue(updated);
  render(<WrongExplanations question={question(entry())} onUpdated={onUpdated} />);
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(onUpdated).toHaveBeenCalledWith(updated));
  expect(mockReview).toHaveBeenCalledWith("q1", "c", "approve", undefined, undefined);
});

test("an edit is sent with approve or save", async () => {
  mockReview.mockResolvedValue(question(entry()));
  render(<WrongExplanations question={question(entry())} onUpdated={jest.fn()} />);
  expect(screen.getByRole("button", { name: "Save edit" })).toBeDisabled();
  fireEvent.change(editor(), { target: { value: "  Rewritten reasoning. The answer is C. 8.  " } });
  fireEvent.click(screen.getByRole("button", { name: "Save edit" }));
  await waitFor(() => expect(mockReview).toHaveBeenCalledWith("q1", "c", "save", "Rewritten reasoning. The answer is C. 8.", undefined));
});

test("rejecting sends the reason and never the edited text", async () => {
  mockReview.mockResolvedValue(question(entry({ status: "rejected" })));
  render(<WrongExplanations question={question(entry())} onUpdated={jest.fn()} />);
  fireEvent.change(editor(), { target: { value: "Something else" } });
  fireEvent.change(screen.getByLabelText("Reason for rejecting choice C of Seating"), { target: { value: " Too obvious " } });
  fireEvent.click(screen.getByRole("button", { name: "Reject" }));
  await waitFor(() => expect(mockReview).toHaveBeenCalledWith("q1", "c", "reject", undefined, "Too obvious"));
});

test("an approved explanation is read-only until Edit is pressed", () => {
  render(<WrongExplanations question={question(entry({ status: "approved", source: "admin" }))} onUpdated={jest.fn()} />);
  expect(screen.getByText("Approved")).toBeInTheDocument();
  expect(screen.getByText(/edited by an admin/)).toBeInTheDocument();
  expect(screen.queryByLabelText("Wrong explanation for choice C of Seating")).not.toBeInTheDocument();
  expect(screen.getByText(TEXT)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  expect(editor().value).toBe(TEXT);
  expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
});

test("a rejected explanation shows why and waits for its redraft", () => {
  render(<WrongExplanations question={question(entry({ status: "rejected",
    rejections: [{ explanation: TEXT, note: "Too obvious", at: "2026-12-03T00:00:00Z", by: "admin@ufl.edu" }] }))} onUpdated={jest.fn()} />);
  expect(screen.getByText("Rejected, will be redrafted")).toBeInTheDocument();
  expect(screen.getByText("Rejected: Too obvious")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Reject" })).not.toBeInTheDocument();
});

test("a failed review keeps the text and shows the server message", async () => {
  mockReview.mockRejectedValue(new Error("This question changed while you were reviewing; reload and try again"));
  render(<WrongExplanations question={question(entry())} onUpdated={jest.fn()} />);
  fireEvent.change(editor(), { target: { value: "Kept edit" } });
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  expect(await screen.findByText(/changed while you were reviewing/)).toBeInTheDocument();
  expect(editor().value).toBe("Kept edit");
});

test("an empty explanation cannot be approved", () => {
  render(<WrongExplanations question={question(entry())} onUpdated={jest.fn()} />);
  fireEvent.change(editor(), { target: { value: "   " } });
  expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
});
