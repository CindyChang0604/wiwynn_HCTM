from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

Role = Literal["admin", "user", "viewer"]


def _normalise_email(v: str) -> str:
    v = v.strip()
    local, sep, domain = v.rpartition("@")
    if not sep or not local or "." not in domain or " " in v:
        raise ValueError("not a valid email address")
    return v


# A light check on purpose: strict validators reject reserved domains such as
# the seed accounts' "@hctm.local".
Email = Annotated[str, Field(min_length=3, max_length=254), AfterValidator(_normalise_email)]


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    display_name: str
    role: Role
    is_active: bool
    created_at: datetime


class RegisterIn(BaseModel):
    email: Email
    password: str = Field(min_length=8, max_length=128)
    display_name: str = Field("", max_length=100)


class LoginIn(BaseModel):
    email: Email
    password: str = Field(min_length=1, max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Seconds until the token expires.")
    user: UserOut


class UserPatchIn(BaseModel):
    role: Role | None = None
    is_active: bool | None = None
