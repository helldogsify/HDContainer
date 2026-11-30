## HDContainer 1.19.1

**Dictation**
- Long dictations: a recording can now last up to **30 minutes** (was 5, and it stopped silently). In the last 30 seconds a caption counts down: "Recording stops in N s".
- Speech longer than 10 minutes is sent to recognition in pieces cut at pauses, so no word is split and the cloud size limit is never hit.
- When the text goes to the clipboard instead of a text field, a caption now says so: "Copied - paste with Ctrl+V", with the start of the text. It stays 8 seconds.
- A dictation longer than a minute is also kept as sound (`voice_last_long.wav` next to the dictation history, replaced by the next one), so a failed recognition never loses it.
- Clean-up keeps every point, name and number of the speech and no longer condenses long dictations; a garbled passage stays as heard instead of being guessed into a new meaning.
