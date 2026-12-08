"""FIDO Core orchestrator: the agent loop and the facade the CLI talks to.

One user turn, step by step (see `handle_user_input`):

  1. validate input (policy)
  2. snapshot state (personality preview, no writes)
  3. retrieve bounded context: approved memories + recent messages
  4. assemble request: trusted instructions + untrusted context
  5. call the provider (it cannot touch state or storage)
  6. validate the provider output; on failure return a safe fallback
  7. persist messages + apply `conversation.completed` in ONE transaction
  8. return a typed TurnResult with visual-state hints

There are no tools and no autonomous loop in M0: exactly one provider call per turn.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from fido.config import FidoConfig
from fido.core.clock import Clock, SystemClock
from fido.core.contracts import (
    ContextBundle,
    Expression,
    Frozen,
    Language,
    MemoryItem,
    OperationalState,
    ProviderRequest,
    ProviderResponse,
    Role,
    StateSummary,
    TurnResult,
)
from fido.core.events import Event, EventSource, EventType, new_event
from fido.core.identity import Identity, load_identity
from fido.core.personality import (
    CoreState,
    PersonalityEngine,
    PersonalityRules,
    ProcessOutcome,
    VisualState,
    derive_visual_state,
)
from fido.core.prompting import build_system_instructions
from fido.memory.repository import EventRecord, MemoryRecord, SQLiteRepository, StorageError
from fido.observability import log_event
from fido.policy.rules import PolicyViolation, validate_memory, validate_user_input
from fido.providers import build_provider
from fido.providers.base import TextProvider

LANGUAGE_MEMORY_KEYS = ("preferred_language", "language")
_PT_MARKERS = {
    "oi",
    "olá",
    "ola",
    "você",
    "voce",
    "vc",
    "obrigado",
    "obrigada",
    "tudo",
    "bem",
    "quem",
    "não",
    "nao",
    "lembra",
    "bom",
    "dia",
    "boa",
    "noite",
    "tarde",
    "está",
    "esta",
    "estou",
    "sou",
    "ei",
    "que",
    "como",
    "isso",
    "fala",
}


class InvalidProviderOutput(Exception):
    pass


class CoreSnapshot(Frozen):
    identity_name: str
    identity_version: str
    provider_name: str
    rule_version: str
    session_id: str
    state: CoreState
    visual: VisualState


def resolve_language(memories: list[MemoryRecord], text: str, default: Language) -> Language:
    """Explicit owner preference wins; otherwise a tiny keyword heuristic; else default."""
    for m in memories:
        if m.key in LANGUAGE_MEMORY_KEYS:
            value = m.value.strip().lower()
            if value in {"pt-br", "pt", "portuguese", "português", "portugues"}:
                return "pt-BR"
            if value in {"en-us", "en", "english", "inglês", "ingles"}:
                return "en-US"
    words = set(re.findall(r"[\wáàâãéêíóôõúç]+", text.lower()))
    return "pt-BR" if words & _PT_MARKERS else default


class FidoCore:
    def __init__(
        self,
        *,
        config: FidoConfig,
        identity: Identity,
        repository: SQLiteRepository,
        provider: TextProvider,
        clock: Clock,
        rules: PersonalityRules | None = None,
    ) -> None:
        self.config = config
        self.identity = identity
        self.repo = repository
        self.provider = provider
        self.clock = clock
        self.timezone = ZoneInfo(config.timezone)
        self.engine = PersonalityEngine(repository, clock, identity.baseline, rules)
        self.engine.ensure_initialized()
        self._system_instructions = build_system_instructions(identity)
        self.session_id = repository.start_session(provider.name, clock.now())
        log_event("session.started", session_id=self.session_id, provider=provider.name)

    @classmethod
    def create(
        cls,
        config: FidoConfig,
        *,
        provider: TextProvider | None = None,
        clock: Clock | None = None,
    ) -> FidoCore:
        """Wire up real components. Tests inject a FixedClock and test-double providers."""
        identity = load_identity(config.identity_path)
        repo = SQLiteRepository.open(config.db_path)
        try:
            return cls(
                config=config,
                identity=identity,
                repository=repo,
                provider=provider or build_provider(config.provider),
                clock=clock or SystemClock(),
            )
        except BaseException:
            repo.close()
            raise

    def close(self) -> None:
        try:
            self.repo.end_session(self.session_id, self.clock.now())
            log_event("session.ended", session_id=self.session_id)
        finally:
            self.repo.close()

    # ------------------------------------------------------------------ the agent loop

    def handle_user_input(self, raw_text: str) -> TurnResult:
        request_id = uuid4().hex
        started = time.perf_counter()
        default_lang = self.identity.languages.default

        # 1. validate input
        try:
            text = validate_user_input(raw_text)
        except PolicyViolation as exc:
            return self._failure(request_id, default_lang, exc.code, exc.message)

        # 2-3. snapshot state and retrieve bounded context
        now = self.clock.now()
        try:
            state = self.engine.preview()
            memories = self.repo.list_memories(limit=self.config.memory_context_limit)
            history = self.repo.recent_messages(self.session_id, self.config.history_limit)
        except StorageError as exc:
            log_event("turn.failed", request_id=request_id, error="storage_error")
            return self._failure(request_id, default_lang, "storage_error", _storage_msg(exc))

        language = resolve_language(memories, text, default_lang)
        visual = derive_visual_state(state, self.engine.rules)

        # 4. assemble request (instructions and untrusted context stay separate)
        request = ProviderRequest(
            request_id=request_id,
            system_instructions=self._system_instructions,
            context=ContextBundle(
                assistant_name=self.identity.name,
                language=language,
                local_time=now.astimezone(self.timezone).isoformat(timespec="minutes"),
                state=self._summary(state, visual),
                memories=tuple(MemoryItem(id=m.id, key=m.key, value=m.value) for m in memories),
            ),
            history=tuple(history),
            user_input=text,
            timeout_seconds=self.config.provider_timeout_seconds,
            max_output_chars=self.config.max_output_chars,
        )

        # 5-6. call provider and validate its output
        try:
            response = self._validate_response(self.provider.generate(request), request)
        except Exception as exc:  # provider boundary: never let a provider crash FIDO
            code = (
                "invalid_provider_output"
                if isinstance(exc, InvalidProviderOutput | ValidationError)
                else "provider_error"
            )
            log_event(
                "turn.failed",
                request_id=request_id,
                error=code,
                error_type=type(exc).__name__,
                provider=self.provider.name,
            )
            message = (
                f"[fallback] My brain (provider '{self.provider.name}') did not produce a valid "
                "answer, so I won't guess. Nothing from this turn was saved."
                if language == "en-US"
                else f"[fallback] Meu cérebro (provedor '{self.provider.name}') não produziu uma "
                "resposta válida, então não vou chutar. Nada deste turno foi salvo."
            )
            return self._failure(request_id, language, code, message)

        # 7. persist atomically: both messages + the event, or nothing at all
        try:
            with self.repo.transaction():
                self.repo.add_message(self.session_id, Role.USER, text, now, simulated=False)
                self.repo.add_message(
                    self.session_id,
                    Role.ASSISTANT,
                    response.text,
                    now,
                    simulated=response.simulated,
                )
                outcome = self.engine.process(
                    new_event(
                        EventType.CONVERSATION_COMPLETED,
                        EventSource.SYSTEM,
                        now,
                        {"session_id": self.session_id},
                    )
                )
                self.repo.prune_messages(self.config.max_stored_messages)
        except StorageError as exc:
            log_event("turn.failed", request_id=request_id, error="storage_error")
            return self._failure(request_id, language, "storage_error", _storage_msg(exc))

        # 8. typed result
        visual = derive_visual_state(outcome.state, self.engine.rules)
        log_event(
            "turn.completed",
            request_id=request_id,
            provider=response.provider_name,
            simulated=response.simulated,
            latency_ms=round((time.perf_counter() - started) * 1000),
            reply_chars=len(response.text),
            memories_in_context=len(memories),
        )
        return TurnResult(
            request_id=request_id,
            session_id=self.session_id,
            ok=True,
            reply=response.text,
            language=language,
            expression=visual.expression,
            operational_state=visual.operational_state,
            simulated=response.simulated,
        )

    def _validate_response(self, response: object, request: ProviderRequest) -> ProviderResponse:
        if not isinstance(response, ProviderResponse):
            raise InvalidProviderOutput(f"expected ProviderResponse, got {type(response).__name__}")
        if not response.text.strip():
            raise InvalidProviderOutput("empty reply")
        if len(response.text) > request.max_output_chars:
            raise InvalidProviderOutput("reply exceeds max_output_chars")
        return response

    def _failure(self, request_id: str, language: Language, code: str, message: str) -> TurnResult:
        try:
            visual = derive_visual_state(self.engine.preview(), self.engine.rules)
            expression, op = visual.expression, visual.operational_state
        except StorageError:
            expression, op = Expression.NEUTRAL, OperationalState.IDLE
        return TurnResult(
            request_id=request_id,
            session_id=self.session_id,
            ok=False,
            reply=message,
            language=language,
            expression=expression,
            operational_state=op,
            simulated=False,
            error_code=code,
        )

    @staticmethod
    def _summary(state: CoreState, visual: VisualState) -> StateSummary:
        return StateSummary(
            mood=round(state.values.mood, 1),
            energy=round(state.values.energy, 1),
            curiosity=round(state.values.curiosity, 1),
            familiarity=round(state.values.familiarity, 1),
            expression=visual.expression,
            operational_state=visual.operational_state,
            battery_percent=state.telemetry.battery_percent,
            battery_simulated=state.telemetry.simulated,
        )

    # ------------------------------------------------------------------ owner actions

    def remember(self, key: str, value: str) -> tuple[MemoryRecord, str | None]:
        """Explicit owner request to save/edit a memory. Raises PolicyViolation."""
        key, value = validate_memory(key, value)
        record, previous = self.repo.remember(key, value, self.clock.now())
        log_event("memory.saved", memory_id=record.id, edited=previous is not None)
        return record, previous

    def list_memories(self) -> list[MemoryRecord]:
        return self.repo.list_memories()

    def forget(self, memory_id: str) -> MemoryRecord | None:
        record = self.repo.forget(memory_id.strip())
        if record:
            log_event("memory.forgotten", memory_id=record.id)
        return record

    def submit_event(self, event: Event) -> ProcessOutcome:
        outcome = self.engine.process(event)
        log_event(
            "event.processed",
            event_id=event.event_id,
            type=event.type.value,
            source=event.source.value,
            applied=outcome.applied,
        )
        return outcome

    def _simulated(self, event_type: EventType, payload: dict | None = None) -> ProcessOutcome:
        return self.submit_event(
            new_event(event_type, EventSource.SIMULATION, self.clock.now(), payload)
        )

    def simulate_battery(self, level_percent: int | None) -> ProcessOutcome:
        return self._simulated(EventType.DEVICE_BATTERY_UPDATED, {"level_percent": level_percent})

    def simulate_charging(self, on: bool) -> ProcessOutcome:
        return self._simulated(
            EventType.DEVICE_CHARGING_STARTED if on else EventType.DEVICE_CHARGING_STOPPED
        )

    def simulate_idle(self) -> ProcessOutcome:
        return self._simulated(EventType.DEVICE_IDLE)

    def simulate_discovery(self, topic: str) -> ProcessOutcome:
        return self._simulated(
            EventType.INTEREST_DISCOVERY,
            {"topic": topic, "provenance": "owner simulation via CLI (unverified)"},
        )

    # ------------------------------------------------------------------ inspection

    def snapshot(self) -> CoreSnapshot:
        state = self.engine.preview()
        return CoreSnapshot(
            identity_name=self.identity.name,
            identity_version=self.identity.identity_version,
            provider_name=self.provider.name,
            rule_version=self.engine.rules.rule_version,
            session_id=self.session_id,
            state=state,
            visual=derive_visual_state(state, self.engine.rules),
        )

    def recent_events(self, limit: int = 10) -> list[EventRecord]:
        return self.repo.recent_events(limit)

    def local_time(self, value: datetime) -> str:
        return value.astimezone(self.timezone).strftime("%Y-%m-%d %H:%M")


def _storage_msg(exc: StorageError) -> str:
    return f"[error] I couldn't read or save my memory database, so nothing was stored. ({exc})"
