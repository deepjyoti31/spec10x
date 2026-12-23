"""
Spec10x Backend — WebSocket for Real-Time Processing Updates

Clients connect via WS /ws/processing to receive live status
updates as interviews are processed by background workers.
"""

import logging
import json

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from sqlalchemy import select

from app.core.auth import verify_firebase_token, resolve_data_owner
from app.core.database import get_session_factory
from app.core.pubsub import subscribe_user
from app.models import User, Interview, InterviewStatus
import asyncio

logger = logging.getLogger(__name__)
router = APIRouter(tags=["WebSocket"])


@router.websocket("/ws/processing")
async def processing_updates(
    websocket: WebSocket,
    token: str = Query(default=""),
):
    """
    WebSocket endpoint for real-time interview processing updates.

    Connect with: ws://localhost:8000/ws/processing?token=<firebase_token>

    Sends JSON messages:
    {
        "interview_id": "...",
        "status": "analyzing",
        "message": "Extracting themes..."
    }
    """
    await websocket.accept()
    
    # Authenticate
    claims = verify_firebase_token(token)
    if claims is None:
        logger.warning(f"WebSocket: Auth failed for token starting with {token[:10]}...")
        await websocket.close(code=4001, reason="Invalid token")
        return

    firebase_uid = claims.get("uid", "")
    
    # Look up the database user to get the DB UUID — the worker publishes
    # status updates keyed by the DB user UUID, not the Firebase UID.
    try:
        async with get_session_factory()() as db:
            stmt = select(User).where(User.firebase_uid == firebase_uid)
            result = await db.execute(stmt)
            user = result.scalar_one_or_none()

            if user is None:
                logger.warning(f"WebSocket: No DB user found for Firebase UID {firebase_uid}")
                await websocket.close(code=4001, reason="User not found")
                return

            # v1.1 multi-user: interviews in a shared workspace belong to the
            # workspace owner's pool, and the worker publishes updates keyed
            # by that pool's user UUID — subscribe to the scoped id.
            user = await resolve_data_owner(db, user)

        user_id = str(user.id)
    except Exception as e:
        logger.error(f"WebSocket: Failed to look up user: {e}")
        await websocket.close(code=1011, reason="Internal error")
        return

    logger.info(f"WebSocket connected for user {user_id} (firebase: {firebase_uid})")
    
    # 1. Send initial state of all currently processing or recently updated interviews
    try:
        async with get_session_factory()() as db:
            stmt = (
                select(Interview)
                .where(Interview.user_id == user.id)
                .order_by(Interview.updated_at.desc())
                .limit(20)
            )
            result = await db.execute(stmt)
            interviews = result.scalars().all()
            
            for interview in interviews:
                await websocket.send_json({
                    "interview_id": str(interview.id),
                    "status": interview.status.value,
                    "message": f"Status: {interview.status.value}"
                })
            logger.info(f"WebSocket: Sent initial state for {len(interviews)} interviews to user {user_id}")
    except Exception as e:
        logger.error(f"WebSocket: Failed to send initial state: {e}")

    # 2. Stream updates until the client goes away. All three run together
    # because each can be the one that notices: Redis may stay silent for hours,
    # so waiting only on it kept a subscription open for every closed tab.
    async def forward_updates():
        async for status_msg in subscribe_user(user_id):
            await websocket.send_json(status_msg)

    async def keep_alive():
        while True:
            await asyncio.sleep(30)
            await websocket.send_json({"type": "ping"})

    async def wait_for_disconnect():
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass

    tasks = [
        asyncio.create_task(run())
        for run in (forward_updates, keep_alive, wait_for_disconnect)
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        error = next((task.exception() for task in done if task.exception()), None)
        if error is None or isinstance(error, WebSocketDisconnect):
            logger.info(f"WebSocket disconnected for user {user_id}")
        else:
            logger.error(f"WebSocket error for user {user_id}: {error!r}")
            try:
                await websocket.close(code=1011, reason="Internal error")
            except Exception:
                pass
    finally:
        for task in tasks:
            task.cancel()
        # Waiting lets subscribe_user release its Redis subscription.
        await asyncio.gather(*tasks, return_exceptions=True)
