"""
Spec10x Backend — Auth API Routes
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (
    get_current_user,
    get_or_create_user_from_claims,
    verify_firebase_token,
)
from app.core.database import get_db
from app.models import User
from app.schemas import AuthVerifyRequest, UserResponse
from pydantic import BaseModel, EmailStr

class EmailCheckRequest(BaseModel):
    email: EmailStr

class EmailCheckResponse(BaseModel):
    exists: bool

router = APIRouter(prefix="/api/auth", tags=["Auth"])


@router.post("/verify", response_model=UserResponse)
async def verify_token(
    request: AuthVerifyRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Verify a Firebase ID token and return the user.
    Creates a new user account on first login.
    Handles concurrent requests gracefully (duplicate key → re-fetch).
    """
    claims = verify_firebase_token(request.token)

    if claims is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )

    return await get_or_create_user_from_claims(db, claims)


@router.post("/check-email", response_model=EmailCheckResponse)
async def check_email(
    request: EmailCheckRequest,
    db: AsyncSession = Depends(get_db),
):
    """Check if an email is already registered."""
    stmt = select(User).where(User.email == request.email)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    return EmailCheckResponse(exists=user is not None)


@router.get("/me", response_model=UserResponse)
async def get_me(current_user: User = Depends(get_current_user)):
    """Get the currently authenticated user."""
    return current_user

