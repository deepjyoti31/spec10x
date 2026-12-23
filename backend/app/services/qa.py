"""
Spec10x Backend — RAG Q&A Service

Answers user questions using interview data via vector similarity + Gemini.
"""

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field

from google import genai
from google.genai import types

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import (
    Interview, AskConversation, AskMessage,
    MessageRole,
)
from app.services.quotes import QuoteLocator

logger = logging.getLogger(__name__)

# Earlier messages sent along with a follow-up: three exchanges, shortened.
HISTORY_MESSAGES = 6
HISTORY_MESSAGE_CHARS = 1500

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "description": "The answer, in markdown"},
        "citations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "excerpt": {"type": "integer", "description": "Excerpt number"},
                    "quote": {
                        "type": "string",
                        "description": "Exact words from that excerpt",
                    },
                },
                "required": ["excerpt", "quote"],
            },
        },
    },
    "required": ["answer", "citations"],
}


@dataclass
class Citation:
    """A citation linking an answer to source material."""
    interview_id: str
    interview_filename: str
    quote: str
    chunk_id: str | None = None


@dataclass
class AskResponse:
    """Response from the Q&A system."""
    answer: str
    citations: list[Citation] = field(default_factory=list)
    suggested_followups: list[str] = field(default_factory=list)
    conversation_id: str = ""
    message_id: str = ""


async def ask_question(
    db: AsyncSession,
    user_id: uuid.UUID,
    question: str,
    conversation_id: uuid.UUID | None = None,
) -> AskResponse:
    """
    Answer a user's question about their interview data.

    Args:
        db: Database session
        user_id: Current user's ID
        question: The user's question
        conversation_id: Existing conversation ID (or None for new)

    Returns:
        AskResponse with answer, citations, and follow-up suggestions
    """
    # Get or create conversation
    if conversation_id:
        stmt = select(AskConversation).where(
            AskConversation.id == conversation_id,
            AskConversation.user_id == user_id,
        )
        result = await db.execute(stmt)
        conversation = result.scalar_one_or_none()
        if not conversation:
            conversation = await _create_conversation(db, user_id, question)
    else:
        conversation = await _create_conversation(db, user_id, question)

    history = await _recent_messages(db, conversation.id)

    # Save user message
    user_msg = AskMessage(
        conversation_id=conversation.id,
        role=MessageRole.user,
        content=question,
    )
    db.add(user_msg)
    await db.flush()

    # Generate answer
    response = await _real_answer(db, user_id, question, history)

    # Save assistant message
    assistant_msg = AskMessage(
        conversation_id=conversation.id,
        role=MessageRole.assistant,
        content=response.answer,
        citations={
            "citations": [
                {
                    "interview_id": c.interview_id,
                    "filename": c.interview_filename,
                    "quote": c.quote,
                }
                for c in response.citations
            ]
        },
    )
    db.add(assistant_msg)
    await db.flush()

    response.conversation_id = str(conversation.id)
    response.message_id = str(assistant_msg.id)
    return response


async def _create_conversation(
    db: AsyncSession,
    user_id: uuid.UUID,
    question: str,
) -> AskConversation:
    """Create a new Ask conversation."""
    title = question[:100] + ("..." if len(question) > 100 else "")
    conv = AskConversation(
        user_id=user_id,
        title=title,
    )
    db.add(conv)
    await db.flush()
    return conv



async def _recent_messages(
    db: AsyncSession, conversation_id: uuid.UUID
) -> list[AskMessage]:
    """The last few messages of a conversation, oldest first."""
    result = await db.execute(
        select(AskMessage)
        .where(AskMessage.conversation_id == conversation_id)
        .order_by(AskMessage.created_at.desc())
        .limit(HISTORY_MESSAGES)
    )
    return list(reversed(result.scalars().all()))


def _search_text(question: str, history: list[AskMessage]) -> str:
    """What to search for. "What about on mobile?" finds nothing useful alone,
    so a follow-up is searched together with the question before it."""
    previous = [msg.content for msg in history if msg.role == MessageRole.user]
    return f"{previous[-1]}\n{question}" if previous else question


def _format_history(history: list[AskMessage]) -> str:
    if not history:
        return ""
    lines = [
        f"{'User' if msg.role == MessageRole.user else 'You'}: "
        f"{msg.content[:HISTORY_MESSAGE_CHARS]}"
        for msg in history
    ]
    return "## Conversation So Far\n" + "\n".join(lines) + "\n\n"


def _build_citations(
    raw_citations, rows: list, interview_names: dict[uuid.UUID, str]
) -> list[Citation]:
    """Turn the model's citations into links to stored excerpts. Numbers that
    match no excerpt are dropped, and so is wording that is not in the excerpt:
    the excerpt's own opening is shown instead."""
    citations: list[Citation] = []
    seen: set[tuple[int, str]] = set()
    for raw in raw_citations or []:
        try:
            number = int(raw.get("excerpt"))
        except (AttributeError, TypeError, ValueError):
            continue
        if not 1 <= number <= len(rows):
            continue
        row = rows[number - 1]
        location = QuoteLocator(row.content).locate(str(raw.get("quote") or ""))
        if location:
            quote = row.content[slice(*location)]
        else:
            quote = row.content[:200] + ("..." if len(row.content) > 200 else "")
        if (number, quote) in seen:
            continue
        seen.add((number, quote))
        citations.append(
            Citation(
                interview_id=str(row.interview_id),
                interview_filename=interview_names.get(row.interview_id, "Unknown"),
                quote=quote,
                chunk_id=str(row.id),
            )
        )
    return citations


async def _real_answer(
    db: AsyncSession,
    user_id: uuid.UUID,
    question: str,
    history: list[AskMessage],
) -> AskResponse:
    """
    Real Q&A using vector similarity search + Gemini.

    Pipeline:
        1. Embed the question (with the previous one, for follow-ups)
        2. Find top-K similar transcript chunks via pgvector cosine distance
        3. Send them to Gemini as numbered excerpts, with the conversation
        4. Return the answer with the excerpts Gemini says it used
    """
    settings = get_settings()
    client = genai.Client(
        vertexai=True,
        project=settings.gcp_project_id,
        location=settings.gcp_location
    )

    try:
        # Step 1: Embed the question
        emb_response = await asyncio.to_thread(
            client.models.embed_content,
            model="gemini-embedding-001",
            contents=_search_text(question, history),
            config=types.EmbedContentConfig(task_type="RETRIEVAL_QUERY", output_dimensionality=768)
        )
        if not emb_response.embeddings:
            raise ValueError("No embeddings returned")
        question_embedding = emb_response.embeddings[0].values

        # Step 2: Vector search — find top 10 similar chunks for this user
        # Using pgvector's cosine distance operator (<=>)
        embedding_str = "[" + ",".join(str(x) for x in question_embedding) + "]"

        vector_sql = text("""
            SELECT tc.id, tc.content, tc.interview_id,
                   tc.embedding <=> :query_embedding AS distance
            FROM transcript_chunks tc
            JOIN interviews i ON tc.interview_id = i.id
            WHERE i.user_id = :user_id
              AND tc.embedding IS NOT NULL
            ORDER BY tc.embedding <=> :query_embedding
            LIMIT 10
        """)

        result = await db.execute(
            vector_sql,
            {"query_embedding": embedding_str, "user_id": str(user_id)},
        )
        rows = result.fetchall()

        if not rows:
            logger.info("No embedding chunks found for question")
            return AskResponse(
                answer="I couldn't find relevant information in your interviews to answer this question.",
            )

        names_result = await db.execute(
            select(Interview.id, Interview.filename).where(
                Interview.id.in_({row.interview_id for row in rows})
            )
        )
        interview_names = {row.id: row.filename for row in names_result.all()}

        # Step 3: Ask with numbered excerpts, so citations map back to rows
        excerpts = "\n---\n".join(
            f"[{number}] ({interview_names.get(row.interview_id, 'Unknown')})\n{row.content}"
            for number, row in enumerate(rows, start=1)
        )
        prompt = (
            f"{_format_history(history)}"
            f"## User Question\n{question}\n\n"
            f"## Interview Excerpts\n{excerpts}\n\n"
            f"Answer the question based on these excerpts. "
            f"Use bullet points and bold key findings."
        )

        response = await asyncio.to_thread(
            client.models.generate_content,
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.3,
                max_output_tokens=8192,
                response_mime_type="application/json",
                response_schema=ANSWER_SCHEMA,
                system_instruction=(
                    "You are a product research analyst. Answer the user's question "
                    "based ONLY on the numbered interview transcript excerpts provided. "
                    "Use the conversation so far only to understand what the question "
                    "refers to, never as evidence. "
                    "If the excerpts don't contain relevant information, say so honestly "
                    "and return no citations. "
                    "Write the answer in clear markdown without excerpt numbers. "
                    "In citations, list each excerpt that supports the answer, with the "
                    "exact words from it that do."
                ),
            )
        )

        data = json.loads(response.text)
        answer = (data.get("answer") or "").strip()
        if not answer:
            raise ValueError("Model returned an empty answer")

        # Step 4: Keep only citations that point at real excerpts
        citations = _build_citations(data.get("citations"), rows, interview_names)

        # Generate follow-up suggestions using Gemini
        followups = await _ai_suggest_followups(client, question, answer, settings)

        logger.info(
            f"Gemini Q&A complete: {len(answer)} chars, "
            f"{len(citations)} citations"
        )

        return AskResponse(
            answer=answer,
            citations=citations,
            suggested_followups=followups,
        )

    except Exception as e:
        logger.error(f"Vertex AI Q&A failed: {e}")
        raise


async def _ai_suggest_followups(
    client: genai.Client,
    question: str,
    answer: str,
    settings,
) -> list[str]:
    """Generate follow-up question suggestions using Gemini."""
    try:
        response = await asyncio.to_thread(
            client.models.generate_content,
            model=settings.gemini_model,
            contents=(
                f"Based on this Q&A about customer interviews, "
                f"suggest exactly 3 concise follow-up questions.\n\n"
                f"Question: {question}\nAnswer: {answer[:500]}\n\n"
                f"Respond as a JSON array of 3 strings, e.g. [\"q1\", \"q2\", \"q3\"]"
            ),
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.5,
                max_output_tokens=200,
            ),
        )
        followups = json.loads(response.text)
        if isinstance(followups, list):
            return followups[:3]
    except Exception:
        pass
    return _suggest_followups(question, [])


def _suggest_followups(question: str, insights: list) -> list[str]:
    """Generate 3 suggested follow-up questions."""
    base_followups = [
        "What solutions did users suggest for this?",
        "How does sentiment differ across user segments?",
        "What are the most frequently mentioned issues?",
        "Which users feel most strongly about this?",
        "Are there any positive aspects of this topic?",
        "How has this feedback changed over time?",
    ]

    # Pick 3 that are different from the question
    selected = []
    for f in base_followups:
        if f.lower() not in question.lower() and len(selected) < 3:
            selected.append(f)

    return selected[:3]


async def get_starters(
    db: AsyncSession,
    user_id: uuid.UUID,
) -> list[str]:
    """Generate dynamic starter questions based on recent interviews."""
    settings = get_settings()
    client = genai.Client(
        vertexai=True,
        project=settings.gcp_project_id,
        location=settings.gcp_location
    )

    # Default starters as fallback
    default_starters = [
        "What are the top pain points?",
        "What do users love about the product?",
        "What features are most requested?",
        "What's the overall sentiment?",
    ]

    try:
        # Get some recent chunks to ground the questions
        stmt = text("""
            SELECT tc.content
            FROM transcript_chunks tc
            JOIN interviews i ON tc.interview_id = i.id
            WHERE i.user_id = :user_id
            ORDER BY tc.created_at DESC
            LIMIT 15
        """)
        result = await db.execute(stmt, {"user_id": str(user_id)})
        rows = result.fetchall()

        if not rows:
            return default_starters

        context_parts = [r.content for r in rows]
        context = "\n---\n".join(context_parts)

        prompt = (
            f"Based on the following excerpts from recent user interviews:\n{context}\n\n"
            f"Suggest exactly 4 insightful questions a product manager could ask to understand the user data better. "
            f"Make them concise and specific to the topics discussed. "
            f'Respond as a JSON array of 4 strings, e.g. ["q1", "q2", "q3", "q4"]'
        )
        response = await asyncio.to_thread(
            client.models.generate_content,
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.7,
            ),
        )
        starters = json.loads(response.text)
        if isinstance(starters, list) and len(starters) >= 4:
            return starters[:4]
    except Exception as e:
        logger.error(f"Failed to generate starters: {e}")

    return default_starters

