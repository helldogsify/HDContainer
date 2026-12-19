## HDContainer 1.22.0

### Voice input: faithful dictation
- The cleanup step now changes as little as possible: punctuation, filler words, abandoned false starts and obvious misrecognitions only. Your wording, word order, hedges ("I think", "maybe"), slang and every detail stay as spoken; garbled passages are no longer guessed into a new meaning, unfinished phrases are not completed.
- Spoken commands can ask to work something out inside the text ("calculate the total and put it in").

### Voice input: glossary
- Settings → Voice input → **Glossary**: one term per line, `term: how it gets misheard, …`.
- Speech recognition gets the terms as a hint; the text cleanup gets only the terms that may occur in the current dictation; listed mishearings are corrected before cleanup.
