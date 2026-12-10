"""The provider contract.

A provider turns a ProviderRequest into a ProviderResponse, or raises ProviderError.
It must not touch the database, mutate state, or execute tools on its own: the
orchestrator owns all of that. Real adapters (M1+) must honor
`request.timeout_seconds` and `request.max_output_tokens`, report token usage when
the vendor returns it, and keep vendor SDK imports inside
their own module so the domain stays vendor-neutral.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from fido.core.contracts import (
    ProviderRequest,
    ProviderResponse,
    SpeechRequest,
    SpeechResponse,
    TranscriptionRequest,
)


class TextProvider(Protocol):
    name: str
    model: str
    # True if calls can cost money. The budget treats a provider that does not
    # declare this as billable (fail closed).
    billable: bool

    def generate(self, request: ProviderRequest) -> ProviderResponse: ...


@runtime_checkable
class Transcriber(Protocol):
    """Optional capability: speech-to-text. Same model, pricing, and budget as generate()."""

    def transcribe(self, request: TranscriptionRequest) -> ProviderResponse: ...


@runtime_checkable
class Synthesizer(Protocol):
    """Optional capability: text-to-speech with its own priced model."""

    speech_model: str

    def synthesize(self, request: SpeechRequest) -> SpeechResponse: ...
