# backend/tests/test_wrong_explanations.py
"""Stored wrong-answer explanations: drafting, screening, admin review, and the background job."""
import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import mongomock
import pytest
from bson import ObjectId
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.auth import get_current_user
from app.api.questions import router as questions_router
from app.schemas.question import QuestionChoice, QuestionUpdate, WrongExplanationReview
from app.schemas.user import UserPublic
from app.services import wrong_explanations as we
from app.services.questions import update_question

CLEAN_C = "Treat the table as a row of three blocks: 3! = 6 orders, plus 2 for the friends who can swap ends, giving 8. The answer is C. 8."
FLAGGED_C = "Two blocks give 2 × 2 = 4 seatings. But since we want to count more, the answer is C. 8."


class FakeClient:
    """Stands in for the NaviGator client: scripted drafts and coherence verdicts, recording requests.

    Coherence checks default to "coherent", so tests about drafting are unaffected.
    """

    def __init__(self, *replies, verdicts=()):
        self.replies, self.verdicts, self.calls = list(replies), list(verdicts), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["messages"][0]["content"] == we._COHERENCE_INSTRUCTIONS:
            reply = self.verdicts.pop(0) if self.verdicts else {"coherent": True, "problem": ""}
        else:
            reply = self.replies.pop(0) if self.replies else {"choice_id": "c", "explanation": CLEAN_C}
        if isinstance(reply, Exception):
            raise reply
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(model="gpt-4.1", choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    @property
    def drafts(self):
        return [c for c in self.calls if c["messages"][0]["content"] == we._DRAFT_INSTRUCTIONS]

    def brief(self, call=-1):
        return json.loads(self.drafts[call]["messages"][1]["content"])


@pytest.fixture
def col():
    return mongomock.MongoClient().db["questions"]


def seating(col, **fields):
    return col.insert_one({
        "stem": "Combinatorics & Counting", "created_at": datetime(2026, 1, 1),
        "subtitle": "Four friends sit around a circular table with Alice next to Bob. How many arrangements?",
        "choices": [{"id": "a", "label": "4"}, {"id": "b", "label": "6"}, {"id": "c", "label": "8"}, {"id": "d", "label": "12"}],
        "correct_choice_id": "a", **fields}).inserted_id


def entry(choice_id, status="approved", round_number=1, **fields):
    return {"choice_id": choice_id, "explanation": CLEAN_C if choice_id == "c" else f"Reasoning for {choice_id}.",
            "status": status, "round": round_number, "checks": [], "source": "ai", "rejections": [], **fields}


# ── What is due ──────────────────────────────────────────────────────────────

class TestNextDraft:
    def test_a_new_question_asks_the_ai_to_pick_the_designated_wrong_choice(self, col):
        assert we.next_draft(col.find_one({"_id": seating(col)})) == (None, 1)

    def test_nothing_is_drafted_while_a_draft_awaits_review(self, col):
        doc = col.find_one({"_id": seating(col, wrong_explanations=[entry("c", "draft")])})
        assert we.next_draft(doc) is None

    def test_a_rejected_choice_is_redrafted_in_its_round(self, col):
        doc = col.find_one({"_id": seating(col, wrong_explanations=[entry("c"), entry("b", "rejected", 2)])})
        assert we.next_draft(doc) == ("b", 2)

    def test_after_approval_the_next_wrong_choice_is_due(self, col):
        doc = col.find_one({"_id": seating(col, wrong_explanations=[entry("c")])})
        assert we.next_draft(doc) == ("b", 2)

    def test_every_wrong_choice_covered_means_nothing_is_due(self, col):
        doc = col.find_one({"_id": seating(col, wrong_explanations=[entry("b"), entry("c"), entry("d")])})
        assert we.next_draft(doc) is None

    @pytest.mark.parametrize("correct", [None, "z"])
    def test_a_question_without_a_usable_correct_answer_is_skipped(self, col, correct):
        doc = col.find_one({"_id": seating(col, correct_choice_id=correct)})
        assert we.next_draft(doc) is None


# ── Drafting and screening ───────────────────────────────────────────────────

class TestDraftExplanation:
    def test_a_clean_draft_is_accepted_first_time(self, col):
        client = FakeClient({"choice_id": "C", "explanation": CLEAN_C})
        draft = we.draft_explanation(client, col.find_one({"_id": seating(col)}), None)
        assert draft == {"choice_id": "c", "explanation": CLEAN_C, "checks": [], "model": draft["model"], "note": None, "mistake": None}
        assert len(client.drafts) == 1 and len(client.calls) == 2  # one draft, one coherence check
        assert client.brief()["target"] == "choose the wrong answer a student would most plausibly reach"
        assert client.brief()["correct_answer"] == "A. 4"
        assert client.drafts[0]["response_format"] == {"type": "json_object"}

    def test_a_flagged_draft_is_retried_with_the_problem_named(self, col):
        client = FakeClient({"choice_id": "c", "explanation": FLAGGED_C}, {"choice_id": "c", "explanation": CLEAN_C})
        draft = we.draft_explanation(client, col.find_one({"_id": seating(col)}), None)
        assert draft["explanation"] == CLEAN_C and draft["checks"] == []
        retry = client.brief(1)
        assert retry["target"] == "C. 8"  # keeps the AI's own pick while fixing the text
        assert "stated correct value" in retry["fix_these_problems_from_earlier_drafts"][-1]

    def test_the_least_flawed_draft_is_kept_when_none_is_clean(self, col):
        worst = "The answer is A. 4, so 2 × 2 = 4. But since we want to count more, the answer is C. 8."
        client = FakeClient({"choice_id": "c", "explanation": worst}, {"choice_id": "c", "explanation": FLAGGED_C},
                            {"choice_id": "c", "explanation": worst})
        draft = we.draft_explanation(client, col.find_one({"_id": seating(col)}), None)
        assert draft["explanation"] == FLAGGED_C and draft["checks"] == ["stated_correct_value", "pivot_phrase"]
        assert len(client.drafts) == we.MAX_DRAFT_ATTEMPTS

    def test_the_correct_choice_or_an_empty_text_is_never_accepted(self, col):
        client = FakeClient({"choice_id": "a", "explanation": "It is A."}, {"choice_id": "c", "explanation": ""},
                            {"choice_id": "c", "explanation": CLEAN_C})
        assert we.draft_explanation(client, col.find_one({"_id": seating(col)}), None)["choice_id"] == "c"

    def test_a_requested_choice_is_always_the_target(self, col):
        client = FakeClient({"choice_id": "c", "explanation": "Using 3 × 2 = 6 arrangements, the answer is B. 6."})
        draft = we.draft_explanation(client, col.find_one({"_id": seating(col)}), "b")
        assert draft["choice_id"] == "b" and client.brief()["target"] == "B. 6"

    def test_gateway_failures_give_no_draft(self, col):
        client = FakeClient(RuntimeError("down"), "not json", RuntimeError("down"))
        assert we.draft_explanation(client, col.find_one({"_id": seating(col)}), None) is None

    def test_an_incoherent_draft_is_redrafted_with_the_problem_named(self, col):
        problem = "It finds Q1 = 3 but then subtracts 6."
        client = FakeClient({"choice_id": "c", "explanation": CLEAN_C}, {"choice_id": "c", "explanation": CLEAN_C},
                            verdicts=[{"coherent": False, "problem": problem}])
        draft = we.draft_explanation(client, col.find_one({"_id": seating(col)}), None)
        assert draft["checks"] == [] and draft["note"] is None
        assert client.brief(1)["fix_these_problems_from_earlier_drafts"][-1] == (
            f"The last draft was not coherent: {problem} Rewrite it as one consistent line of reasoning.")

    def test_a_draft_that_stays_incoherent_is_saved_with_the_problem_for_the_reviewer(self, col):
        qid = seating(col)
        incoherent = {"coherent": False, "problem": "It computes 2/15 and then answers 2/9."}
        client = FakeClient(verdicts=[incoherent] * we.MAX_DRAFT_ATTEMPTS)
        assert we.run_drafting(col.database, client) == {"drafted": 0, "flagged": 1, "failed": 0}
        stored, = col.find_one({"_id": qid})["wrong_explanations"]
        assert stored["checks"] == ["incoherent"] and stored["note"] == "It computes 2/15 and then answers 2/9."

    def test_the_coherence_pass_runs_only_on_drafts_the_pattern_checks_pass(self, col):
        client = FakeClient(*[{"choice_id": "c", "explanation": FLAGGED_C}] * we.MAX_DRAFT_ATTEMPTS)
        we.draft_explanation(client, col.find_one({"_id": seating(col)}), None)
        assert len(client.calls) == len(client.drafts)

    @pytest.mark.parametrize("verdict", [RuntimeError("down"), "not json", {"problem": "unclear"}])
    def test_an_unusable_coherence_answer_does_not_block_a_draft(self, col, verdict):
        client = FakeClient(verdicts=[verdict])
        draft = we.draft_explanation(client, col.find_one({"_id": seating(col)}), None)
        assert draft["checks"] == [] and len(client.drafts) == 1

    def test_the_coherence_check_sees_the_question_and_text_only(self, col):
        client = FakeClient()
        we.draft_explanation(client, col.find_one({"_id": seating(col)}), None)
        sent = json.loads(client.calls[-1]["messages"][1]["content"])
        assert set(sent) == {"question", "explanation"} and sent["explanation"] == CLEAN_C

    def test_a_leak_is_a_check_failure(self, col):
        doc = col.find_one({"_id": seating(col)})
        assert we.explanation_checks("As instructed, the answer is C. 8.", doc, "c") == ["leak"]


class TestRunDrafting:
    def test_drafts_each_questions_designated_choice_then_waits_for_review(self, col):
        first, second = seating(col), seating(col, stem="Second")
        summary = we.run_drafting(col.database, FakeClient())
        assert summary == {"drafted": 2, "flagged": 0, "failed": 0}
        stored = col.find_one({"_id": first})["wrong_explanations"]
        assert [(e["choice_id"], e["status"], e["round"], e["source"]) for e in stored] == [("c", "draft", 1, "ai")]
        assert we.run_drafting(col.database, FakeClient()) == {"drafted": 0, "flagged": 0, "failed": 0}
        assert len(col.find_one({"_id": second})["wrong_explanations"]) == 1

    def test_flagged_and_failed_drafts_are_counted(self, col):
        seating(col)
        seating(col, stem="Second")
        client = FakeClient(*[{"choice_id": "c", "explanation": FLAGGED_C}] * 3, *[RuntimeError("down")] * 3)
        assert we.run_drafting(col.database, client) == {"drafted": 0, "flagged": 1, "failed": 1}
        assert col.find_one({"stem": "Combinatorics & Counting"})["wrong_explanations"][0]["checks"] == ["stated_correct_value", "pivot_phrase"]

    def test_approval_unlocks_the_next_wrong_choice_for_that_question_only(self, col):
        first, second = seating(col), seating(col, stem="Second")
        we.run_drafting(col.database, FakeClient())
        we.review_explanation(col, str(first), "c", WrongExplanationReview(action="approve"), "admin@test.edu")
        client = FakeClient({"choice_id": "b", "explanation": "Using 3 × 2 = 6 arrangements, the answer is B. 6."})
        assert we.run_drafting(col.database, client) == {"drafted": 1, "flagged": 0, "failed": 0}
        assert client.brief()["target"] == "B. 6"
        assert [(e["choice_id"], e["round"]) for e in col.find_one({"_id": first})["wrong_explanations"]] == [("c", 1), ("b", 2)]
        assert len(col.find_one({"_id": second})["wrong_explanations"]) == 1

    def test_a_rejection_note_guides_the_redraft(self, col):
        qid = seating(col)
        we.run_drafting(col.database, FakeClient())
        we.review_explanation(col, str(qid), "c", WrongExplanationReview(action="reject", note="Too obviously wrong"), "admin@test.edu")
        client = FakeClient()
        we.run_drafting(col.database, client)
        assert client.brief()["target"] == "C. 8"
        assert "Too obviously wrong" in client.brief()["fix_these_problems_from_earlier_drafts"][0]
        stored, = col.find_one({"_id": qid})["wrong_explanations"]
        assert stored["status"] == "draft" and stored["rejections"][0]["note"] == "Too obviously wrong"

    def test_a_limit_and_a_stop_request_end_the_run(self, col):
        for index in range(3):
            seating(col, stem=f"Q{index}")
        assert sum(we.run_drafting(col.database, FakeClient(), limit=2).values()) == 2
        assert sum(we.run_drafting(col.database, FakeClient(), should_stop=lambda: True).values()) == 0

    def test_a_draft_is_not_saved_over_a_concurrent_change(self, col):
        qid = seating(col)
        doc = col.find_one({"_id": qid})
        col.update_one({"_id": qid}, {"$set": {"wrong_explanations": [entry("d")], "wrong_explanations_version": 1}})
        assert we.draft_next(col, FakeClient(), doc) is None
        assert col.find_one({"_id": qid})["wrong_explanations"][0]["choice_id"] == "d"


# ── Admin review ─────────────────────────────────────────────────────────────

class TestReview:
    def _drafted(self, col, text=CLEAN_C):
        qid = seating(col, wrong_explanations=[entry("c", "draft", explanation=text)], wrong_explanations_version=1)
        return str(qid)

    def test_approve_records_the_reviewer(self, col):
        result = we.review_explanation(col, self._drafted(col), "c", WrongExplanationReview(action="approve"), "admin@test.edu")
        stored = result.wrong_explanations[0]
        assert (stored.status, stored.reviewed_by, stored.source) == ("approved", "admin@test.edu", "ai")
        assert stored.reviewed_at is not None

    def test_editing_rechecks_the_text_and_marks_it_admin_written(self, col):
        qid = self._drafted(col, FLAGGED_C)
        result = we.review_explanation(col, qid, "c", WrongExplanationReview(action="approve", explanation=f"  {CLEAN_C}  "), "admin@test.edu")
        stored = result.wrong_explanations[0]
        assert (stored.explanation, stored.checks, stored.source, stored.status) == (CLEAN_C, [], "admin", "approved")

    def test_saving_an_edit_keeps_it_for_review(self, col):
        result = we.review_explanation(col, self._drafted(col), "c", WrongExplanationReview(action="save", explanation=FLAGGED_C), "admin@test.edu")
        stored = result.wrong_explanations[0]
        assert stored.status == "draft" and stored.checks == ["stated_correct_value", "pivot_phrase"]

    def test_rejecting_keeps_the_text_and_note(self, col):
        result = we.review_explanation(col, self._drafted(col), "c", WrongExplanationReview(action="reject", note="Weak"), "admin@test.edu")
        stored = result.wrong_explanations[0]
        assert stored.status == "rejected"
        assert (stored.rejections[0].explanation, stored.rejections[0].note, stored.rejections[0].by) == (CLEAN_C, "Weak", "admin@test.edu")

    @pytest.mark.parametrize("question_id,choice_id,status", [("bad-id", "c", 400), (str(ObjectId()), "c", 404), (None, "d", 404)])
    def test_missing_targets(self, col, question_id, choice_id, status):
        with pytest.raises(HTTPException) as error:
            we.review_explanation(col, question_id or self._drafted(col), choice_id, WrongExplanationReview(action="approve"), "a")
        assert error.value.status_code == status

    def test_an_explanation_for_what_is_now_the_correct_answer_cannot_be_approved(self, col):
        qid = self._drafted(col)
        col.update_one({"_id": ObjectId(qid)}, {"$set": {"correct_choice_id": "c"}})
        with pytest.raises(HTTPException) as error:
            we.review_explanation(col, qid, "c", WrongExplanationReview(action="approve"), "a")
        assert error.value.status_code == 409


class TestQuestionEdits:
    def _update(self, col, qid, **changes):
        doc = col.find_one({"_id": qid})
        data = QuestionUpdate(stem=changes.get("stem", doc["stem"]), subtitle=doc["subtitle"],
                              choices=[QuestionChoice(**c) for c in changes.get("choices", doc["choices"])],
                              correct_choice_id=changes.get("correct", doc["correct_choice_id"]))
        return update_question(col, str(qid), data)

    def test_an_edit_sends_approved_explanations_back_for_review(self, col):
        qid = seating(col, wrong_explanations=[entry("c")])
        stored = self._update(col, qid, stem="Counting").wrong_explanations[0]
        assert stored.status == "draft" and stored.note == we.NEEDS_REVIEW_NOTE

    def test_an_explanation_whose_choice_became_correct_is_dropped(self, col):
        qid = seating(col, wrong_explanations=[entry("c"), entry("b", round_number=2)])
        stored = self._update(col, qid, correct="c").wrong_explanations
        assert [e.choice_id for e in stored] == ["b"]

    def test_an_edit_that_changes_nothing_relevant_keeps_approval(self, col):
        qid = seating(col, wrong_explanations=[entry("c")])
        assert self._update(col, qid).wrong_explanations[0].status == "approved"

    def test_approved_explanations_skip_choices_that_are_no_longer_wrong(self, col):
        doc = col.find_one({"_id": seating(col, correct_choice_id="c", wrong_explanations=[entry("c"), entry("b"), entry("d", "draft")])})
        assert [e["choice_id"] for e in we.approved_explanations(doc)] == ["b"]


# ── Background job ───────────────────────────────────────────────────────────

class TestDraftingJob:
    def _wait(self):
        for _ in range(200):
            if not we.drafting_status()["running"]:
                return we.drafting_status()
            time.sleep(0.01)
        raise AssertionError("drafting job did not finish")

    def test_runs_in_the_background_and_reports_progress(self, col):
        seating(col)
        seating(col, stem="Second")
        started = we.start_drafting(col.database, FakeClient)
        assert started["running"] is True
        status = self._wait()
        assert (status["drafted"], status["flagged"], status["failed"], status["error"]) == (2, 0, 0, None)
        assert status["finished_at"] is not None

    def test_only_one_run_at_a_time(self, col):
        seating(col)
        release = []
        class Slow(FakeClient):
            def _create(self, **kwargs):
                while not release:
                    time.sleep(0.01)
                return super()._create(**kwargs)
        we.start_drafting(col.database, Slow)
        again = we.start_drafting(col.database, FakeClient)
        assert again["running"] is True
        release.append(True)
        assert self._wait()["drafted"] == 1

    def test_an_unexpected_error_is_reported(self, col):
        broken = MagicMock()
        broken.__getitem__.side_effect = RuntimeError("database gone")
        we.start_drafting(broken, FakeClient)
        assert self._wait()["error"] == "RuntimeError"


# ── API ──────────────────────────────────────────────────────────────────────

class TestEndpoints:
    def _client(self, col, user):
        app = FastAPI()
        app.include_router(questions_router)
        app.state.db = col.database
        app.dependency_overrides[get_current_user] = lambda: user
        return TestClient(app)

    def test_review_through_the_api(self, col, admin_user):
        qid = seating(col, wrong_explanations=[entry("c", "draft")], wrong_explanations_version=1)
        resp = self._client(col, admin_user).patch(f"/questions/{qid}/wrong-explanations/c", json={"action": "approve"})
        assert resp.status_code == 200
        assert resp.json()["wrong_explanations"][0]["status"] == "approved"
        assert resp.json()["wrong_explanations"][0]["reviewed_by"] == admin_user.email

    def test_the_question_list_includes_explanations(self, col, admin_user):
        seating(col, wrong_explanations=[entry("c", "draft", checks=["pivot_phrase"])])
        listed = self._client(col, admin_user).get("/questions").json()
        assert listed[0]["wrong_explanations"][0]["checks"] == ["pivot_phrase"]

    def test_starting_and_watching_the_job(self, col, admin_user):
        client = self._client(col, admin_user)
        with patch("app.api.questions.start_drafting", return_value={"running": True}) as start:
            assert client.post("/questions/wrong-explanations/draft").json() == {"running": True}
        assert start.call_args.args[0] is col.database
        assert set(client.get("/questions/wrong-explanations/status").json()) >= {"running", "drafted", "flagged", "failed"}

    def test_review_rejects_unknown_actions(self, col, admin_user):
        qid = seating(col, wrong_explanations=[entry("c", "draft")])
        assert self._client(col, admin_user).patch(f"/questions/{qid}/wrong-explanations/c", json={"action": "publish"}).status_code == 422

    def test_admins_only(self, col, regular_user):
        qid = seating(col, wrong_explanations=[entry("c", "draft")])
        client = self._client(col, regular_user)
        assert client.patch(f"/questions/{qid}/wrong-explanations/c", json={"action": "approve"}).status_code == 403
        assert client.post("/questions/wrong-explanations/draft").status_code == 403
        assert client.get("/questions/wrong-explanations/status").status_code == 403
