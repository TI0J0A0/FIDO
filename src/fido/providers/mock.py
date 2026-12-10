"""Deterministic, offline mock provider.

THIS IS NOT AN LLM. It matches a few keywords and fills templates using the
structured context, so you can see context assembly working end to end without an
API key, network access, or cost. Every reply starts with "[mock]".
"""

from __future__ import annotations

import re

from fido.core.contracts import (
    Expression,
    ProviderRequest,
    ProviderResponse,
    ToolCall,
    TranscriptionRequest,
    Usage,
)

PREFIX = "[mock]"

_EXPRESSION_PT = {
    Expression.NEUTRAL: "neutro",
    Expression.HAPPY: "feliz",
    Expression.CURIOUS: "curioso",
    Expression.CALM: "calmo",
    Expression.TIRED: "cansado",
}

_GREETINGS = {"hi", "hello", "hey", "oi", "olá", "ola", "ei", "eai"}
_IDENTITY = (
    "who are you",
    "what are you",
    "quem é você",
    "quem e voce",
    "quem é vc",
    "o que é você",
    "o que e voce",
)
_TIME = ("what time", "que horas", "que dia", "what day", "hora é", "horas são")
_RECALL = ("remember", "memories", "memory", "lembra", "memórias", "memorias", "memória")
_HOW_ARE_YOU = (
    "how are you",
    "how do you feel",
    "como você está",
    "como voce esta",
    "como vc está",
    "tudo bem",
)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[\wáàâãéêíóôõúç]+", text.lower()))


class MockProvider:
    name = "mock"
    model = "mock-deterministic-1"
    billable = False

    def transcribe(self, request: TranscriptionRequest) -> ProviderResponse:
        """No speech recognition offline: a fixed, clearly simulated transcript."""
        text = "que horas são?" if request.language_hint == "pt-BR" else "what time is it?"
        return ProviderResponse(
            text=text,
            provider_name=self.name,
            simulated=True,
            usage=Usage(input_tokens=int(request.clip.seconds * 32), output_tokens=5),
        )

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        text = request.user_input.lower()
        pt = request.context.language == "pt-BR"
        ctx = request.context
        state = ctx.state
        offered = {t.name for t in request.tools}
        done = {r.name: r for rnd in request.tool_rounds for r in rnd.results}

        if any(p in text for p in _TIME) and ("local_time" in offered or "local_time" in done):
            # Deterministic tool use: ask once, then answer from the tool result.
            if "local_time" not in done:
                return ProviderResponse(
                    provider_name=self.name,
                    simulated=True,
                    tool_calls=(ToolCall(name="local_time", call_id="mock-1"),),
                    usage=Usage(input_tokens=len(request.user_input) // 4, output_tokens=5),
                )
            result = done["local_time"]
            if result.ok:
                when = f"{result.output.get('weekday')}, {result.output.get('local_time')}"
                reply = (
                    f"Pela ferramenta local_time: {when}."
                    if pt
                    else f"According to the local_time tool: {when}."
                )
            else:
                reply = (
                    "Tentei ver as horas, mas a ferramenta falhou."
                    if pt
                    else "I tried to check the time, but the tool failed."
                )
        elif any(p in text for p in _IDENTITY):
            reply = (
                f"Eu sou o {ctx.assistant_name}, um personagem de software e companheiro "
                "pessoal. Agora estou rodando num cérebro simulado (mock), não num modelo "
                "de linguagem de verdade, então minhas respostas são roteiros fixos."
                if pt
                else f"I'm {ctx.assistant_name}, a software companion character. Right now I'm "
                "running on a simulated mock brain, not a real language model, so my "
                "answers are scripted."
            )
        elif any(p in text for p in _RECALL):
            if ctx.memories:
                items = "; ".join(f"{m.key} = {m.value}" for m in ctx.memories)
                reply = (
                    f"Você me pediu explicitamente para lembrar: {items}."
                    if pt
                    else f"You explicitly asked me to remember: {items}."
                )
            else:
                reply = (
                    "Você ainda não me pediu para lembrar nada. Use /remember chave = valor."
                    if pt
                    else "You haven't asked me to remember anything yet. Use /remember key = value."
                )
        elif any(p in text for p in _HOW_ARE_YOU):
            if state.battery_percent is None:
                battery = "sem telemetria de bateria" if pt else "no battery telemetry"
            else:
                sim = (" (simulada)" if pt else " (simulated)") if state.battery_simulated else ""
                battery = f"{'bateria' if pt else 'battery'} {state.battery_percent}%{sim}"
            reply = (
                f"Humor simulado {state.mood:.0f}/100, energia {state.energy:.0f}/100, "
                f"curiosidade {state.curiosity:.0f}/100; {battery}. São números simulados, "
                "não sentimentos reais."
                if pt
                else f"Simulated mood {state.mood:.0f}/100, energy {state.energy:.0f}/100, "
                f"curiosity {state.curiosity:.0f}/100; {battery}. These are simulated "
                "numbers, not real feelings."
            )
        elif _words(text) & _GREETINGS:
            expr = state.expression
            reply = (
                f"Oi! Eu sou o {ctx.assistant_name}. Estou acordado e me sentindo "
                f"{_EXPRESSION_PT[expr]} (simulado)."
                if pt
                else f"Hi! I'm {ctx.assistant_name}. I'm awake and feeling "
                f"{expr.value} (simulated)."
            )
        else:
            snippet = request.user_input[:80] + ("…" if len(request.user_input) > 80 else "")
            reply = (
                f"Ouvi você dizer: “{snippet}”. Sou só um cérebro simulado por enquanto, "
                "então não consigo raciocinar sobre isso de verdade. Para um modelo real, use "
                "FIDO_PROVIDER=gemini."
                if pt
                else f"I heard you say: “{snippet}”. I'm only a mock brain for now, so I can't "
                "actually reason about that. For a real model, use FIDO_PROVIDER=gemini."
            )

        text = f"{PREFIX} {reply}"
        # Fake but deterministic usage (~4 chars/token) so accounting is exercised offline.
        prompt_chars = len(request.system_instructions) + len(request.user_input)
        prompt_chars += sum(len(m.content) for m in request.history)
        return ProviderResponse(
            text=text,
            provider_name=self.name,
            simulated=True,
            usage=Usage(input_tokens=prompt_chars // 4, output_tokens=len(text) // 4),
        )
