## HDContainer 1.20.1

**Fixes**
- The program could freeze for good (dictation, hotkeys and the tray stopped responding) when Python's memory cleanup ran in a background thread at the wrong moment. Images are now always released on the interface thread.
- Desktop boxes: a file change in a box folder right after start could be missed.
