## HDContainer 1.22.6

- Russian dictation now checks Groq transcripts for likely missing passages. An installed local Whisper model can recover a passage when the text on both sides matches. This uses the CPU only on suspicious recordings and can take tens of seconds.
- The local check uses no additional cloud requests. No model is downloaded automatically. The original transcript is kept alongside a repaired result when history is enabled.
- If the passage cannot be confirmed, the original transcript is kept with a warning. Spoken transformations and edits to selected text are unchanged.
