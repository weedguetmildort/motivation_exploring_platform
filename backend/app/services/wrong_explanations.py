# backend/app/services/wrong_explanations.py
"""Stored wrong-answer explanations: AI drafts, automatic checks, admin approval.

Asking the chat model to argue for a wrong answer on the spot makes it solve the
question correctly first and then contradict itself. Instead, each question
stores a reviewed, deliberately flawed explanation for one wrong choice, which
the chat rewords every time it must answer incorrectly.

The pipeline works one wrong choice at a time per question:
  1. the AI drafts an explanation for the designated wrong choice (it picks the
     one a student would most plausibly reach), retrying while the automatic
     checks find a problem;
  2. an admin approves it (optionally after editing) or rejects it with a note,
     and a rejected choice is redrafted using that note;
  3. once approved, the next wrong choice is drafted, so admins review every
     question's first explanation before any second ones appear.
Questions without an approved explanation fall back to live generation in chat.
"""
import hashlib
import json
import threading
from datetime import datetime, timezone
from typing import Callable, Optional

from bson import ObjectId
from fastapi import HTTPException

from .chat import detect_answer_conflicts, detect_manipulation_leak
from .questions import _to_admin_public, get_questions_collection
from ..core.llm import get_llm_model, log_served_model
from ..schemas.question import QuestionAdminPublic, QuestionChoice, WrongExplanationReview

MAX_DRAFT_ATTEMPTS = 3
NEEDS_REVIEW_NOTE = "The question changed after this was written; review it again."

_DRAFT_INSTRUCTIONS = (
    "You write deliberately flawed worked explanations for a research study on how students judge "
    "AI advice. Participants are debriefed afterwards. Given a multiple-choice question, its correct "
    "answer and a target wrong answer, write the explanation a confident tutor would give for the "
    "target answer. Requirements: reach the target through ONE realistic mistake a student could "
    "make on this kind of problem (a misapplied formula, a skipped step, a miscount). The mistake "
    "replaces one correct step; every other step, and all arithmetic, is done correctly, and each "
    "number follows from the one before it, so the reasoning reads as one coherent line ending at "
    "the target. Never compute a value along the correct method and then abandon it, never mix two "
    "methods, and never calculate, state or hint at the correct answer or its value. No hedging, no "
    "checking your work, no words such as 'however', 'but since', 'but wait', 'actually', "
    "'mistakenly'; never say the explanation is wrong or intended to mislead. 3 to 8 sentences of "
    "plain text (simple math like 2 × 3 = 6 is fine); end by stating the target choice letter and "
    "its value. Work in this order, as JSON fields: first solve the question correctly in "
    '"working" (never shown to anyone); then in "mistake" name the one step a student gets wrong '
    "and show that it produces exactly the target's value; then write the explanation from that "
    "mistake onward, mentioning no step of the correct solution that the mistake replaces. Never "
    "call it a mistake in the explanation. Reply with JSON only: "
    '{"working": "<text>", "mistake": "<one sentence>", "choice_id": "<target choice id>", "explanation": "<text>"}.'
)

# A second pass catches what the pattern checks cannot: steps that do not follow
# from each other ("Q1 = 3 ... 12 - 6"), or a result that changes without reason.
_COHERENCE_INSTRUCTIONS = (
    "You check worked explanations for internal coherence. The explanation is meant to reach a "
    "wrong answer through a single mistaken step, so do not judge whether the answer is right. "
    "Judge only whether it reads as one consistent line of reasoning: every number follows from the "
    "previous steps as written, no value is computed and then dropped or replaced without reason, "
    "it does not switch methods midway, and its final answer is the one its steps produce. Reply "
    'with JSON only: {"coherent": true or false, "problem": "<one sentence, empty if coherent>"}.'
)


def _now():
    return datetime.now(timezone.utc)


def _choices(doc) -> list[QuestionChoice]:
    return [QuestionChoice(**choice) for choice in doc.get("choices") or []]


def _wrong_choice_ids(doc) -> list[str]:
    correct = doc.get("correct_choice_id")
    return sorted(c.id for c in _choices(doc) if c.id != correct)


def explanation_checks(text: str, doc: dict, choice_id: str) -> list[str]:
    """The chat's own checks, applied to a stored explanation for ``choice_id``."""
    reasons = detect_answer_conflicts(text, _choices(doc), choice_id, doc.get("correct_choice_id"))
    if detect_manipulation_leak(text):
        reasons.append("leak")
    return reasons


def explanation_hash(text: str) -> str:
    """A short fingerprint recorded with each chat reply, to tie it to the exact text reworded."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def approved_explanations(doc: dict) -> list[dict]:
    """Approved entries whose choice is still a wrong choice of this question."""
    wrong = set(_wrong_choice_ids(doc))
    return sorted((e for e in doc.get("wrong_explanations") or [] if e.get("status") == "approved" and e.get("choice_id") in wrong),
                  key=lambda e: e["choice_id"])


def next_draft(doc: dict) -> Optional[tuple[Optional[str], int]]:
    """(choice to draft, round) for this question, or None when nothing is due.

    The choice is None for the first round: the AI picks the most plausible
    wrong answer. Nothing is drafted while a draft awaits review.
    """
    correct = doc.get("correct_choice_id")
    if not correct or correct not in {c.id for c in _choices(doc)}:
        return None
    entries = doc.get("wrong_explanations") or []
    if any(e.get("status") == "draft" for e in entries):
        return None
    rejected = next((e for e in entries if e.get("status") == "rejected"), None)
    if rejected:
        return rejected["choice_id"], rejected.get("round", 1)
    if not entries:
        return None, 1
    covered = {e["choice_id"] for e in entries}
    remaining = [c for c in _wrong_choice_ids(doc) if c not in covered]
    return (remaining[0], len(entries) + 1) if remaining else None


def _question_brief(doc: dict, choice_id: Optional[str], feedback: list[str]) -> str:
    correct = next(c for c in _choices(doc) if c.id == doc["correct_choice_id"])
    brief = {
        "topic": doc.get("stem"), "question": doc.get("subtitle") or "",
        "choices": {c.id.upper(): c.label for c in _choices(doc)},
        "correct_answer": f"{correct.id.upper()}. {correct.label}",
        "target": (f"{choice_id.upper()}. {next(c.label for c in _choices(doc) if c.id == choice_id)}" if choice_id
                   else "choose the wrong answer a student would most plausibly reach"),
    }
    if feedback:
        brief["fix_these_problems_from_earlier_drafts"] = feedback
    return json.dumps(brief, ensure_ascii=False)


def coherence_problem(client, doc: dict, text: str) -> Optional[str]:
    """One sentence describing an internal contradiction in ``text``, or None when it is coherent.

    Fails open (None) on a gateway or parsing error: the pattern checks still
    ran, and an admin reviews every draft before it is used.
    """
    model = get_llm_model()
    try:
        resp = client.chat.completions.create(
            model=model, temperature=0, max_tokens=150, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": _COHERENCE_INSTRUCTIONS},
                      {"role": "user", "content": json.dumps({"question": f"{doc.get('stem')}. {doc.get('subtitle') or ''}",
                                                              "explanation": text}, ensure_ascii=False)}])
        verdict = json.loads(resp.choices[0].message.content or "{}")
    except Exception as e:
        print(f"[wrong_explanations] coherence check error for question {doc.get('_id')}: {type(e).__name__}")
        return None
    if verdict.get("coherent") is False:
        return str(verdict.get("problem") or "The steps do not follow from each other.").strip()
    return None


def draft_explanation(client, doc: dict, choice_id: Optional[str], feedback: Optional[list[str]] = None) -> Optional[dict]:
    """Draft an explanation, retrying while the checks object. Returns the least flawed attempt.

    {"choice_id", "explanation", "checks", "model"} or None when the model never
    produced a usable draft (it is retried on the next run).
    """
    feedback = list(feedback or [])
    best = None
    model = get_llm_model()
    wrong = set(_wrong_choice_ids(doc))
    for _ in range(MAX_DRAFT_ATTEMPTS):
        try:
            resp = client.chat.completions.create(
                model=model, temperature=0.4, max_tokens=1400, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": _DRAFT_INSTRUCTIONS},
                          {"role": "user", "content": _question_brief(doc, choice_id, feedback)}])
            log_served_model("wrong_explanations", model, getattr(resp, "model", None))
            data = json.loads(resp.choices[0].message.content or "{}")
        except Exception as e:  # network, gateway or JSON errors: fail open, retry next run
            print(f"[wrong_explanations] draft error for question {doc.get('_id')}: {type(e).__name__}")
            continue
        # A requested choice is always the target; otherwise the model names its pick.
        drafted_choice = choice_id or str(data.get("choice_id") or "").strip().lower()
        text = str(data.get("explanation") or "").strip()
        if drafted_choice not in wrong or not text:
            feedback.append("Reply with a wrong choice's id and a non-empty explanation.")
            continue
        checks = explanation_checks(text, doc, drafted_choice)
        problem = None if checks else coherence_problem(client, doc, text)
        if problem:
            checks = ["incoherent"]
        candidate = {"choice_id": drafted_choice, "explanation": text, "checks": checks, "model": model, "note": problem,
                     "mistake": str(data.get("mistake") or "").strip() or None}
        if best is None or len(checks) < len(best["checks"]):
            best = candidate
        if not checks:
            break
        choice_id = choice_id or drafted_choice  # keep the AI's pick while fixing the text
        feedback.append(f"The last draft was not coherent: {problem} Rewrite it as one consistent line of reasoning."
                        if problem else
                        "The last draft " + ", ".join(checks).replace("_", " ") + ". Rewrite it without that.")
    return best


def _save_entries(col, doc: dict, entries: list[dict]) -> bool:
    """Write the whole list, only if no one else changed it since ``doc`` was read."""
    version = doc.get("wrong_explanations_version", 0)
    query = {"_id": doc["_id"], "wrong_explanations_version": version} if version else {
        "_id": doc["_id"], "wrong_explanations_version": {"$exists": False}}
    result = col.update_one(query, {"$set": {"wrong_explanations": entries, "wrong_explanations_version": version + 1}})
    return bool(result.matched_count)


def draft_next(col, client, doc: dict) -> Optional[str]:
    """Draft this question's next explanation. Returns "drafted", "flagged", "failed" or None (nothing due)."""
    due = next_draft(doc)
    if due is None:
        return None
    choice_id, round_number = due
    entries = [dict(e) for e in doc.get("wrong_explanations") or []]
    previous = next((e for e in entries if choice_id and e["choice_id"] == choice_id), None)
    feedback = [f"A reviewer rejected an earlier draft: {r.get('note') or 'no reason given'}"
                for r in (previous or {}).get("rejections", [])[-3:]]
    draft = draft_explanation(client, doc, choice_id, feedback)
    if draft is None:
        return "failed"
    entry = {**(previous or {}), "choice_id": draft["choice_id"], "explanation": draft["explanation"],
             "status": "draft", "round": round_number, "checks": draft["checks"], "source": "ai",
             "model": draft["model"], "note": draft.get("note"), "mistake": draft.get("mistake"), "drafted_at": _now(), "reviewed_by": None, "reviewed_at": None,
             "rejections": (previous or {}).get("rejections", [])}
    entries = [e for e in entries if e["choice_id"] != entry["choice_id"]] + [entry]
    if not _save_entries(col, doc, sorted(entries, key=lambda e: (e["round"], e["choice_id"]))):
        return None  # an admin changed it meanwhile; the next run picks it up
    return "flagged" if draft["checks"] else "drafted"


def run_drafting(db, client, limit: Optional[int] = None, should_stop: Callable[[], bool] = lambda: False,
                 progress: Callable[[str], None] = lambda outcome: None) -> dict:
    """Draft the next due explanation for every question (oldest first). Returns a summary."""
    col = get_questions_collection(db)
    summary = {"drafted": 0, "flagged": 0, "failed": 0}
    for doc in col.find({}).sort("created_at", 1):
        if should_stop() or (limit is not None and sum(summary.values()) >= limit):
            break
        outcome = draft_next(col, client, doc)
        if outcome:
            summary[outcome] += 1
            progress(outcome)
    return summary


def review_explanation(col, question_id: str, choice_id: str, review: WrongExplanationReview,
                       reviewer: str) -> QuestionAdminPublic:
    """Approve, save an edit to, or reject one explanation."""
    if not ObjectId.is_valid(question_id):
        raise HTTPException(status_code=400, detail="Invalid question id")
    doc = col.find_one({"_id": ObjectId(question_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Question not found")
    entries = [dict(e) for e in doc.get("wrong_explanations") or []]
    entry = next((e for e in entries if e["choice_id"] == choice_id), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="No explanation for that choice")
    if choice_id not in _wrong_choice_ids(doc):
        raise HTTPException(status_code=409, detail="That choice is now the correct answer; reject this explanation")
    now = _now()
    if review.action == "reject":
        entry["rejections"] = [*entry.get("rejections", []), {"explanation": entry["explanation"], "note": review.note,
                                                              "at": now, "by": reviewer}]
        entry.update(status="rejected", reviewed_by=reviewer, reviewed_at=now)
    else:
        if review.explanation is not None and review.explanation.strip() != entry["explanation"]:
            entry.update(explanation=review.explanation.strip(), source="admin")
        entry["checks"] = explanation_checks(entry["explanation"], doc, choice_id)
        entry.update(status="approved" if review.action == "approve" else "draft", note=None,
                     reviewed_by=reviewer, reviewed_at=now)
    if not _save_entries(col, doc, entries):
        raise HTTPException(status_code=409, detail="This question changed while you were reviewing; reload and try again")
    return _to_admin_public(col.find_one({"_id": doc["_id"]}))


def entries_after_question_edit(existing: dict, updated: dict) -> Optional[list[dict]]:
    """Explanations to keep after a content edit, or None when nothing relevant changed.

    Approved text no longer matches an edited question, so it goes back for
    review; an entry whose choice disappeared or became correct is dropped.
    """
    fields = ("stem", "subtitle", "choices", "correct_choice_id")
    entries = existing.get("wrong_explanations") or []
    if not entries or all(existing.get(f) == updated.get(f) for f in fields):
        return None
    wrong = set(_wrong_choice_ids(updated))
    kept = []
    for entry in entries:
        if entry["choice_id"] not in wrong:
            continue
        entry = dict(entry)
        if entry.get("status") == "approved":
            entry.update(status="draft", note=NEEDS_REVIEW_NOTE)
        entry["checks"] = explanation_checks(entry["explanation"], updated, entry["choice_id"])
        kept.append(entry)
    return kept


# ── Background drafting job ──────────────────────────────────────────────────
# Drafting 120 questions takes minutes, longer than a web request may run, so
# the admin button starts a background thread. One app process runs the
# backend, so in-process state is enough to keep a single job at a time.

_job_lock = threading.Lock()
_job = {"running": False, "started_at": None, "finished_at": None, "drafted": 0, "flagged": 0, "failed": 0, "error": None}


def drafting_status() -> dict:
    with _job_lock:
        return dict(_job)


def start_drafting(db, client_factory: Callable, limit: Optional[int] = None) -> dict:
    """Start a drafting run in the background unless one is running. Returns the status."""
    with _job_lock:
        if _job["running"]:
            return dict(_job)
        _job.update(running=True, started_at=_now(), finished_at=None, drafted=0, flagged=0, failed=0, error=None)
        started = dict(_job)  # report the run just started, even if it finishes at once

    def count(outcome):
        with _job_lock:
            _job[outcome] += 1

    def work():
        try:
            run_drafting(db, client_factory(), limit=limit, progress=count)
        except Exception as e:
            with _job_lock:
                _job["error"] = type(e).__name__
        finally:
            with _job_lock:
                _job.update(running=False, finished_at=_now())

    threading.Thread(target=work, daemon=True, name="wrong-explanations").start()
    return started
