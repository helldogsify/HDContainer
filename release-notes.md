## HDContainer 1.22.4

- Dictation can now keep the recognized text if cleanup returns a refusal, an answer, or a substantially different message. This check runs locally.
- During ordinary dictation, glossary terms are checked again after cleanup so the editor cannot silently undo a listed correction.
- With history enabled, the latest full audio is saved as `voice_last.wav` alongside the existing long recording. Clearing dictation history removes both audio files.
