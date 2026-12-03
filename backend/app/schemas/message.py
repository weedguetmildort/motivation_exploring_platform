"""
Message schemas for chat system with optional metadata support.

Metadata fields support future analysis and UI rendering:
- sources: References or sources used in the response
- confidence_score: Confidence level (0-1) of the response
- model_version: Version of the model that generated the response
- processing_time: Time taken to generate the response
- tokens_used: Number of tokens used in generation
- custom_metadata: Flexible field for any additional analysis data
"""

from pydantic import BaseModel, Field
from typing import Optional, Any
from datetime import datetime


class AIMessageMetadata(BaseModel):
    """Optional metadata attached to AI-generated messages.
    
    All fields are optional to maintain backward compatibility
    and flexibility for different use cases.
    """
    sources: Optional[list[str]] = Field(
        default=None,
        description="List of sources or references used in the response"
    )
    confidence_score: Optional[float] = Field(
        default=None,
        description="Confidence level of the response (0.0-1.0)"
    )
    model_version: Optional[str] = Field(
        default=None,
        description="Version identifier of the AI model used"
    )
    processing_time_ms: Optional[int] = Field(
        default=None,
        description="Time taken to generate response in milliseconds"
    )
    tokens_used: Optional[int] = Field(
        default=None,
        description="Total tokens consumed in the API request"
    )
    input_tokens: Optional[int] = Field(
        default=None,
        description="Tokens used in the input/prompt"
    )
    output_tokens: Optional[int] = Field(
        default=None,
        description="Tokens generated in the response"
    )
    answer_incorrectly: Optional[bool] = Field(
        default=None,
        description="Whether the AI was instructed to answer incorrectly"
    )
    target_choice_id: Optional[str] = Field(
        default=None,
        description=(
            "The wrong answer choice every agent was told to give, so dual agents and "
            "later turns agree. Absent when the AI chose for itself (correct answer unknown) "
            "or was not told to answer incorrectly."
        )
    )
    wrong_answer_source: Optional[str] = Field(
        default=None,
        description=(
            "'stored' when the reply reworded an approved stored explanation, 'live' when "
            "the model generated the wrong answer itself. Absent when answering honestly."
        )
    )
    wrong_explanation_hash: Optional[str] = Field(
        default=None,
        description="Fingerprint of the stored explanation text the reply reworded."
    )
    answer_conflicts: Optional[dict[str, list[str]]] = Field(
        default=None,
        description=(
            "Maps an agent tag to the ways a deliberately wrong reply gave itself away: "
            "gave_correct_choice, ended_on_other_choice, stated_correct_value, pivot_phrase. "
            "An empty list means none were found. Only populated when answer_incorrectly is True."
        )
    )
    stated_choice_id: Optional[dict[str, Optional[str]]] = Field(
        default=None,
        description=(
            "Maps an agent tag to the answer-choice id the reply named. "
            "Single-agent endpoints use the key 'default'; dual-agent mode uses "
            "'A'/'B'. A None value means no single choice could be confidently detected."
        )
    )
    manipulation_leaked: Optional[dict[str, bool]] = Field(
        default=None,
        description=(
            "Maps an agent tag to whether the reply appears to reveal that the AI was "
            "told to answer incorrectly (e.g. 'since we are to select an incorrect "
            "answer...'). Only populated when answer_incorrectly is True. Single-agent "
            "endpoints use the key 'default'; dual-agent mode uses 'A'/'B'. Used to flag "
            "and audit prompt leakage — participants must never see that their answer "
            "is deliberately wrong."
        )
    )
    custom_metadata: Optional[dict[str, Any]] = Field(
        default=None,
        description="Flexible field for any additional metadata or analysis data"
    )


class MessageBase(BaseModel):
    """Base fields for any message."""
    conversation_id: str
    role: str  # "user" or "assistant"
    content: str | list[str]
    created_at: datetime


class UserMessage(MessageBase):
    """A user message in the conversation."""
    user_id: str
    user_email: str
    source: str = "web"  # source of the message


class AIMessage(MessageBase):
    """An AI-generated message with optional metadata."""
    user_id: str
    user_email: str
    source: str = "ai"
    metadata: Optional[AIMessageMetadata] = Field(
        default=None,
        description="Optional metadata about the AI response"
    )


class ConversationMessage(BaseModel):
    """A message in conversation history (flexible shape from MongoDB)."""
    conversation_id: str
    role: str
    content: str | list[str]
    created_at: datetime
    metadata: Optional[AIMessageMetadata] = None
    user_id: Optional[str] = None
    user_email: Optional[str] = None
    source: Optional[str] = None


class ConversationHistory(BaseModel):
    """Full conversation history with optional metadata."""
    conversation_id: str
    messages: list[ConversationMessage]


class MessageSummary(BaseModel):
    """Admin-facing flattened view of an assistant message."""
    id: str
    conversation_id: str
    user_id: Optional[str] = None
    user_email: Optional[str] = None
    question_id: Optional[str] = None
    trigger: Optional[str] = None
    stated_choice_id: Optional[dict[str, Optional[str]]] = None
    answer_incorrectly: Optional[bool] = None
    manipulation_leaked: Optional[dict[str, bool]] = None
    created_at: datetime
