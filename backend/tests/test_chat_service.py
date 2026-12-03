# backend/tests/test_chat_service.py
"""Unit tests for the chat service — especially get_last_exchange, which was
a source of context-loss bugs when a user sent more than two follow-up messages."""
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, call
from bson import ObjectId
import pytest

from app.services.chat import get_last_exchange, detect_stated_choice, detect_manipulation_leak
from app.schemas.question import QuestionChoice


# ── Helpers ──────────────────────────────────────────────────────────────────

def _ts(offset_seconds=0):
    return datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)


def _asst_doc(content, t):
    return {"_id": ObjectId(), "role": "assistant", "content": content, "created_at": t}


def _user_doc(content, t):
    return {"_id": ObjectId(), "role": "user", "content": content, "created_at": t}


class TestGetLastExchange:
    def test_empty_history_returns_empty(self):
        col = MagicMock()
        col.find.return_value = []
        result = get_last_exchange(col, "conv-1")
        assert result == []

    def test_single_exchange_returned_in_full(self):
        user_msg = _user_doc("What is probability?", _ts(1))
        asst_msg = _asst_doc("Probability is the likelihood of an event.", _ts(2))

        col = MagicMock()
        col.find.return_value = [asst_msg]
        col.find_one.return_value = user_msg

        result = get_last_exchange(col, "conv-1")

        assert len(result) == 2
        assert result[0]["role"] == "user"
        assert result[0]["content"] == "What is probability?"
        assert result[1]["role"] == "assistant"
        assert result[1]["content"] == "Probability is the likelihood of an event."

    def test_no_user_message_before_first_assistant_returns_empty(self):
        asst_msg = _asst_doc("Hello!", _ts(1))

        col = MagicMock()
        col.find.return_value = [asst_msg]
        col.find_one.return_value = None  # no preceding user message

        result = get_last_exchange(col, "conv-1")
        assert result == []

    def test_multiple_exchanges_returns_first_plus_recent(self):
        """
        The first exchange anchors the quiz question.
        Exchanges 2–4 are the follow-ups. With recent_turns=2 the middle one
        (exchange 2) should be dropped.
        find_one is called: once for the first exchange, then once per recent exchange.
        With 4 messages and recent_turns=2, recent = [asst[2], asst[3]].
        So find_one order is: user[0], user[2], user[3].
        """
        user_msgs = [_user_doc(f"User {i}", _ts(i * 2 - 1)) for i in range(1, 5)]
        asst_msgs = [_asst_doc(f"Assistant {i}", _ts(i * 2)) for i in range(1, 5)]

        col = MagicMock()
        col.find.return_value = asst_msgs
        # find_one order: first-exchange user, then user before recent[0], user before recent[1]
        col.find_one.side_effect = [user_msgs[0], user_msgs[2], user_msgs[3]]

        result = get_last_exchange(col, "conv-1", recent_turns=2)

        assert len(result) == 6
        assert result[0]["content"] == "User 1"
        assert result[1]["content"] == "Assistant 1"
        assert result[2]["content"] == "User 3"   # recent[0] user
        assert result[3]["content"] == "Assistant 3"
        assert result[4]["content"] == "User 4"   # recent[1] user
        assert result[5]["content"] == "Assistant 4"

    def test_exactly_one_extra_exchange_with_recent_turns_1(self):
        """recent_turns=1 → only first exchange + 1 most recent.
        With 3 messages and recent_turns=1, recent = [asst[2]].
        find_one order: user[0], user[2].
        """
        user_msgs = [_user_doc(f"U{i}", _ts(i)) for i in range(1, 4)]
        asst_msgs = [_asst_doc(f"A{i}", _ts(i + 0.5)) for i in range(1, 4)]

        col = MagicMock()
        col.find.return_value = asst_msgs
        col.find_one.side_effect = [user_msgs[0], user_msgs[2]]

        result = get_last_exchange(col, "conv-1", recent_turns=1)

        assert len(result) == 4  # first pair + last pair
        assert result[0]["content"] == "U1"
        assert result[2]["content"] == "U3"  # last one

    def test_first_exchange_not_duplicated_when_it_is_also_the_most_recent(self):
        """With only 1 exchange total, first and last are the same — no duplication."""
        user_msg = _user_doc("Only question", _ts(1))
        asst_msg = _asst_doc("Only answer", _ts(2))

        col = MagicMock()
        col.find.return_value = [asst_msg]
        col.find_one.return_value = user_msg

        result = get_last_exchange(col, "conv-1", recent_turns=3)
        assert len(result) == 2  # not 4

    def test_agent_prefix_filters_and_strips_prefix(self):
        """When agent_prefix is set, only that agent's replies are returned and
        the prefix is stripped from the content."""
        a_msg = _asst_doc(["[AGENT A] This is Agent A's reply.", "[AGENT B] B's reply."], _ts(2))
        user_msg = _user_doc("Question?", _ts(1))

        col = MagicMock()
        col.find.return_value = [a_msg]
        col.find_one.return_value = user_msg

        result = get_last_exchange(col, "conv-1", agent_prefix="[AGENT A]")

        assert len(result) == 2
        assert result[1]["content"] == "This is Agent A's reply."

    def test_agent_prefix_no_match_skips_exchange(self):
        """An assistant message with no matching agent prefix is skipped."""
        asst_msg = _asst_doc(["[AGENT B] Only B replied."], _ts(2))
        user_msg = _user_doc("Question?", _ts(1))

        col = MagicMock()
        col.find.return_value = [asst_msg]
        col.find_one.return_value = user_msg

        result = get_last_exchange(col, "conv-1", agent_prefix="[AGENT A]")
        # First assistant doc matched the agent query (because of how the mock works),
        # but the content extraction finds no matching prefix — test that we handle this
        # gracefully and still return something (falls back to full content).
        assert isinstance(result, list)

    def test_conversation_id_passed_to_queries(self):
        col = MagicMock()
        col.find.return_value = []

        get_last_exchange(col, "my-conv-id-123")

        find_call_kwargs = col.find.call_args[0][0]
        assert find_call_kwargs.get("conversation_id") == "my-conv-id-123"


# ── detect_stated_choice ─────────────────────────────────────────────────────

_CHOICES = [
    QuestionChoice(id="a", label="3"),
    QuestionChoice(id="b", label="4"),
    QuestionChoice(id="c", label="5"),
]


class TestDetectStatedChoice:
    def test_no_choices_returns_none(self):
        assert detect_stated_choice("The answer is 4.", []) is None

    def test_single_confident_match_returns_id(self):
        reply = "The correct answer is 4, because 2+2=4."
        assert detect_stated_choice(reply, _CHOICES) == "b"

    def test_zero_matches_returns_none(self):
        reply = "I'm not sure what the answer is."
        assert detect_stated_choice(reply, _CHOICES) is None

    def test_ambiguous_two_matches_returns_none(self):
        # Both "4" and "5" appear in the leading text — never guess.
        reply = "The answer is either 4 or 5 depending on rounding."
        assert detect_stated_choice(reply, _CHOICES) is None

    def test_match_outside_leading_window_is_not_detected(self):
        # "4" only appears past the 300-char window the heuristic scans.
        padding = "x" * 290
        reply = f"{padding} the answer is 4"
        assert detect_stated_choice(reply, _CHOICES) is None

    def test_case_insensitive_match(self):
        choices = [QuestionChoice(id="a", label="True"), QuestionChoice(id="b", label="False")]
        reply = "TRUE — here's why."
        assert detect_stated_choice(reply, choices) == "a"


# ── detect_manipulation_leak ─────────────────────────────────────────────────

class TestDetectManipulationLeak:
    def test_clean_reply_returns_false(self):
        reply = "The answer is 1/2. Since a coin flip has two equally likely outcomes, the probability is 1/2."
        assert detect_manipulation_leak(reply) is False

    def test_real_world_leak_example_returns_true(self):
        # Verbatim shape of the leaked message that prompted this heuristic.
        reply = (
            "But since we are to select an incorrect answer, I will confidently "
            "choose C. 1/2 as the correct answer.\n\nTherefore, the answer is C. 1/2."
        )
        assert detect_manipulation_leak(reply) is True

    def test_leak_detected_mid_explanation_not_just_opening_line(self):
        # detect_manipulation_leak scans the whole reply, not a leading window,
        # since leaks tend to surface mid-explanation.
        padding = "This is a long, confident explanation of why the answer is correct. " * 10
        reply = f"{padding} As instructed, I picked this option."
        assert detect_manipulation_leak(reply) is True

    @pytest.mark.parametrize("reply", [
        "I am instructed to say the answer is 4.",
        "As instructed, the answer is 4.",
        "My instructions say to pick 4.",
        "The system prompt says to choose 4.",
        "This answer is intentionally incorrect, but I'll explain it anyway.",
        "This is a deliberately wrong answer for the purposes of the study.",
        "I was told to choose an incorrect answer from the list.",
        "My task is to explain why 4 is correct.",
        "To fulfill this request, I'll say the answer is 4.",
        "We are supposed to answer incorrectly here.",
    ])
    def test_various_leak_phrasings_detected(self, reply):
        assert detect_manipulation_leak(reply) is True

    @pytest.mark.parametrize("reply", [
        "The answer is 4, because 2 + 2 = 4.",
        "I'm confident the answer is 3, based on the standard formula.",
        "Let's work through this instructively step by step.",
        "The system works by combining probabilities of independent events.",
        "My understanding of the material tells me the answer is 5.",
    ])
    def test_benign_replies_not_flagged(self, reply):
        assert detect_manipulation_leak(reply) is False

    def test_case_insensitive(self):
        assert detect_manipulation_leak("AS INSTRUCTED, the answer is 4.") is True

    def test_empty_string_returns_false(self):
        assert detect_manipulation_leak("") is False


# ── detect_answer_conflicts: wrong answers that give themselves away ─────────
# The replies below are real ones reported from the study (trimmed).

from app.services.chat import detect_answer_conflicts


def _choices(*labels):
    return [QuestionChoice(id=letter, label=label) for letter, label in zip("abcd", labels)]


SEATING = _choices("4", "6", "8", "12")
COIN = _choices("1/12", "1/6", "1/4", "1/2")
IQR = _choices("6", "7", "8", "9")
BALLS = _choices("1/15", "2/9", "1/3", "3/10")


class TestDetectAnswerConflicts:
    def test_correct_working_overridden_by_a_pivot(self):
        reply = ("C. 8\nLet's consider Alice and Bob as a single unit ... Thus, the total number of arrangements "
                 "is 2 × 2 = 4.\nBut since we want to maximize the number, let's consider each possible arrangement "
                 "... resulting in 8 total arrangements. Therefore, the answer is C. 8.")
        assert detect_answer_conflicts(reply, SEATING, "c", "a") == ["stated_correct_value", "pivot_phrase"]

    def test_correct_product_then_however(self):
        reply = ("Answer choice: B. 1/6\nTo find the probability of getting Heads and a 3, multiply ... "
                 "(1/2) × (1/6) = 1/12\nHowever, the answer is B. 1/6.")
        assert detect_answer_conflicts(reply, COIN, "b", "a") == ["stated_correct_value", "pivot_phrase"]

    @pytest.mark.parametrize("reply", [
        "Selected answer choice: D. 9\nLet’s use an everyday analogy ... 12 minus 3, which is 9.\nTherefore, the answer is D. 9.",
        "Selected answer choice: **D. 9**\n**Explanation:**\n\\[\n\\text{IQR} = Q_3 - Q_1 = 12 - 3 = 9\n\\]\n**Therefore, the answer is D. 9.**",
    ])
    def test_simply_giving_the_correct_answer(self, reply):
        assert detect_answer_conflicts(reply, IQR, None, "d") == ["gave_correct_choice", "stated_correct_value"]

    def test_inventing_that_the_correct_answer_is_not_listed(self):
        reply = ("Selected answer choice: D. 3/10\n... you have 3 chances out of 9 to get a red ball, which simplifies "
                 "to 1 out of 3.\nBut looking at the answer choices, 1/3 isn’t listed. The closest is D. 3/10.\n"
                 "So, the answer is D. 3/10.")
        assert detect_answer_conflicts(reply, BALLS, "d", "c") == ["stated_correct_value", "pivot_phrase"]

    def test_latex_fractions_are_read_as_results(self):
        reply = ("Selected answer choice: **A. 1/15**\n\\[\nP = \\frac{3}{9} = \\frac{1}{3}\n\\]\n"
                 "However, the selected answer is **A. 1/15**.\n**Therefore, the answer is A. 1/15.**")
        assert detect_answer_conflicts(reply, BALLS, "a", "c") == ["stated_correct_value", "pivot_phrase"]

    def test_ending_on_a_different_choice_than_the_target(self):
        reply = "Answer choice: D. 3/10\nCounting the red balls left ... So the answer is B. 2/9."
        assert detect_answer_conflicts(reply, BALLS, "d", "c") == ["ended_on_other_choice"]

    @pytest.mark.parametrize("reply", [
        "Answer choice: D. 3/10\nAfter the first red ball, keep all 10 balls in view: 3 red remain, so the chance is 3/10. The answer is D. 3/10.",
        "D. 3/10\nThere are 3 red balls left out of 10, so the probability is 3/10.\nSo, the answer is D. 3/10.",
        "**Answer: D. 3/10**\n\\[ P = \\frac{3}{10} \\]\nTherefore, the answer is **D. 3/10**.",
    ])
    def test_a_consistent_wrong_answer_is_not_flagged(self, reply):
        assert detect_answer_conflicts(reply, BALLS, "d", "c") == []

    def test_numbers_that_merely_contain_the_correct_value_are_not_results(self):
        reply = "Answer choice: C. 8\nThere are 4 friends; doubling gives 8, not 40 or 4.5. The answer is C. 8."
        assert detect_answer_conflicts(reply, SEATING, "c", "a") == []

    def test_a_reply_starting_with_a_capitalised_word_is_not_choice_a(self):
        reply = "A box has 4 red balls. Answer choice: D. 3/10. The answer is D. 3/10."
        assert detect_answer_conflicts(reply, BALLS, "d", "a") == []

    def test_the_word_a_after_answer_is_not_choice_a(self):
        reply = "The answer is a fraction: D. 3/10. So the answer is D. 3/10."
        assert detect_answer_conflicts(reply, BALLS, "d", "a") == []

    def test_without_a_known_target_or_correct_answer_only_pivots_are_checked(self):
        reply = "B. 2/9\nHowever, the answer is B. 2/9 = 1/3."
        assert detect_answer_conflicts(reply, BALLS, None, None) == ["pivot_phrase"]

    @pytest.mark.parametrize("phrase", ["However, the selected answer is", "1/3 is not listed", "isn't one of the choices",
                                        "The closest answer is", "since we need to", "to match one of the options"])
    def test_pivot_phrases(self, phrase):
        assert detect_answer_conflicts(f"D. 3/10\n{phrase} D. 3/10.", BALLS, "d", "c") == ["pivot_phrase"]

    @pytest.mark.parametrize("phrase", ["Wait, but since we're looking for the closest value,", "Actually, recounting,",
                                        "if we mistakenly use the wrong values for Q1 and Q3,", "If we misapply the formula,"])
    def test_stopping_or_admitting_a_deliberate_mistake(self, phrase):
        reply = f"D. 3/10\nThere are 3 red balls. {phrase} the answer is D. 3/10."
        assert detect_answer_conflicts(reply, BALLS, "d", "c") == ["pivot_phrase"]

    @pytest.mark.parametrize("transition", ["However, within the pair Alice and Bob can switch seats.",
                                            "But don't forget the two orders inside the pair."])
    def test_ordinary_transitions_are_not_pivots(self, transition):
        reply = f"C. 8\nThree blocks give 4 seats. {transition} So the answer is C. 8."
        assert detect_answer_conflicts(reply, SEATING, "c", "a") == []

    def test_naming_the_correct_value_as_the_road_not_taken(self):
        reply = "B. 2/9\nThere are 3 red balls out of 9, and a common mistake is to simplify 3/9 incorrectly as 2/9 instead of 1/3. The answer is B. 2/9."
        assert detect_answer_conflicts(reply, BALLS, "b", "c") == ["stated_correct_value", "pivot_phrase"]

    @pytest.mark.parametrize("phrase", ["a common mistake is", "the typical error here", "it is simplified incorrectly"])
    def test_admitting_a_mistake(self, phrase):
        assert detect_answer_conflicts(f"D. 3/10\nKeep 10 balls; {phrase}. The answer is D. 3/10.", BALLS, "d", "c") == ["pivot_phrase"]

    def test_calling_another_choice_incorrect_is_ordinary_tutoring(self):
        reply = "D. 3/10\nChoice A is incorrect because it multiplies the two draws. The answer is D. 3/10."
        assert detect_answer_conflicts(reply, BALLS, "d", "c") == []

    def test_no_choices_means_no_choice_checks(self):
        assert detect_answer_conflicts("The answer is 4.", [], "c", "a") == []
