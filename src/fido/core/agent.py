"""FIDO Core orchestrator: the agent loop and the facade the CLI talks to.

One user turn, step by step (see `handle_user_input`):

  1. validate input (policy)
  2. snapshot state (personality preview, no writes)
  3. retrieve bounded context: approved memories + recent messages
  4. assemble request: trusted instructions + untrusted context
  5. budget gate: estimate cost, refuse or RESERVE it (committed before any call)
  6. call the provider (it cannot touch state or storage)
  7. validate the provider output; on failure return a safe fallback
  8. persist messages + apply `conversation.completed` + settle usage in ONE transaction
  9. return a typed TurnResult with visual-state hints

Exactly one provider call per turn (no tool loop yet).
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from fido.config import FidoConfig
from fido.core.character import Tone, speaking_style, tone_for
from fido.core.clock import Clock, SystemClock
from fido.core.commands import CommandMatch, DeviceCommand
from fido.core.contracts import (
    NO_SPEECH,
    AudioClip,
    ChatMessage,
    ContextBundle,
    Expression,
    Frozen,
    InterestItem,
    Language,
    MemoryItem,
    OperationalState,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    Role,
    SpeechRequest,
    SpeechResponse,
    SpeechResult,
    StateSummary,
    ToolRound,
    TranscriptionRequest,
    TranscriptResult,
    TurnResult,
    transcription_prompt,
)
from fido.core.events import Event, EventSource, EventType, InterestPayload, new_event
from fido.core.identity import Identity, load_identity
from fido.core.interests import (
    Interest,
    InterestRules,
    conversation_topics,
    normalize_topic,
)
from fido.core.personality import (
    CoreState,
    PersonalityEngine,
    PersonalityRules,
    PersonalityValues,
    ProcessOutcome,
    VisualState,
    derive_visual_state,
)
from fido.core.prompting import build_system_instructions, render_context, with_tone
from fido.core.tools import ToolContext, ToolRegistry, default_registry
from fido.memory.export import ExportScope, export_header, write_export
from fido.memory.repository import (
    EventRecord,
    MemoryRecord,
    MemoryRevision,
    SQLiteRepository,
    StorageError,
    UsageRecord,
)
from fido.memory.retrieval import ScoredMemory, select_memories
from fido.observability import log_event
from fido.policy.budget import (
    BudgetLimits,
    Decision,
    PricingTable,
    Spend,
    budget_alerts,
    decide,
    estimate_input_tokens,
    format_usd,
    load_pricing,
    usd_to_micro,
)
from fido.policy.rules import PolicyViolation, validate_memory, validate_user_input
from fido.providers import build_provider
from fido.providers.base import Synthesizer, TextProvider, Transcriber

LANGUAGE_MEMORY_KEYS = ("preferred_language", "language")
MAX_TOOL_CALLS_PER_ROUND = 4
AUDIO_TOKENS_PER_SECOND = 32
SPOKEN_TURN_RULE = (
    "\nThis turn arrived by voice and your reply will be spoken aloud: answer in one or two short "
    "sentences (about 30 words), no lists, no markdown, no emoji."
)
# FIDO starts a conversation himself (D39): a pet on the head or waking up, at most every
# `topic_min_minutes`. Trusted instructions; the stored "user" message is only a marker.
TOPIC_RULE = (
    "\n\nThis turn has no message from the owner: they just {cue}. Start the conversation "
    "yourself in one or two short spoken sentences, ending with a question. Choose ONE: a "
    "surprising, true fact connected to one of the owner's interests; or a caring follow-up on "
    "something the owner told you before (memories or recent history) if it is still relevant. "
    "{extra}Do not repeat a topic from the recent history. No lists, no emoji."
)
TOPIC_CUES = {
    "pet": ("petted you on the head", ""),
    "wake": ("woke you up", "Open with a short greeting that fits the local time. "),
}
TOPIC_MARKERS = {"pet": "(carinho na cabeça do FIDO)", "wake": "(o dono acordou o FIDO)"}
TOPIC_QUIET_HOURS = (23, 7)  # no spontaneous talk after a pet at night (waking still greets)
TTS_TOKENS_PER_SECOND = 25  # observed live: 79 tokens for 3.13 s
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


class UsageSummary(Frozen):
    today_micro: int
    month_micro: int
    calls_today: int
    limits: BudgetLimits
    recent: tuple[UsageRecord, ...]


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
        pricing: PricingTable | None = None,
        tools: ToolRegistry | None = None,
    ) -> None:
        self.config = config
        self.identity = identity
        self.repo = repository
        self.provider = provider
        self.clock = clock
        self.timezone = ZoneInfo(config.timezone)
        self.pricing = pricing if pricing is not None else load_pricing(config.pricing_path)
        self.limits = BudgetLimits(
            per_request_micro=usd_to_micro(config.budget_per_request_usd),
            daily_micro=usd_to_micro(config.budget_daily_usd),
            monthly_micro=usd_to_micro(config.budget_monthly_usd),
            max_calls_per_day=config.budget_max_calls_per_day,
        )
        self.engine = PersonalityEngine(repository, clock, identity.baseline, rules)
        self.interest_rules = InterestRules()
        self._voice_turns = 0
        self._budget_warned: set[tuple[str, str, float]] = set()
        self._last_topic_at: datetime | None = None
        self.tools = tools if tools is not None else default_registry()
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
                provider=provider or build_provider(config),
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
            self.tools.close()
            self.repo.close()

    # ------------------------------------------------------------------ the agent loop

    # ------------------------------------------------------------------ voice (M3)

    @property
    def voice_turns_used(self) -> int:
        return self._voice_turns

    def transcribe(self, clip: AudioClip) -> TranscriptResult:
        """Speech -> text through the same budget gate as any provider call.

        The audio lives only in memory and is dropped after this call. Nothing is saved:
        the transcript becomes a normal user message only if the caller sends it.
        """
        request_id = uuid4().hex
        now = self.clock.now()
        try:
            language = resolve_language(
                self.repo.list_memories(), "", self.identity.languages.default
            )
        except StorageError as exc:
            return TranscriptResult(
                ok=False, language="en-US", error_code="storage_error", message=_storage_msg(exc)
            )

        def fail(code: str, en: str, pt: str) -> TranscriptResult:
            log_event("voice.failed", request_id=request_id, error=code)
            return TranscriptResult(
                ok=False,
                language=language,
                error_code=code,
                message=pt if language == "pt-BR" else en,
            )

        if not isinstance(self.provider, Transcriber):
            return fail(
                "voice_unsupported",
                f"Provider '{self.provider.name}' can't transcribe audio.",
                f"O provedor '{self.provider.name}' não transcreve áudio.",
            )
        if clip.seconds > self.config.voice_max_seconds:
            return fail(
                "voice_too_long",
                f"Recording longer than {self.config.voice_max_seconds} s; not sent.",
                f"Gravação maior que {self.config.voice_max_seconds} s; não enviei.",
            )
        if self._voice_turns >= self.config.voice_max_turns_per_session:
            return fail(
                "voice_session_limit",
                f"Voice limit for this session reached ({self.config.voice_max_turns_per_session}"
                " turns). Type instead, or restart FIDO.",
                f"Limite de voz desta sessão atingido ({self.config.voice_max_turns_per_session}"
                " turnos). Digite, ou reinicie o FIDO.",
            )

        request = TranscriptionRequest(request_id=request_id, clip=clip, language_hint=language)
        # Audio input is billed at 32 tokens per second (docs/providers.md) plus the prompt.
        prompt_tokens = len(transcription_prompt("Brazilian Portuguese")) // 2 + 20
        input_tokens = math.ceil(clip.seconds * AUDIO_TOKENS_PER_SECOND) + prompt_tokens
        try:
            decision, usage_id = self._reserve_tokens(
                request_id, input_tokens, request.max_output_tokens, now
            )
        except StorageError as exc:
            return fail("storage_error", _storage_msg(exc), _storage_msg(exc))
        if usage_id is None or decision.estimate is None:
            return fail(
                decision.code or "budget_refused",
                f"[budget] Audio not sent: {decision.reason}. Check /usage.",
                f"[budget] Áudio não enviado: {decision.reason}. Veja /usage.",
            )
        self._voice_turns += 1
        try:
            response = self.provider.transcribe(request)
            if not isinstance(response, ProviderResponse):
                raise InvalidProviderOutput("transcribe() must return a ProviderResponse")
        except Exception as exc:  # provider boundary
            self._settle_failed_call(usage_id, decision)
            detail = f" ({exc.code})" if isinstance(exc, ProviderError) else ""
            return fail(
                "transcription_failed",
                f"I couldn't transcribe that{detail}. Nothing was sent.",
                f"Não consegui transcrever{detail}. Nada foi enviado.",
            )
        cost, basis = self._actual_cost(response, decision)
        try:
            self.repo.finalize_usage(
                usage_id,
                status="completed",
                input_tokens=response.usage.input_tokens if response.usage else None,
                output_tokens=response.usage.output_tokens if response.usage else None,
                cost_micro_usd=cost,
                cost_basis=basis,
                now=now,
            )
        except StorageError:
            log_event("usage.settle_failed", usage_id=usage_id)
        text = " ".join(response.text.split()).strip().strip('"').strip()
        log_event(
            "voice.transcribed",
            request_id=request_id,
            seconds=round(clip.seconds, 1),
            chars=len(text),
            cost_micro_usd=cost,
        )  # never the transcript itself: logs hold metadata only
        if not text or NO_SPEECH in text.lower():
            return fail(
                "no_speech",
                "I didn't catch any speech.",
                "Não captei nenhuma fala.",
            )
        return TranscriptResult(
            ok=True, text=text[:4000], language=language, simulated=response.simulated
        )

    def synthesize(self, text: str, language: Language) -> SpeechResult:
        """FIDO's reply -> speech, through the budget gate with the provider's TTS model."""
        request_id = uuid4().hex
        now = self.clock.now()
        if not isinstance(self.provider, Synthesizer):
            return SpeechResult(ok=False, error_code="tts_unsupported")
        text = text.strip()[:2000]
        if not text:
            return SpeechResult(ok=False, error_code="tts_empty")
        model = self.provider.speech_model
        style = self._speaking_style(language)
        # ~13 spoken characters per second, 25 audio tokens per second; reserve 50% extra.
        est_seconds = len(text) / 13
        output_tokens = math.ceil(est_seconds * TTS_TOKENS_PER_SECOND * 1.5) + 50
        input_tokens = (len(text) + len(style or "")) // 2 + 20
        try:
            decision, usage_id = self._reserve_tokens(
                request_id, input_tokens, output_tokens, now, model=model
            )
        except StorageError as exc:
            return SpeechResult(ok=False, error_code="storage_error", message=_storage_msg(exc))
        if usage_id is None or decision.estimate is None:
            return SpeechResult(
                ok=False, error_code=decision.code or "budget_refused", message=decision.reason
            )
        try:
            audio = self.provider.synthesize(
                SpeechRequest(request_id=request_id, text=text, language=language, style=style)
            )
            if not isinstance(audio, SpeechResponse):
                raise InvalidProviderOutput("synthesize() must return a SpeechResponse")
        except Exception as exc:  # provider boundary
            self._settle_failed_call(usage_id, decision)
            code = exc.code if isinstance(exc, ProviderError) else type(exc).__name__
            log_event("tts.failed", request_id=request_id, error=code)
            return SpeechResult(ok=False, error_code="tts_failed", message=str(code))
        cost, basis = self._actual_cost(audio, decision, model=model)
        try:
            self.repo.finalize_usage(
                usage_id,
                status="completed",
                input_tokens=audio.usage.input_tokens if audio.usage else None,
                output_tokens=audio.usage.output_tokens if audio.usage else None,
                cost_micro_usd=cost,
                cost_basis=basis,
                now=now,
            )
        except StorageError:
            log_event("usage.settle_failed", usage_id=usage_id)
        log_event(
            "tts.done", request_id=request_id, seconds=round(audio.seconds, 1), cost_micro_usd=cost
        )
        return SpeechResult(ok=True, audio=audio)

    def _tone(self, values: PersonalityValues, operational_state: OperationalState) -> Tone | None:
        if self.identity.character is None:
            return None
        return tone_for(self.identity.character, values, operational_state)

    def current_tone(self) -> Tone | None:
        """Tone FIDO would use right now (for /state and the voice)."""
        state = self.engine.preview()
        visual = derive_visual_state(state, self.engine.rules)
        return self._tone(state.values, visual.operational_state)

    def _speaking_style(self, language: Language) -> str | None:
        if not self.config.voice_style:
            return None
        try:
            tone = self.current_tone()
        except StorageError:
            return None
        return speaking_style(tone.label, language) if tone else None

    def apply_command(self, match: CommandMatch) -> VisualState:
        """Run a device voice command (D36). Sleep/wake change the Core's resting state; volume is
        the board's business, so the Core only logs it. No model call, no stored message."""
        if match.command is DeviceCommand.SLEEP:
            self.submit_event(
                new_event(EventType.DEVICE_IDLE, EventSource.DEVICE, self.clock.now())
            )
        elif match.command is DeviceCommand.WAKE:
            self.submit_event(
                new_event(EventType.DEVICE_WOKE, EventSource.DEVICE, self.clock.now())
            )
        log_event("command.applied", command=str(match.command))
        return derive_visual_state(self.engine.preview(), self.engine.rules)

    def start_topic(self, reason: str) -> TurnResult | None:
        """FIDO speaks first (D39), after a pet ("pet") or on waking ("wake"). None when it is not
        the moment: too soon since the last one, resting, or a pet during quiet hours."""
        if reason not in TOPIC_CUES:
            return None
        now = self.clock.now()
        gap = timedelta(minutes=self.config.topic_min_minutes)
        if self._last_topic_at is not None and now - self._last_topic_at < gap:
            return None
        hour = now.astimezone(self.timezone).hour
        start, end = TOPIC_QUIET_HOURS
        if reason == "pet" and (hour >= start or hour < end):
            return None
        if reason == "pet" and self.engine.preview().resting:
            return None
        self._last_topic_at = now
        cue, extra = TOPIC_CUES[reason]
        result = self._turn(
            TOPIC_MARKERS[reason],
            spoken=True,
            extra_rule=TOPIC_RULE.format(cue=cue, extra=extra),
            use_tools=False,
            learn=False,
        )
        log_event("topic.started", reason=reason, ok=result.ok)
        return result

    def handle_user_input(self, raw_text: str, *, spoken: bool = False) -> TurnResult:
        """One conversation turn. `spoken=True` when the input came by voice and the reply will be
        spoken: the model is asked for a short, list-free answer (less to synthesize and send)."""
        return self._turn(raw_text, spoken=spoken)

    def _turn(
        self,
        raw_text: str,
        *,
        spoken: bool = False,
        extra_rule: str = "",
        use_tools: bool = True,
        learn: bool = True,
    ) -> TurnResult:
        request_id = uuid4().hex
        started = time.perf_counter()
        default_lang = self.identity.languages.default

        # 1. validate input
        try:
            text = validate_user_input(raw_text)
        except PolicyViolation as exc:
            return self._failure(request_id, default_lang, exc.code, exc.message)

        # 2-3. snapshot state and retrieve bounded, relevance-ranked context
        now = self.clock.now()
        try:
            state = self.engine.preview()
            all_memories = self.repo.list_memories()
            history = self.repo.recent_messages(self.session_id, self.config.history_limit)
            interests = self.active_interests(now)
        except StorageError as exc:
            log_event("turn.failed", request_id=request_id, error="storage_error")
            return self._failure(request_id, default_lang, "storage_error", _storage_msg(exc))
        memories = [s.memory for s in self._select_memories(all_memories, text, history)]

        language = resolve_language(all_memories, text, default_lang)
        visual = derive_visual_state(state, self.engine.rules)

        # 4. assemble request (instructions and untrusted context stay separate)
        request = ProviderRequest(
            request_id=request_id,
            system_instructions=with_tone(
                self._system_instructions, self._tone(state.values, visual.operational_state)
            )
            + (SPOKEN_TURN_RULE if spoken else "")
            + extra_rule,
            context=ContextBundle(
                assistant_name=self.identity.name,
                language=language,
                local_time=now.astimezone(self.timezone).isoformat(timespec="minutes"),
                state=self._summary(state, visual),
                memories=tuple(MemoryItem(id=m.id, key=m.key, value=m.value) for m in memories),
                interests=tuple(
                    InterestItem(topic=i.topic, weight=round(i.weight, 2)) for i in interests
                ),
            ),
            history=tuple(history),
            user_input=text,
            timeout_seconds=self.config.provider_timeout_seconds,
            max_output_chars=self.config.max_output_chars,
            max_output_tokens=self.config.max_output_tokens,
        )

        # 5-7. bounded tool loop. Every round is one provider call that passes the
        # budget gate on its own. The last round offers no tools, forcing a text answer.
        rounds: list[ToolRound] = []
        tools_used: list[str] = []
        max_rounds = self.config.max_tool_rounds if use_tools else 0
        declarations = self.tools.declarations()
        for round_no in range(max_rounds + 1):
            offer_tools = round_no < max_rounds
            attempt = request.model_copy(
                update={
                    "tools": declarations if offer_tools else (),
                    "tool_rounds": tuple(rounds),
                }
            )
            outcome_or_failure = self._call_provider(attempt, now, language)
            if isinstance(outcome_or_failure, TurnResult):
                return outcome_or_failure
            response = outcome_or_failure
            if not (response.tool_calls and offer_tools):
                break
            calls = response.tool_calls[:MAX_TOOL_CALLS_PER_ROUND]
            ctx = self._tool_context(now)
            results = tuple(self.tools.execute(call, ctx) for call in calls)
            rounds.append(ToolRound(calls=calls, results=results, model_parts=response.model_parts))
            tools_used.extend(c.name for c in calls)
            log_event(
                "tools.round",
                request_id=request_id,
                round=round_no + 1,
                tools=[c.name for c in calls],
                ok=[r.ok for r in results],
            )
        if not response.text.strip():
            return self._provider_failure(
                request_id, language, InvalidProviderOutput("no text after tool rounds")
            )

        # 8. persist atomically: messages + event + learning, or nothing at all
        # (usage was settled per round: money spent stays spent even if this fails)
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
                if learn and self.config.interest_learning:
                    self._learn_from_message(text, now)
        except StorageError as exc:
            log_event("turn.failed", request_id=request_id, error="storage_error")
            return self._failure(request_id, language, "storage_error", _storage_msg(exc))

        # 9. typed result
        visual = derive_visual_state(outcome.state, self.engine.rules)
        log_event(
            "turn.completed",
            request_id=request_id,
            provider=response.provider_name,
            simulated=response.simulated,
            latency_ms=round((time.perf_counter() - started) * 1000),
            reply_chars=len(response.text),
            memories_in_context=len(memories),
            memories_total=len(all_memories),
            tool_rounds=len(rounds),
            finish_reason=response.finish_reason,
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
            source_refs=tuple(dict.fromkeys(f"tool:{name}" for name in tools_used)),
        )

    # ------------------------------------------------------------------ provider calls

    def _call_provider(
        self, request: ProviderRequest, now: datetime, language: Language
    ) -> ProviderResponse | TurnResult:
        """One budgeted provider call: reserve, call, validate, settle.

        Returns the response, or a failed TurnResult (budget refusal or fallback).
        """
        try:
            decision, usage_id = self._reserve_budget(request, now)
        except StorageError as exc:
            log_event("turn.failed", request_id=request.request_id, error="storage_error")
            return self._failure(request.request_id, language, "storage_error", _storage_msg(exc))
        if usage_id is None or decision.estimate is None:
            code = decision.code or "budget_refused"
            log_event("turn.refused", request_id=request.request_id, error=code)
            message = (
                f"[budget] I didn't call my brain: {decision.reason}. Nothing was spent "
                "or saved. Check /usage."
                if language == "en-US"
                else f"[budget] Não chamei meu cérebro: {decision.reason}. Nada foi gasto "
                "nem salvo. Veja /usage."
            )
            return self._failure(request.request_id, language, code, message)

        try:
            response = self._validate_response(self.provider.generate(request), request)
        except Exception as exc:  # provider boundary: never let a provider crash FIDO
            self._settle_failed_call(usage_id, decision)
            return self._provider_failure(request.request_id, language, exc)

        cost, basis = self._actual_cost(response, decision)
        try:
            self.repo.finalize_usage(
                usage_id,
                status="completed",
                input_tokens=response.usage.input_tokens if response.usage else None,
                output_tokens=response.usage.output_tokens if response.usage else None,
                cost_micro_usd=cost,
                cost_basis=basis,
                now=now,
            )
        except StorageError:
            log_event("usage.settle_failed", usage_id=usage_id)  # stays reserved: still counted
        log_event(
            "provider.called",
            request_id=request.request_id,
            provider=response.provider_name,
            cost_micro_usd=cost,
            cost_basis=basis,
            tool_calls=len(response.tool_calls),
        )
        return response

    def _provider_failure(self, request_id: str, language: Language, exc: Exception) -> TurnResult:
        detail = ""
        if isinstance(exc, InvalidProviderOutput | ValidationError):
            code = "invalid_provider_output"
        elif isinstance(exc, ProviderError):
            code = "provider_error" if exc.code == "provider_error" else f"provider_{exc.code}"
            detail = f" ({exc.code}: {str(exc)[:200]})"
        else:
            code = "provider_error"
        log_event(
            "turn.failed",
            request_id=request_id,
            error=code,
            error_type=type(exc).__name__,
            provider=self.provider.name,
        )
        message = (
            f"[fallback] My brain (provider '{self.provider.name}') did not produce a valid "
            f"answer{detail}, so I won't guess. Nothing from this turn was saved."
            if language == "en-US"
            else f"[fallback] Meu cérebro (provedor '{self.provider.name}') não produziu uma "
            f"resposta válida{detail}, então não vou chutar. Nada deste turno foi salvo."
        )
        return self._failure(request_id, language, code, message)

    def _tool_context(self, now: datetime) -> ToolContext:
        def local_time() -> dict[str, Any]:
            local = now.astimezone(self.timezone)
            return {
                "local_time": local.isoformat(timespec="minutes"),
                "weekday": local.strftime("%A"),
                "timezone": self.config.timezone,
            }

        def fido_state() -> dict[str, Any]:
            snap = self.snapshot()
            v, t = snap.state.values, snap.state.telemetry
            return {
                "simulated_values": {
                    "mood": round(v.mood, 1),
                    "energy": round(v.energy, 1),
                    "curiosity": round(v.curiosity, 1),
                    "familiarity": round(v.familiarity, 1),
                },
                "operational_state": snap.visual.operational_state.value,
                "expression": snap.visual.expression.value,
                "battery_percent": t.battery_percent,
                "battery_simulated": t.simulated,
                "charging": t.charging,
                "top_interests": [i.topic for i in self.active_interests(now)],
                "note": "simulated values are rule-driven numbers, not feelings",
            }

        return ToolContext(local_time=local_time, fido_state=fido_state)

    # ------------------------------------------------------------------ budget helpers

    @property
    def _provider_model(self) -> str:
        return str(getattr(self.provider, "model", self.provider.name))

    @property
    def _provider_billable(self) -> bool:
        # Undeclared means billable: forgetting the flag must not mean "free".
        return bool(getattr(self.provider, "billable", True))

    def _period_starts(self, now: datetime) -> tuple[datetime, datetime]:
        """Start of the owner's local day and local month (budgets follow local time)."""
        local = now.astimezone(self.timezone)
        day = datetime.combine(local.date(), dtime.min, tzinfo=self.timezone)
        return day, day.replace(day=1)

    def budget_notice(self, language: Language) -> str | None:
        """A one-time warning when spending crosses 80% or 95% of a cap (D38), else None.
        Each (period, threshold) is announced once per local day/month, per process."""
        now = self.clock.now()
        local = now.astimezone(self.timezone)
        keys = {"day": local.date().isoformat(), "month": local.strftime("%Y-%m")}
        keys["calls"] = keys["day"]
        fresh = []
        for alert in budget_alerts(self.current_spend(now), self.limits):
            key = (alert.period, keys[alert.period], alert.threshold)
            if key not in self._budget_warned:
                self._budget_warned.add(key)
                fresh.append(alert)
        if not fresh:
            return None
        alert = max(fresh, key=lambda a: (a.threshold, a.period == "month"))
        log_event("budget.alert", period=alert.period, threshold=alert.threshold)
        pct = min(100, round(100 * alert.used / alert.cap))
        if alert.period == "calls":
            used, cap = str(alert.used), str(alert.cap)
            what = {"pt-BR": "das chamadas de hoje", "en-US": "of today's calls"}[language]
        else:
            used, cap = format_usd(alert.used), format_usd(alert.cap)
            what = {
                "day": {"pt-BR": "do orçamento de hoje", "en-US": "of today's budget"},
                "month": {"pt-BR": "do orçamento do mês", "en-US": "of this month's budget"},
            }[alert.period][language]
        if language == "pt-BR":
            return f"Aviso: já usei {pct}% {what} ({used} de {cap})."
        return f"Heads-up: I've used {pct}% {what} ({used} of {cap})."

    def current_spend(self, now: datetime | None = None) -> Spend:
        day_start, month_start = self._period_starts(now or self.clock.now())
        today, calls = self.repo.usage_totals(day_start)
        month, _ = self.repo.usage_totals(month_start)
        return Spend(today_micro=today, month_micro=month, calls_today=calls)

    def _reserve_budget(
        self, request: ProviderRequest, now: datetime
    ) -> tuple[Decision, str | None]:
        """Decide and, if allowed, durably reserve. Check and insert share one transaction."""
        input_tokens = estimate_input_tokens(request, len(render_context(request.context)))
        return self._reserve_tokens(
            request.request_id, input_tokens, request.max_output_tokens, now
        )

    def _reserve_tokens(
        self,
        request_id: str,
        input_tokens: int,
        output_tokens: int,
        now: datetime,
        model: str | None = None,
    ) -> tuple[Decision, str | None]:
        """`model` overrides the provider's text model (e.g. its text-to-speech model)."""
        model = model or self._provider_model
        with self.repo.transaction():
            decision = decide(
                provider=self.provider.name,
                model=model,
                billable=self._provider_billable,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                pricing=self.pricing,
                limits=self.limits,
                spend=self.current_spend(now),
            )
            if not decision.allowed or decision.estimate is None:
                return decision, None
            usage_id = self.repo.reserve_usage(
                request_id=request_id,
                session_id=self.session_id,
                provider=self.provider.name,
                model=model,
                billable=self._provider_billable,
                est_input_tokens=decision.estimate.input_tokens,
                reserved_output_tokens=decision.estimate.output_tokens,
                reserved_micro_usd=decision.estimate.cost_micro,
                pricing_ref=decision.estimate.pricing_ref,
                now=now,
            )
        return decision, usage_id

    def _actual_cost(
        self,
        response: ProviderResponse | SpeechResponse,
        decision: Decision,
        model: str | None = None,
    ) -> tuple[int, Literal["reported_usage", "reservation"]]:
        """Cost from reported usage when complete; otherwise keep the full reservation."""
        assert decision.estimate is not None
        usage = response.usage
        complete = (
            usage is not None and usage.input_tokens is not None and usage.output_tokens is not None
        )
        if not self._provider_billable:
            return 0, "reported_usage" if complete else "reservation"
        entry = self.pricing.lookup(self.provider.name, model or self._provider_model)
        if complete and entry is not None:
            assert usage is not None and usage.input_tokens is not None
            assert usage.output_tokens is not None
            return entry.cost_micro(usage.input_tokens, usage.output_tokens), "reported_usage"
        return decision.estimate.cost_micro, "reservation"

    def _settle_failed_call(self, usage_id: str, decision: Decision) -> None:
        """A failed call may still have been billed (e.g. a timeout after the request was
        sent), so it keeps its full reservation. Errors here must not hide the original
        provider failure; an unsettled row keeps counting as reserved anyway."""
        assert decision.estimate is not None
        try:
            self.repo.finalize_usage(
                usage_id,
                status="failed",
                input_tokens=None,
                output_tokens=None,
                cost_micro_usd=decision.estimate.cost_micro,
                cost_basis="reservation",
                now=self.clock.now(),
            )
        except StorageError:
            log_event("usage.settle_failed", usage_id=usage_id)

    def usage_summary(self, limit: int = 5) -> UsageSummary:
        spend = self.current_spend()
        return UsageSummary(
            today_micro=spend.today_micro,
            month_micro=spend.month_micro,
            calls_today=spend.calls_today,
            limits=self.limits,
            recent=tuple(self.repo.recent_usage(limit)),
        )

    def _validate_response(self, response: object, request: ProviderRequest) -> ProviderResponse:
        if not isinstance(response, ProviderResponse):
            raise InvalidProviderOutput(f"expected ProviderResponse, got {type(response).__name__}")
        if not response.text.strip() and not response.tool_calls:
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

    def _select_memories(
        self, memories: list[MemoryRecord], text: str, history: list[ChatMessage]
    ) -> list[ScoredMemory]:
        owner_lines = [m.content for m in history if m.role == Role.USER]
        return select_memories(memories, text, owner_lines, limit=self.config.memory_context_limit)

    def explain_context(self, text: str) -> tuple[list[ScoredMemory], int]:
        """Which memories a message like `text` would send, and why (for /context)."""
        memories = self.repo.list_memories()
        history = self.repo.recent_messages(self.session_id, self.config.history_limit)
        return self._select_memories(memories, text, history), len(memories)

    def forget(self, memory_id: str) -> MemoryRecord | None:
        record = self.repo.forget(memory_id.strip())
        if record:
            log_event("memory.forgotten", memory_id=record.id)
        return record

    def submit_event(self, event: Event) -> ProcessOutcome:
        with self.repo.transaction():  # personality change + interest bump: all or nothing
            outcome = self.engine.process(event)
            if outcome.applied and event.type == EventType.INTEREST_DISCOVERY:
                payload = event.typed_payload()
                assert isinstance(payload, InterestPayload)
                self.repo.bump_interest(
                    normalize_topic(payload.topic),
                    increment=self.interest_rules.discovery_increment,
                    now=self.clock.now(),
                    rules=self.interest_rules,
                    provenance=f"discovery: {payload.provenance}",
                    discovery=True,
                )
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

    # ------------------------------------------------------------------ interests

    def _learn_from_message(self, text: str, now: datetime) -> None:
        for topic in sorted(conversation_topics(text, self.interest_rules)):
            self.repo.bump_interest(
                topic,
                increment=self.interest_rules.conversation_increment,
                now=now,
                rules=self.interest_rules,
                provenance="recurring word in owner's messages",
                session_id=self.session_id,
            )
        self.repo.prune_interests(now, self.interest_rules)

    def interests(self) -> list[Interest]:
        return self.repo.list_interests(self.clock.now(), self.interest_rules)

    def active_interests(self, now: datetime | None = None) -> list[Interest]:
        """Promoted interests that go into the model's context, strongest first."""
        items = self.repo.list_interests(now or self.clock.now(), self.interest_rules)
        promoted = [i for i in items if i.is_interest(self.interest_rules)]
        return promoted[: self.interest_rules.context_limit]

    def forget_interest(self, topic: str) -> bool:
        removed = self.repo.forget_interest(normalize_topic(topic))
        if removed:
            log_event("interest.forgotten")
        return removed

    def reset_interests(self) -> int:
        count = self.repo.reset_interests()
        log_event("interests.reset", count=count)
        return count

    # ------------------------------------------------------------------ inspection

    def memory_history(self, memory_id: str) -> tuple[MemoryRecord | None, list[MemoryRevision]]:
        memory_id = memory_id.strip()
        return self.repo.get_memory(memory_id), self.repo.memory_history(memory_id)

    def export(self, scope: ExportScope = "basic") -> tuple[Path, dict[str, int]]:
        """Write an owner-only JSON export. Returns (path, counts of what it contains)."""
        now = self.clock.now()
        memories = self.repo.list_memories()
        spend = self.current_spend(now)
        data: dict[str, Any] = export_header(scope, now)
        data["identity"] = {
            "name": self.identity.name,
            "identity_version": self.identity.identity_version,
        }
        data["memories"] = [
            {
                **m.model_dump(mode="json"),
                "history": [
                    r.model_dump(mode="json", exclude={"id", "memory_id"})
                    for r in self.repo.memory_history(m.id)
                ],
            }
            for m in memories
        ]
        data["state"] = self.engine.preview().model_dump(mode="json")
        data["interests"] = [i.model_dump(mode="json") for i in self.interests()]
        data["usage"] = {
            "today_micro_usd": spend.today_micro,
            "month_micro_usd": spend.month_micro,
            "calls_today": spend.calls_today,
        }
        counts = {"memories": len(memories), "interests": len(data["interests"])}
        if scope == "full":
            data["messages"] = self.repo.all_messages()
            events = self.repo.recent_events(max(1, self.repo.count_events()))
            data["events"] = [
                {
                    **e.event.model_dump(mode="json"),
                    "processed_at": e.processed_at.isoformat(),
                    "reason": e.reason,
                    "rule_version": e.rule_version,
                }
                for e in reversed(events)
            ]
            counts |= {"messages": len(data["messages"]), "events": len(data["events"])}
        path = write_export(data, self.config.export_dir, now)
        log_event("data.exported", scope=scope, **counts)
        return path, counts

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
