"""Request/response bodies for routes_auth.py and routes_users.py.

A password is a `SecretStr` everywhere it enters: its repr is masked, so it cannot reach a
log line or a traceback by being printed with the rest of the body. The app's 422 handler
(api/app.py) already keeps request input out of validation errors.
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from warden.identity.accounts import MAX_PASSWORD_CHARS, MIN_PASSWORD_CHARS

# A shape check, not validation of deliverability: nothing here sends mail, the address is
# only a login name. `email-validator` would be a new dependency for that.
Email = Annotated[str, Field(max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")]
Role = Literal["user", "worker", "admin"]
NewPassword = Annotated[
    SecretStr, Field(min_length=MIN_PASSWORD_CHARS, max_length=MAX_PASSWORD_CHARS)
]


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: Email
    # No minimum here: a short password is simply wrong, and saying "too short" would tell
    # a guesser the rule. The maximum bounds the scrypt input.
    password: SecretStr = Field(min_length=1, max_length=MAX_PASSWORD_CHARS)


class MeOut(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    scopes: list[str]


class LoginOut(BaseModel):
    token: str
    expires_at: datetime
    user: MeOut


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    created_at: datetime
    disabled_at: datetime | None
    locked_until: datetime | None


class UserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: Email
    password: NewPassword
    role: Role


class UserPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Role | None = None
    disabled: bool | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        if self.role is None and self.disabled is None:
            raise ValueError("give role, disabled or both")
        return self


class PasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: NewPassword
