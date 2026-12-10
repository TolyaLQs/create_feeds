from pydantic import BaseModel, Field, EmailStr
from typing import Optional
from datetime import datetime


class UserRegister(BaseModel):
    email: EmailStr
    username: str = Field(..., min_length=3, max_length=100, pattern=f"^[^/]+$")
    password: str = Field(..., min_length=8)


class UserLogin(BaseModel):
    email: EmailStr | str
    password: str


class AccountDelete(BaseModel):
    password: str


class EmailVerify(BaseModel):
    token: str = Field(..., min_length=10, max_length=200)


class EmailResend(BaseModel):
    email: EmailStr


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirm(BaseModel):
    token: str = Field(..., min_length=10, max_length=200)
    new_password: str = Field(..., min_length=8)


class UserResponse(BaseModel):
    id: int
    email: str
    username: str
    is_verified: bool
    is_moderator: bool
    created_at: datetime

    class Config:
        from_attributes = True


class PasswordChange(BaseModel):
    old_password: str
    new_password: str = Field(..., min_length=8)

