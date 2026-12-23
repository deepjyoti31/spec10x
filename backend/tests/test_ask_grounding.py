"""
Ask must cite the excerpts its answer used, and understand follow-up questions.
"""

import json
import uuid
from unittest.mock import Mock

import pytest

from app.models import FileType, Interview, InterviewStatus, TranscriptChunk, User
from tests.conftest import AUTH_HEADER
from tests.test_workspace_api import multi_client  # noqa: F401 (fixture)

pytestmark = pytest.mark.asyncio


def _axis(index: int) -> list[float]:
    vector = [0.0] * 768
    vector[index] = 1.0
    return vector


async def test_citations_and_follow_ups(
    multi_client, db_session, mock_genai_client_global  # noqa: F811
):
    tag = uuid.uuid4().hex[:8]
    multi_client.act_as(f"ask-{tag}", f"ask-{tag}@spec10xtest.com", "Ask")
    me = (await multi_client.get("/api/auth/me", headers=AUTH_HEADER)).json()
    user = await db_session.get(User, uuid.UUID(me["id"]))
    # The first chunk is the closest match, the second is what answers.
    for index, (name, content) in enumerate(
        [("intro.txt", "We talked about the weather."), ("ana.txt", "Ana: Exports time out. Every day.")]
    ):
        interview = Interview(
            user_id=user.id, filename=name, file_type=FileType.txt,
            storage_path="", status=InterviewStatus.done,
        )
        db_session.add(interview)
        await db_session.flush()
        db_session.add(
            TranscriptChunk(
                interview_id=interview.id, chunk_index=0, content=content, embedding=_axis(index)
            )
        )
    await db_session.commit()

    models = mock_genai_client_global.models
    models.embed_content.return_value = Mock(embeddings=[Mock(values=_axis(0))])
    answer = {
        "answer": "Exports **time out**.",
        "citations": [
            {"excerpt": 2, "quote": "exports time out"},
            {"excerpt": 2, "quote": "I never said this about anything at all"},
            {"excerpt": 99, "quote": "no such excerpt"},
            {"excerpt": "x"},
        ],
    }
    models.generate_content.return_value = Mock(text=json.dumps(answer))

    first = await multi_client.post(
        "/api/ask", json={"question": "What breaks?"}, headers=AUTH_HEADER
    )
    assert first.status_code == 200, first.text
    citations = first.json()["citations"]
    # Only the excerpt the answer used, in the customer's exact words. Invented
    # wording is replaced by the excerpt itself.
    assert {c["filename"] for c in citations} == {"ana.txt"}
    assert [c["quote"] for c in citations] == [
        "Exports time out",
        "Ana: Exports time out. Every day.",
    ]

    models.generate_content.reset_mock()
    conversation_id = first.json()["conversation_id"]
    follow_up = await multi_client.post(
        "/api/ask",
        json={"question": "How often?", "conversation_id": conversation_id},
        headers=AUTH_HEADER,
    )
    assert follow_up.status_code == 200
    assert models.embed_content.call_args.kwargs["contents"] == "What breaks?\nHow often?"
    prompt = models.generate_content.call_args_list[0].kwargs["contents"]
    assert "User: What breaks?" in prompt
    assert "You: Exports **time out**." in prompt

    # Reopening the conversation still shows the citations.
    saved = await multi_client.get(
        f"/api/ask/conversations/{conversation_id}", headers=AUTH_HEADER
    )
    messages = saved.json()["messages"]
    assert messages[0]["citations"] == []
    assert messages[1]["citations"][0]["quote"] == "Exports time out"
