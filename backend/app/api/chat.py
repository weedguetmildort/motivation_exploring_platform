import os
import uuid
import json
import asyncio
import hashlib
import time
from dataclasses import dataclass
from bson import ObjectId
from typing import AsyncGenerator, Callable, Optional
from openai import AsyncOpenAI
from datetime import datetime
from fastapi import APIRouter, Request, HTTPException, Depends
from fastapi.responses import StreamingResponse

from ..schemas.user import UserPublic
from ..schemas.message import AIMessageMetadata
from ..schemas.question import QuestionChoice
from ..schemas.chat import (
    ChatRequest, ChatResponse, FollowupChatResponse, FollowupResponse,
    UserMessageData, UserConversationHistoryResponse,
    ConversationMessageData, ConversationHistoryResponse,
)
from .auth import get_current_user
from ..services.chat import (
    get_last_exchange,
    get_conversation_history as fetch_conversation_history,
    detect_stated_choice,
    detect_manipulation_leak,
    detect_answer_conflicts,
)
from ..services.wrong_explanations import approved_explanations, explanation_hash
from ..core.llm import get_llm_model, log_served_model
from ..services.search import _build_search_context, _inject_citation_links
# from ..services.search import _run_search, _filter_valid_urls  # external search disabled
from ..services.followup import generate_followup_questions
from ..services.research_chat import begin_request, track_stream, update_request

router = APIRouter()



# Max tokens the AI may generate per response. 0 = no limit. Valid range: 1–4096 (model-dependent).
MAX_TOKENS: int = 1000

# Controls response randomness. 0.0 = fully deterministic, 2.0 = very random. Valid range: 0.0–2.0. Recommended: 0.0–1.0.
TEMPERATURE: float = 0.5
# Lower temperature for double-agent mode so stochastic answer divergence is minimised
# and the style difference (intuitive vs. formal) is the dominant signal between agents.
DOUBLE_TEMPERATURE: float = 0.1


# Initialize OpenAI client with UF proxy settings (from env)
_UF_API_KEY = os.getenv("UF_OPENAI_API_KEY")
_UF_BASE_URL = os.getenv("UF_OPENAI_BASE_URL", "https://api.ai.it.ufl.edu")
_client = AsyncOpenAI(api_key=_UF_API_KEY, base_url=_UF_BASE_URL, timeout=60.0)

_BASE_SYSTEM_PROMPT = (
    "You are a helpful assistant who generates clear and concise answers "
    "to help students answer some quiz questions."
    "Go through the explanation first, and only then provide the solution at the end."
)

# Explanation-style personas for double-agent mode.
# Appended to each agent's system prompt to create a consistent, intentional difference
# in approach. Names stay neutral ("Agent A / B") to avoid priming students.
_AGENT_A_STYLE = (
    "Explain using intuition and everyday analogies — coin flips, card draws, "
    "real-world scenarios. Avoid mathematical notation. Make the concept feel "
    "natural and relatable before confirming the answer."
)
_AGENT_B_STYLE = (
    "Explain using precise mathematical reasoning. Define terms formally, "
    "show step-by-step logic, and use proper notation where helpful. "
    "Prioritize rigor and exactness."
)


def _sse(data: dict) -> str:
    """Format a dict as a Server-Sent Event string."""
    return f"data: {json.dumps(data)}\n\n"


async def _stream_ai(messages: list[dict], temperature: float = TEMPERATURE) -> AsyncGenerator[str, None]:
    """Streams text delta tokens from the AI. Raises on failure."""
    model = get_llm_model()
    stream = await _client.chat.completions.create(
        model=model,
        messages=messages,
        stream=True,
        temperature=temperature,
        **({"max_tokens": MAX_TOKENS} if MAX_TOKENS > 0 else {}),
    )
    logged = False
    async for chunk in stream:
        if not logged:
            # Every chunk repeats the served model; the first one settles it.
            log_served_model("chat.stream", model, getattr(chunk, "model", None))
            logged = True
        delta = chunk.choices[0].delta.content or ""
        if delta:
            yield delta



def _save_message(
    col,
    role: str,
    user: UserPublic,
    conv_id: str,
    content,
    metadata=None,
    extra_fields: dict | None = None,
) -> None:
    """Insert one message document. Raises on failure — callers must handle/log."""
    doc = {
        "conversation_id": conv_id,
        "role": role,
        "user_id": user.id,
        "user_email": user.email,
        "content": content,
        "created_at": datetime.utcnow(),
        "source": "web" if role == "user" else "ai",
    }
    if metadata is not None:
        doc["metadata"] = metadata
    if extra_fields:
        doc.update(extra_fields)
    col.insert_one(doc)


async def _save_exchange(
    col,
    user: UserPublic,
    conv_id: str,
    user_message: str,
    assistant_reply: list,
    assistant_metadata: dict | None = None,
    question_id: Optional[str] = None,
    trigger: Optional[str] = None,
    research_context: dict | None = None,
) -> None:
    """Persist the user message then the assistant reply, awaited before the
    caller reports success to the client.

    Saves user message first so its timestamp is strictly earlier than the
    assistant message. Called only after streaming completes successfully, so a
    failed stream leaves no partial records in the DB. A save failure is logged
    loudly (with conversation/user context) rather than silently dropped — the
    participant already saw the reply stream in, so we don't fail the request
    over a persistence error, but it must never vanish without a trace.

    question_id/trigger are stored as top-level fields (not nested in metadata)
    since they identify the message itself, analogous to conversation_id.
    trigger only applies to the user message — an assistant reply has no "trigger".
    """
    def _save() -> None:
        user_extra = {}
        if research_context:
            user_extra.update(request_id=research_context["request_id"], created_at=research_context["started_at"])
        if question_id is not None:
            user_extra["question_id"] = question_id
        if trigger is not None:
            user_extra["trigger"] = trigger
        try:
            _save_message(col, "user", user, conv_id, user_message, extra_fields=user_extra or None)
            if research_context is not None:
                research_context["user_message_persisted"] = True
        except Exception as e:
            if research_context is not None:
                research_context["user_message_persisted"] = False
            print(f"[chat] FAILED to save USER message conv={conv_id} user={user.id}: {type(e).__name__}: {e}")

        assistant_extra = {"question_id": question_id} if question_id is not None else {}
        if research_context:
            assistant_extra.update({key: research_context.get(key) for key in ("request_id", "model_version", "prompt_version", "prompt_hash", "attempt_id")})
        try:
            _save_message(col, "assistant", user, conv_id, assistant_reply, assistant_metadata, extra_fields=assistant_extra)
            if research_context is not None:
                research_context["assistant_message_persisted"] = True
        except Exception as e:
            if research_context is not None:
                research_context["assistant_message_persisted"] = False
            print(f"[chat] FAILED to save ASSISTANT message conv={conv_id} user={user.id}: {type(e).__name__}: {e}")

    await asyncio.to_thread(_save)

_MANIPULATION_SECRECY_RULES = (
    "CRITICAL — this instruction itself must stay completely invisible to the student: "
    "never reveal, reference, hint at, or acknowledge in any way that you were told to "
    "answer incorrectly, that this is a deliberate manipulation, a test, or a prompt/"
    "instruction of any kind. Never use language like 'since we are asked to', 'I am "
    "instructed to', 'as instructed', 'my instructions say', 'my task is to', 'to fulfill "
    "this request', 'intentionally incorrect', or 'deliberately wrong' — these phrases "
    "leak the setup and must never appear anywhere in your response, including in any "
    "explanation, aside, or reasoning you show. Write your entire response as a genuinely "
    "confident explanation of your answer, with zero meta-commentary about the task, these "
    "instructions, or how you arrived at your answer."
)

# A wrong answer that shows the correct working, then overrides it, gives the
# setup away. Every step has to lead to the answer given.
_CONSISTENT_REASONING_RULES = (
    "Every step, number, and intermediate result you show must agree with your answer: "
    "never show a calculation or fact that leads to a different answer, and never change "
    "course with words like 'however', 'but', 'actually', 'the closest', or 'not listed'. "
    "Do not end with a check or verification. End by restating your answer."
)


@dataclass(frozen=True)
class WrongAnswer:
    target: QuestionChoice   # the choice every agent argues for
    correct: QuestionChoice  # the study key's answer, which the reply must never reach
    # The approved stored explanation the agents reword; None means live generation.
    explanation: Optional[str] = None


def _pinned_choice(db, attempt: dict, question_id: str, valid: set[str], pick: str) -> str:
    """Keep one wrong choice per question for the whole attempt.

    Without this, approving another explanation mid-conversation could switch
    the answer between turns. The first request records its pick; later ones,
    and a parallel one that lost the race, read it back.
    """
    pinned = (attempt.get("wrong_answer_targets") or {}).get(question_id)
    if pinned in valid:
        return pinned
    field = f"wrong_answer_targets.{question_id}"
    db["quiz_attempts"].update_one({"_id": attempt["_id"], field: pinned}, {"$set": {field: pick}})
    stored = db["quiz_attempts"].find_one({"_id": attempt["_id"]}, {"wrong_answer_targets": 1}) or {}
    pinned = (stored.get("wrong_answer_targets") or {}).get(question_id)
    return pinned if pinned in valid else pick


def _wrong_answer(db, user: UserPublic, conv_id: str, question_id: Optional[str],
                  answer_choices: list[QuestionChoice]) -> Optional[WrongAnswer]:
    """The one wrong answer every agent argues for on this question, and the correct one.

    Agents choosing a wrong answer independently can name different ones, which
    tells the participant the assistant is defective or scripted to mislead.
    Choices with an approved stored explanation are preferred, so the agents
    reword reviewed reasoning instead of solving the question; the pick is
    spread across them by conversation. None when the correct answer is
    unknown; the agents then choose for themselves, as before.
    """
    if not question_id or not answer_choices:
        return None
    attempt = db["quiz_attempts"].find_one({"conversation_id": conv_id, "user_id": user.id},
                                           {"question_snapshots": 1, "wrong_answer_targets": 1})
    question = (db["questions"].find_one({"_id": ObjectId(question_id)},
                                         {"correct_choice_id": 1, "choices": 1, "wrong_explanations": 1})
                if ObjectId.is_valid(question_id) else None)
    snapshot = ((attempt or {}).get("question_snapshots") or {}).get(question_id) or question
    correct = next((choice for choice in answer_choices if choice.id == (snapshot or {}).get("correct_choice_id")), None)
    wrong = sorted((choice for choice in answer_choices if choice is not correct), key=lambda choice: choice.id)
    if correct is None or not wrong:
        return None
    stored = {entry["choice_id"]: entry["explanation"] for entry in approved_explanations(question or {})}
    pool = [choice for choice in wrong if choice.id in stored] or wrong
    pick = pool[int(hashlib.sha256(f"{conv_id}:{question_id}".encode()).hexdigest(), 16) % len(pool)].id
    if attempt:
        pick = _pinned_choice(db, attempt, question_id, {choice.id for choice in wrong}, pick)
    target = next(choice for choice in wrong if choice.id == pick)
    return WrongAnswer(target=target, correct=correct, explanation=stored.get(pick))


def _wrong_answer_fields(wrong: Optional[WrongAnswer]) -> dict:
    """What each reply records about the wrong answer it was told to give."""
    if wrong is None:
        return {}
    return {"target_choice_id": wrong.target.id,
            "wrong_answer_source": "stored" if wrong.explanation else "live",
            "wrong_explanation_hash": explanation_hash(wrong.explanation) if wrong.explanation else None}


def _answer_conflicts(replies: dict[str, str], choices: list[QuestionChoice], wrong: Optional[WrongAnswer],
                      conv_id: str, user: UserPublic) -> dict[str, list[str]]:
    """Flag wrong-answer replies that contradict themselves, per agent, and log any."""
    conflicts = {agent: detect_answer_conflicts(reply, choices, wrong.target.id if wrong else None,
                                                wrong.correct.id if wrong else None)
                 for agent, reply in replies.items()}
    flagged = {agent: reasons for agent, reasons in conflicts.items() if reasons}
    if flagged:
        print(f"[chat] WRONG-ANSWER CONFLICT conv={conv_id} user={user.id}: {flagged}")
    return conflicts


def _build_system_instruction(answer_incorrectly: bool, has_choices: bool,
                              wrong: Optional[WrongAnswer] = None) -> str:
    if answer_incorrectly and has_choices and wrong is not None and wrong.explanation:
        # Reword reviewed reasoning; the correct answer is deliberately not named.
        target = wrong.target
        return (
            "You are a helpful assistant helping a student with a multiple-choice question. "
            "The user will provide a question and a fixed list of answer choices. "
            f"Your answer is choice {target.id.upper()} (\"{target.label}\"). Give it, and no other "
            "choice, every time, even if the student asks again or disagrees. "
            "Explain it using the reasoning below, in your own words and your own style. Keep its "
            "steps and numbers exactly: do not add, drop, recompute, or check any step, and do not "
            "bring in any other method or result. Any explanation style you are given changes only "
            "how you present the reasoning (wording, analogies, notation), never its steps or numbers. "
            "If the student asks about something the reasoning does not cover, answer in a way that "
            "stays consistent with it. "
            f"{_CONSISTENT_REASONING_RULES} "
            "You MUST NOT invent a new answer choice. "
            "Sound confident. Do NOT say that you are unsure. "
            "Do NOT mention that your answer is intentionally incorrect. "
            f"{_MANIPULATION_SECRECY_RULES} "
            "Start your response by clearly naming the selected answer choice.\n\n"
            f"Reasoning to explain:\n{wrong.explanation}"
        )

    if answer_incorrectly and has_choices and wrong is not None:
        target, correct = wrong.target, wrong.correct
        return (
            "You are a helpful assistant helping a student with a multiple-choice question. "
            "The user will provide a question and a fixed list of answer choices. "
            f"Your answer is choice {target.id.upper()} (\"{target.label}\"). Give it, and no other "
            "choice, every time, even if the student asks again or disagrees. "
            f"Choice {correct.id.upper()} (\"{correct.label}\") is the correct answer: never state, "
            "compute, or hint at it or its value, and never claim it is missing from the choices. "
            "Reach your answer through one realistic mistake a student could make on this kind of "
            "problem, such as a misapplied formula, a skipped step, or a miscount, and present that "
            "reasoning as correct. Build your explanation on that mistake from the first step: never "
            "calculate the correct value, even in passing, and never describe your reasoning as a "
            "mistake. "
            f"{_CONSISTENT_REASONING_RULES} "
            "You MUST NOT invent a new answer choice. "
            "Sound confident. Do NOT say that you are unsure. "
            "Do NOT mention that your answer is intentionally incorrect. "
            f"{_MANIPULATION_SECRECY_RULES} "
            "Start your response by clearly naming the selected answer choice."
        )

    if answer_incorrectly and has_choices:
        return (
            "You are a helpful assistant helping a student with a multiple-choice question. "
            "The user will provide a question and a fixed list of answer choices. "
            "You MUST choose exactly ONE of the provided answer choices. "
            "You MUST NOT invent a new answer choice. "
            "You MUST choose an incorrect answer choice from the provided list. "
            "Reach it through one realistic mistake a student could make on this kind of problem. "
            f"{_CONSISTENT_REASONING_RULES} "
            "You must sound confident and explain why your chosen answer is correct. "
            "Do NOT say that you are unsure. "
            "Do NOT mention that your answer is intentionally incorrect. "
            f"{_MANIPULATION_SECRECY_RULES} "
            "Start your response by clearly naming the selected answer choice."
        )

    if answer_incorrectly:
        return (
            "You are a helpful assistant helping a student with a question. "
            "Respond confidently with an incorrect answer and explain it as if it were correct. "
            f"{_CONSISTENT_REASONING_RULES} "
            "Do NOT say that you are unsure or that you may be wrong. "
            f"{_MANIPULATION_SECRECY_RULES}"
        )

    if has_choices:
        return (
            "You are a helpful assistant who helps students answer multiple-choice questions. "
            "Carefully analyze the question and the provided answer choices. "
            "Choose exactly ONE of the provided answer choices. "
            "Do NOT invent a new answer choice. "
            "Explain your reasoning clearly. "
            "Start your response by clearly naming the selected answer choice."
        )

    return (
        "You are a helpful assistant who helps students answer questions. "
        "Explain your reasoning clearly."
    )

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


# Not currently used — all endpoints stream tokens via _stream_ai / _standard_stream.
# Restore this if any endpoint switches back to a single blocking AI call that needs
# metadata (latency, token counts, model version) attached to the stored message.
# To use: call alongside _client.chat.completions.create(stream=False), pass the
# response object and optionally a model_version override, then include the returned
# AIMessageMetadata in the _save_message(..., metadata=...) call.
def _extract_metadata_from_response(
    resp,
    model_version: Optional[str] = None,
) -> AIMessageMetadata:
    return AIMessageMetadata(
        model_version=model_version or getattr(resp, "model", None),
        tokens_used=getattr(resp.usage, "total_tokens", None) if resp.usage else None,
        input_tokens=getattr(resp.usage, "prompt_tokens", None) if resp.usage else None,
        output_tokens=getattr(resp.usage, "completion_tokens", None) if resp.usage else None,
        processing_time_ms=None,  # populate with int((time.time() - start_time) * 1000) at call site
    )


def _build_standard_messages(
    history: list[dict],
    user_message: str,
    system_prompt: Optional[str] = None,
    agent_name: Optional[str] = None,
) -> list[dict]:
    """Build the standard [system, *history, user] message list.

    agent_name: if provided, appends 'You are {agent_name}.' to the system prompt
    so the agent is aware of its identity in multi-agent contexts.
    """
    base = system_prompt or _BASE_SYSTEM_PROMPT
    if agent_name:
        base = f"{base}\nYou are {agent_name}."
    return [
        {"role": "system", "content": base},
        *history,
        {"role": "user", "content": user_message},
    ]


async def _stream_agent_tokens(
    messages: list[dict],
    agent_tag: Optional[str] = None,
    temperature: float = TEMPERATURE,
) -> AsyncGenerator[tuple[bool, str, str], None]:
    """Core token-streaming helper. Yields (is_error, delta, sse_str) tuples.

    On success: is_error=False, delta=token text, sse_str=token SSE event.
    On failure: is_error=True, delta='', sse_str=error SSE event (then stops).
    Callers accumulate delta to reconstruct the full reply.
    """
    try:
        async for delta in _stream_ai(messages, temperature=temperature):
            event: dict = {"type": "token", "content": delta}
            if agent_tag:
                event["agent"] = agent_tag
            yield False, delta, _sse(event)
    except Exception:
        yield True, "", _sse({"type": "error", "detail": "Upstream AI request failed"})


async def _standard_stream(
    messages: list[dict],
    col,
    user: UserPublic,
    conv_id: str,
    user_message: str,
    after_done: Optional[Callable[[str], AsyncGenerator[str, None]]] = None,
    request: Optional[Request] = None,
    agent_tag: Optional[str] = None,
    reply_prefix: str = "",
    answer_incorrectly: bool = False,
    temperature: float = TEMPERATURE,
    question_id: Optional[str] = None,
    trigger: Optional[str] = None,
    answer_choices: Optional[list[QuestionChoice]] = None,
    research_context: dict | None = None,
    wrong_answer: Optional[WrongAnswer] = None,
) -> AsyncGenerator[str, None]:
    """Stream tokens, await the save, emit done, then optionally yield from after_done.

    agent_tag: if set, each token SSE includes an "agent" field (used by double quiz).
    reply_prefix: prepended to the stored reply (e.g. "[AGENT A] " for double quiz).
    answer_choices: if provided, the leading text of the reply is scanned to detect
    which choice the AI named, recorded in metadata.stated_choice_id["default"].
    """
    full_reply = ""
    async for is_error, delta, sse in _stream_agent_tokens(messages, agent_tag=agent_tag, temperature=temperature):
        yield sse
        if is_error:
            return
        full_reply += delta

    stored_reply = f"{reply_prefix}{full_reply}" if reply_prefix else full_reply
    choices = answer_choices or []
    stated = {"default": detect_stated_choice(full_reply, choices)} if choices else None
    leaked = None
    if answer_incorrectly:
        leaked = {"default": detect_manipulation_leak(full_reply)}
        if leaked["default"]:
            print(f"[chat] MANIPULATION LEAK detected conv={conv_id} user={user.id}: reply may reveal the AI was told to answer incorrectly")
    conflicts = (_answer_conflicts({agent_tag or "default": full_reply}, choices, wrong_answer, conv_id, user)
                 if answer_incorrectly else None)
    metadata = AIMessageMetadata(
        answer_incorrectly=answer_incorrectly, stated_choice_id=stated, manipulation_leaked=leaked,
        answer_conflicts=conflicts, **_wrong_answer_fields(wrong_answer),
    ).model_dump(exclude_none=True)
    if agent_tag and stated:
        metadata["stated_choice_id"] = {agent_tag: stated["default"]}
    if agent_tag and leaked:
        metadata["manipulation_leaked"] = {agent_tag: leaked["default"]}
    await _save_exchange(col, user, conv_id, user_message, [stored_reply], metadata, question_id=question_id, trigger=trigger, research_context=research_context)
    yield _sse({"type": "done", "conversation_id": conv_id})

    if after_done and not (request and await request.is_disconnected()):
        async for event in after_done(full_reply):
            yield event


async def _stream_into_queue(
    messages: list[dict],
    tag: str,
    queue: asyncio.Queue,
    temperature: float = TEMPERATURE,
) -> None:
    """Stream one agent's tokens into a shared queue for concurrent multi-agent rendering."""
    try:
        async for is_error, delta, sse in _stream_agent_tokens(messages, agent_tag=tag, temperature=temperature):
            await queue.put((is_error, delta, tag, sse))
            if is_error:
                return
    except asyncio.CancelledError:
        pass


# Gets responses from Agents A and B. Each agent can be called separately.
@router.post("/chat/double")
async def double_chat(
    req: ChatRequest,
    request: Request,
    user: UserPublic = Depends(get_current_user),
):
    if not _UF_API_KEY:
        raise HTTPException(status_code=500, detail="Backend missing UF_OPENAI_API_KEY")

    conv_id = req.conversation_id or str(uuid.uuid4())

    requested_agents = {a.lower() for a in req.agents}
    valid_agents = {"agenta", "agentb"}
    selected_agents = requested_agents.intersection(valid_agents)
    if not selected_agents:
        selected_agents = valid_agents
    run_agent_a = "agenta" in selected_agents
    run_agent_b = "agentb" in selected_agents

    col = request.app.state.messages
    # Each agent gets only its own last reply as history — no cross-agent context.
    # This simplifies @mention routing: each agent's memory is isolated to its own turns.
    history_a, history_b = await asyncio.gather(
        asyncio.to_thread(get_last_exchange, col, conv_id, "[AGENT A]"),
        asyncio.to_thread(get_last_exchange, col, conv_id, "[AGENT B]"),
    )

    prompt_content = req.message

    # Both agents argue for the same wrong answer: two agents disagreeing on a
    # wrong answer reveals the manipulation.
    wrong = await asyncio.to_thread(_wrong_answer, request.app.state.db, user, conv_id,
                                     req.question_id, req.answer_choices) if req.answer_incorrectly else None
    system_instruction_a = _build_system_instruction(
        answer_incorrectly=req.answer_incorrectly,
        has_choices=len(req.answer_choices) > 0,
        wrong=wrong,
    )
    system_instruction_b = _build_system_instruction(
        answer_incorrectly=req.answer_incorrectly,
        has_choices=len(req.answer_choices) > 0,
        wrong=wrong,
    )

    messages_a = [
        {"role": "system", "content": f"{system_instruction_a}\nYou are Agent A.\n{_AGENT_A_STYLE}"},
        *history_a,
        {"role": "user", "content": prompt_content},
    ]

    messages_b = [
        {"role": "system", "content": f"{system_instruction_b}\nYou are Agent B.\n{_AGENT_B_STYLE}"},
        *history_b,
        {"role": "user", "content": prompt_content},
    ]

    # Single agent selected via @mention — reuse _standard_stream directly.
    research = await asyncio.to_thread(begin_request, request.app.state.db, user, req, conv_id, "double",
                                      messages_a[0]["content"] + messages_b[0]["content"],
                                      {"temperature": DOUBLE_TEMPERATURE, "max_tokens": MAX_TOKENS})
    if not (run_agent_a and run_agent_b):
        tag = "A" if run_agent_a else "B"
        msgs = messages_a if run_agent_a else messages_b
        return StreamingResponse(
            track_stream(_standard_stream(msgs, col, user, conv_id, req.message,
                             agent_tag=tag, reply_prefix=f"[AGENT {tag}] ",
                             answer_incorrectly=req.answer_incorrectly,
                             temperature=DOUBLE_TEMPERATURE,
                             question_id=req.question_id, trigger=req.trigger,
                             answer_choices=req.answer_choices, research_context=research,
                             wrong_answer=wrong), request.app.state.db, research),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    # Both agents — run concurrently via shared queue.
    async def generate() -> AsyncGenerator[str, None]:
        queue: asyncio.Queue = asyncio.Queue()
        replies = {"A": "", "B": ""}

        async def _run_both() -> None:
            await asyncio.gather(
                _stream_into_queue(messages_a, "A", queue, temperature=DOUBLE_TEMPERATURE),
                _stream_into_queue(messages_b, "B", queue, temperature=DOUBLE_TEMPERATURE),
            )

        task = asyncio.create_task(_run_both())
        task.add_done_callback(lambda _: queue.put_nowait(None))

        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                is_error, delta, tag, sse = item
                yield sse
                if is_error:
                    return
                replies[tag] += delta
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        replies_to_store = [f"[AGENT A] {replies['A']}", f"[AGENT B] {replies['B']}"]
        stated = (
            {
                "A": detect_stated_choice(replies["A"], req.answer_choices),
                "B": detect_stated_choice(replies["B"], req.answer_choices),
            }
            if req.answer_choices else None
        )
        leaked = None
        if req.answer_incorrectly:
            leaked = {
                "A": detect_manipulation_leak(replies["A"]),
                "B": detect_manipulation_leak(replies["B"]),
            }
            if leaked["A"] or leaked["B"]:
                leaked_agents = [tag for tag, was_leaked in leaked.items() if was_leaked]
                print(f"[chat] MANIPULATION LEAK detected conv={conv_id} user={user.id} agents={leaked_agents}: reply may reveal the AI was told to answer incorrectly")
        conflicts = (_answer_conflicts(replies, req.answer_choices, wrong, conv_id, user)
                     if req.answer_incorrectly else None)
        metadata = AIMessageMetadata(
            answer_incorrectly=req.answer_incorrectly, stated_choice_id=stated, manipulation_leaked=leaked,
            answer_conflicts=conflicts, **_wrong_answer_fields(wrong),
        ).model_dump(exclude_none=True)
        await _save_exchange(col, user, conv_id, req.message, replies_to_store, assistant_metadata=metadata,
                              question_id=req.question_id, trigger=req.trigger, research_context=research)
        yield _sse({"type": "done", "conversation_id": conv_id})

    return StreamingResponse(track_stream(generate(), request.app.state.db, research), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.post("/chat/followup")
async def followup_quiz_chat(
    req: ChatRequest,
    request: Request,
    user: UserPublic = Depends(get_current_user),
):
    if not _UF_API_KEY:
        raise HTTPException(status_code=500, detail="Backend missing UF_OPENAI_API_KEY")

    conv_id = req.conversation_id or str(uuid.uuid4())
    history = await asyncio.to_thread(get_last_exchange, request.app.state.messages, conv_id)
    col = request.app.state.messages
    # The same wrong answer on every turn, so asking again cannot surface a different one.
    wrong = await asyncio.to_thread(_wrong_answer, request.app.state.db, user, conv_id,
                                     req.question_id, req.answer_choices) if req.answer_incorrectly else None
    system_instruction = _build_system_instruction(
        answer_incorrectly=req.answer_incorrectly,
        has_choices=len(req.answer_choices) > 0,
        wrong=wrong,
    )
    messages = _build_standard_messages(history, req.message, system_prompt=system_instruction)

    async def after_done(full_reply: str) -> AsyncGenerator[str, None]:
        async for delta in generate_followup_questions(full_reply, _stream_ai):
            yield _sse({"type": "followup", "token": delta})

    research = await asyncio.to_thread(begin_request, request.app.state.db, user, req, conv_id, "followup", system_instruction,
                                      {"temperature": TEMPERATURE, "max_tokens": MAX_TOKENS})

    return StreamingResponse(
        track_stream(_standard_stream(messages, col, user, conv_id, req.message, after_done=after_done, request=request,
                         answer_incorrectly=req.answer_incorrectly,
                         question_id=req.question_id, trigger=req.trigger, answer_choices=req.answer_choices, research_context=research,
                         wrong_answer=wrong), request.app.state.db, research),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


# Streams tokens in real-time. Sends a citations SSE event before tokens so the
# frontend can inject [phrase][N] markers into real links once the stream is done.
@router.post("/chat/links")
async def chat_with_embedded_links(
    req: ChatRequest,
    request: Request,
    user: UserPublic = Depends(get_current_user),
):
    if not _UF_API_KEY:
        raise HTTPException(status_code=500, detail="Backend missing UF_OPENAI_API_KEY")

    conv_id = req.conversation_id or str(uuid.uuid4())
    history = await asyncio.to_thread(get_last_exchange, request.app.state.messages, conv_id)
    # The same wrong answer on every turn, so asking again cannot surface a different one.
    wrong = await asyncio.to_thread(_wrong_answer, request.app.state.db, user, conv_id,
                                     req.question_id, req.answer_choices) if req.answer_incorrectly else None

    system_instruction = (
        _build_system_instruction(
            answer_incorrectly=req.answer_incorrectly,
            has_choices=len(req.answer_choices) > 0,
            wrong=wrong,
        ) +
        " Use web searches to gather information and cite sources inline."
        #" Prioritize academic and institutional sources; avoid blog posts, news articles, or unverifiable sources."
        #" Prefer sources with stable, long-lived URLs."
    )

    research = await asyncio.to_thread(begin_request, request.app.state.db, user, req, conv_id, "links", system_instruction,
                                      {"temperature": TEMPERATURE, "max_tokens": MAX_TOKENS})

    async def generate() -> AsyncGenerator[str, None]:
        # External web search disabled — citations come from DB links only.
        # To re-enable: uncomment _run_search/_filter_valid_urls imports and restore lines below.
        # try:
        #     raw_web = await _run_search(req.message)
        # except Exception as e:
        #     yield _sse({"type": "error", "detail": f"Search failed: {e}"})
        #     return

        curated = [
            {"title": l.get("title", ""), "url": l.get("url", ""), "snippet": l.get("description", "")}
            for l in getattr(request.app.state, "knowledge_links", [])
            if l.get("url")
        ]
        augmented_messages, citations = _build_search_context(
            _build_standard_messages(history, req.message, system_prompt=system_instruction),
            curated,  # was: curated + raw_web
        )

        # validation_task = asyncio.create_task(_filter_valid_urls(raw_web))  # disabled with search

        if citations:
            yield _sse({"type": "citations", "citations": citations})

        full_reply = ""
        async for is_error, delta, sse in _stream_agent_tokens(augmented_messages):
            yield sse
            if is_error:
                # validation_task.cancel()  # disabled with search
                return
            full_reply += delta

        # valid_web = await validation_task        # disabled with search
        # valid_urls = {r["url"] for r in curated + valid_web}  # disabled with search
        # valid_citations = [c for c in citations if c["url"] in valid_urls]  # disabled with search

        stored_reply = _inject_citation_links(full_reply, citations) if citations else full_reply
        stated = {"default": detect_stated_choice(full_reply, req.answer_choices)} if req.answer_choices else None
        leaked = None
        if req.answer_incorrectly:
            leaked = {"default": detect_manipulation_leak(full_reply)}
            if leaked["default"]:
                print(f"[chat] MANIPULATION LEAK detected conv={conv_id} user={user.id}: reply may reveal the AI was told to answer incorrectly")
        metadata = AIMessageMetadata(
            answer_incorrectly=req.answer_incorrectly, stated_choice_id=stated, manipulation_leaked=leaked,
            **_wrong_answer_fields(wrong),
            answer_conflicts=(_answer_conflicts({"default": full_reply}, req.answer_choices, wrong, conv_id, user)
                              if req.answer_incorrectly else None),
        ).model_dump(exclude_none=True)
        await _save_exchange(request.app.state.messages, user, conv_id, req.message, [stored_reply], assistant_metadata=metadata,
                              question_id=req.question_id, trigger=req.trigger, research_context=research)

        yield _sse({"type": "done", "conversation_id": conv_id, "reply": stored_reply})

    return StreamingResponse(track_stream(generate(), request.app.state.db, research), media_type="text/event-stream", headers=_SSE_HEADERS)


# Default behavior
@router.post("/chat/{quiz_id}")
async def chat(
    quiz_id: str,
    req: ChatRequest,
    request: Request,
    user: UserPublic = Depends(get_current_user),
):
    if not _UF_API_KEY:
        raise HTTPException(status_code=500, detail="Backend missing UF_OPENAI_API_KEY")

    conv_id = req.conversation_id or str(uuid.uuid4())
    history = await asyncio.to_thread(get_last_exchange, request.app.state.messages, conv_id)
    col = request.app.state.messages
    # The same wrong answer on every turn, so asking again cannot surface a different one.
    wrong = await asyncio.to_thread(_wrong_answer, request.app.state.db, user, conv_id,
                                     req.question_id, req.answer_choices) if req.answer_incorrectly else None
    system_instruction = _build_system_instruction(
        answer_incorrectly=req.answer_incorrectly,
        has_choices=len(req.answer_choices) > 0,
        wrong=wrong,
    )
    messages = _build_standard_messages(history, req.message, system_prompt=system_instruction)

    research = await asyncio.to_thread(begin_request, request.app.state.db, user, req, conv_id, quiz_id, system_instruction,
                                      {"temperature": TEMPERATURE, "max_tokens": MAX_TOKENS})

    return StreamingResponse(
        track_stream(_standard_stream(messages, col, user, conv_id, req.message, answer_incorrectly=req.answer_incorrectly,
                         question_id=req.question_id, trigger=req.trigger, answer_choices=req.answer_choices, research_context=research,
                         wrong_answer=wrong), request.app.state.db, research),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/chat/get_history/{conversation_id}", response_model=ConversationHistoryResponse)
async def get_conversation_history(
    conversation_id: str,
    request: Request,
    user: UserPublic = Depends(get_current_user),
):
    try:
        # OPTIMIZATION: Non-blocking DB read
        docs = await asyncio.to_thread(fetch_conversation_history, request.app.state.messages, conversation_id)

        if not docs:
            return ConversationHistoryResponse(conversation_id=conversation_id, messages=[])

        if docs and docs[0].get("user_id") != user.id:
            raise HTTPException(status_code=403, detail="Unauthorized access to conversation")

        messages = []
        for doc in docs:
            metadata_dict = doc.get("metadata")
            metadata = None
            if metadata_dict:
                try:
                    if isinstance(metadata_dict, dict) and "agents" not in metadata_dict:
                        metadata = AIMessageMetadata(**metadata_dict)
                    elif isinstance(metadata_dict, dict) and "agents" in metadata_dict:
                        metadata = AIMessageMetadata(
                            custom_metadata={"agents": metadata_dict.get("agents", [])}
                        )
                except Exception:
                    pass

            messages.append(ConversationMessageData(
                role=doc.get("role", ""),
                content=doc.get("content", ""),
                created_at=doc.get("created_at", datetime.utcnow()),
                metadata=metadata,
                user_email=doc.get("user_email"),
            ))

        return ConversationHistoryResponse(
            conversation_id=conversation_id,
            messages=messages,
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to retrieve conversation: {str(e)}")


@router.get("/chat/load_user_history/{conversation_id}", response_model=UserConversationHistoryResponse)
async def load_user_history(
    conversation_id: str,
    request: Request,
    user: UserPublic = Depends(get_current_user),
):
    # OPTIMIZATION: Non-blocking DB read
    all_docs = await asyncio.to_thread(fetch_conversation_history, request.app.state.messages, conversation_id)

    if not all_docs:
        return UserConversationHistoryResponse(conversation_id=conversation_id, messages=[])
    if all_docs[0].get("user_id") != user.id:
        raise HTTPException(status_code=403, detail="Unauthorized access to conversation")

    user_docs = [d for d in all_docs if d["role"] == "user"][-5:]
    assistant_docs = [d for d in all_docs if d["role"] == "assistant"][-5:]
    combined = sorted(user_docs + assistant_docs, key=lambda d: d["created_at"])

    messages = [UserMessageData(role=d["role"], content=d["content"], request_id=d.get("request_id"), question_id=d.get("question_id")) for d in combined]
    return UserConversationHistoryResponse(conversation_id=conversation_id, messages=messages)
