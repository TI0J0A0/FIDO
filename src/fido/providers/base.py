"""The provider contract.

A provider turns a ProviderRequest into a ProviderResponse, or raises ProviderError.
It must not touch the database, mutate state, or execute tools on its own: the
orchestrator owns all of that. Real adapters (M1+) must honor
`request.timeout_seconds` and `request.max_output_tokens`, report token usage when
the vendor returns it, and keep vendor SDK imports inside
their own module so the domain stays vendor-neutral.
"""

from __future__ import annotations

from typing import Protocol

from fido.core.contracts import ProviderRequest, ProviderResponse


class TextProvider(Protocol):
    name: str
    model: str
    # True if calls can cost money. The budget treats a provider that does not
    # declare this as billable (fail closed).
    billable: bool

    def generate(self, request: ProviderRequest) -> ProviderResponse: ...
