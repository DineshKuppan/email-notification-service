"""Email provider abstraction.

Providers raise:
- ``TransientProviderError`` for failures worth retrying (timeouts, connection problems, 4xx,
  and provider-wide problems such as bad credentials). These also count toward the circuit
  breaker.
- ``PermanentProviderError`` for failures specific to one message that retrying will not fix
  (e.g. 5xx recipient rejected). ``suppress=True`` means the address itself is bad and should go
  on the suppression list.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class OutgoingEmail:
    to: str
    sender: str
    subject: str
    body: str
    # Extra message headers, e.g. List-Unsubscribe / List-Unsubscribe-Post.
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SendResult:
    provider_message_id: str | None = None


class ProviderError(Exception):
    pass


class TransientProviderError(ProviderError):
    pass


class PermanentProviderError(ProviderError):
    def __init__(self, message: str, *, suppress: bool = False) -> None:
        super().__init__(message)
        self.suppress = suppress


class EmailSender(Protocol):
    name: str

    async def send(self, email: OutgoingEmail) -> SendResult: ...

    async def close(self) -> None: ...
