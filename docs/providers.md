# Provider research (M1)

Facts read from Google's official docs on **2026-12-09**. The `ai.google.dev` URLs now redirect
to `aistudio.google.com/docs/...`. Re-check before relying on anything here: models and
prices change.

## Gemini (implemented: `providers/gemini.py`)

Model: **`gemini-3.5-flash-lite`**, the cheapest stable Flash-Lite model.

| Model | Status | Input $/1M | Output $/1M (incl. thinking) | Source |
|---|---|---|---|---|
| `gemini-3.5-flash-lite` | Stable | 0.30 | 2.50 | pricing page, verbatim |
| `gemini-3.6-flash` / `gemini-3.8-flash` | Stable | 0.75 (1.50 from 2027-01-01) | 3.75 (7.50 from 2027-01-01) | pricing page, verbatim |
| `gemini-3.1-flash-lite` | Stable | 0.25? | 1.50? | **unverified** (summary only) |

- Thinking tokens are billed as **output**. `gemini-3.5-flash-lite` thinks by default (minimal).
  The budget must cover them: the adapter has to set the lowest thinking level, and the
  reservation has to cover thinking as well as visible output.
- **Free tier:** available, but "Content used to improve our products". **Paid tier:** "Content
  **not** used to improve our products". FIDO sends memories and personal context, so the
  paid tier is recommended. At these rates the $10/month cap is far above expected use.
- API keys: env var `GEMINI_API_KEY` (or `GOOGLE_API_KEY`, which takes precedence in Google's SDKs).
  Since 2026-05-28 new keys are "auth keys", and unrestricted standard keys are rejected.
  Treat the key like a password and never commit it.
- REST: `POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`
  with header `x-goog-api-key`. Usage fields: `promptTokenCount`, `candidatesTokenCount`,
  `thoughtsTokenCount`, `totalTokenCount`.

## Using it

The owner started on the **free tier** (D23) and moved to the **paid tier** on 2026-12-10 (prepaid
$10 credit; run with `FIDO_GEMINI_TIER=paid`). On the paid tier Google does not use the content to
improve its products, and the budget's costs are real charges.

**Budget warnings (D38).** When spending reaches 80% and again 95% of the daily or monthly cap (or of
the daily call cap), FIDO says so once per period: printed as `[budget] ...` in the terminal and
spoken after the reply on the board ("Aviso: já usei 85% do orçamento de hoje ($0.43 de $0.50).").
The app-side caps still block calls at 100%; also set a limit in the Google console.

1. Create a key in Google AI Studio and restrict it to the Gemini API.
2. Store it in the macOS Keychain. This prompts for the key without echoing it or saving it to history:
   ```bash
   security add-generic-password -a "$USER" -s fido-gemini -w
   ```
3. Load it in every new terminal:
   ```bash
   echo 'export GEMINI_API_KEY="$(security find-generic-password -a "$USER" -s fido-gemini -w 2>/dev/null)"' >> ~/.zshrc
   ```
4. Check it without printing it: `[ -n "$GEMINI_API_KEY" ] && echo loaded`
5. Run FIDO online: `FIDO_PROVIDER=gemini uv run fido`
6. Optional live test (uses a little quota): `FIDO_LIVE_TESTS=1 uv run pytest -k live -s`

Settings: `FIDO_GEMINI_MODEL` (default `gemini-3.5-flash-lite`; any other model also needs an
entry in `config/pricing.json`, otherwise calls are refused), `FIDO_GEMINI_THINKING_LEVEL`
(`MINIMAL` default; set it to `off` to omit the field if the API rejects it), and `FIDO_GEMINI_TIER` (`free`/`paid`).

## Verified with live calls (2026-12-09, free tier)

- `test_live_gemini_round_trip` passed: the reply was "I am FIDO, your software companion and personal
  assistant.", with 474 input and 12 output tokens. Shadow cost ≈ $0.00017.
- `generationConfig.thinkingConfig.thinkingLevel` is accepted (`MINIMAL`, `LOW`). An invalid value
  returns HTTP 400 `INVALID_ARGUMENT`.
- `maxOutputTokens` was respected: `finishReason: MAX_TOKENS` at 16 output tokens with a cap of 20.
  With minimal thinking, `thoughtsTokenCount` was absent (the adapter treats that as 0).
- Response includes `modelVersion` and `usageMetadata.serviceTier` (`"standard"`).
- Errors are `{"error": {"code", "message", "status", "details"}}`. An unknown model returns HTTP 404
  `NOT_FOUND`. Still unobserved: invalid key and 429 rate limit (the adapter maps them to `auth` and `rate_limited`).

## Function calling (M1 step 3, verified live 2026-12-09)

- Request: `tools: [{functionDeclarations: [{name, description, parameters?}]}]`. No-argument tools
  omit `parameters`; others get a minimal schema (`type`, `properties`, `required`, `enum`, `items`,
  `description` only) because the REST reference lists a subset of OpenAPI keywords.
- Response: `functionCall {name, args, id?}` parts. The adapter echoes the model's parts **verbatim**
  (they may carry `thoughtSignature`), then sends `functionResponse {name, response, id?}` in a
  `role: "user"` turn (`Content.role` must be `user` or `model`). Failed tools send `{"error": ...}`.
- Live: "Use your local_time tool: what weekday and time is it?" → round 1 `local_time` (592/10
  tokens), round 2 answer (655/22 tokens), shadow cost ≈ $0.0005. Not yet observed: parallel calls
  and whether a missing signature is rejected.
- Google's function-calling guides now document the Interactions API; this adapter stays on
  `generateContent` (D30).

## Audio transcription (M3, verified live 2026-12-09)

- Same model and endpoint: `gemini-3.5-flash-lite:generateContent` with a text prompt part plus
  `inlineData {mimeType: "audio/wav", data: <base64>}`. The model page lists audio as an input; audio
  input costs the same $0.30 per 1M tokens and is free on the free tier
  (https://aistudio.google.com/docs/pricing and /docs/audio, retrieved 2026-12-09).
- The audio docs say 32 tokens per second (1 minute = 1,920 tokens), a 20 MB request limit, and that
  audio is downsampled to 16 kHz mono. FIDO records 16 kHz mono 16-bit WAV, at most 15 s (~480 KB).
- Live: a 2.31 s pt-BR phrase generated with `say` → "Oi, Fido! Que horas são agora?" (exact),
  121 input / 10 output tokens, shadow cost $0.000062.
- The Google docs now show audio and TTS examples only for the Interactions API; this adapter stays on
  `generateContent` (D30). Dedicated models exist (`gemini-3.5-transcribe`, $2.00 per 1M audio tokens)
  but are not needed for short push-to-talk clips.
- TTS options noted for later: `gemini-3.8-flash-lite-tts` ($6.00 per 1M audio output tokens through 2026,
  $12.00 from 2027), 24 kHz mono 16-bit output, "Portuguese" listed without a regional variant.

## Text-to-speech (Gemini TTS)

- In use (D33): `gemini-3.8-flash-tts`, voice Achird, opt-in with `FIDO_VOICE_TTS=gemini`; same
  `generateContent` endpoint with `responseModalities: ["AUDIO"]`. Verified live 2026-12-09.
- **Free-tier quota is small.** On 2026-12-10, after a day of board testing, every TTS call returned
  HTTP 429 ("exceeded your current quota"). FIDO then falls back to macOS `say`, on the Mac and for
  the board alike (less natural voice, no failure). Plan for the paid tier if the board talks a lot.
- **Speaking style (D35, `FIDO_VOICE_STYLE`, off by default).** Verified 2026-12-10 by transcribing
  the TTS audio back: a text prefix is **read aloud** ("Fale com alegria e energia, num tom caloroso.
  Que legal! ..."), in Portuguese and English, and `systemInstruction` is refused ("Developer
  instruction is not enabled for this model"). Keep it off. The current docs describe a
  `speech_metadata` style annotation and inline tags such as `<laugh>` for the newer Interactions
  API; adopting that is a separate change.

