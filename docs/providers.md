# Provider research (M1)

Facts read from Google's official docs on **2026-12-09**. The `ai.google.dev` URLs now redirect
to `aistudio.google.com/docs/...`. Re-check before relying on anything here: models and
prices change.

## Candidate: Gemini (recommended for M1)

Proposed model: **`gemini-3.5-flash-lite`**, the cheapest stable Flash-Lite model.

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

## Still to verify before writing the adapter

- Exact `generationConfig.thinkingConfig` field and values for `gemini-3.5-flash-lite` on
  `generateContent`. Docs show `thinkingLevel` (`MINIMAL`...), and the thinking page documents the newer Interactions API.
- Whether `maxOutputTokens` includes thinking tokens on `generateContent`. It does on the Interactions API.
- Error format and HTTP status codes (invalid key, 429 quota).
- Plan: one real call with a throwaway prompt, run by the owner with their own key, to confirm these.
