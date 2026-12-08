# Dual IBM TTS / SAPI5

Version 0.4.4 fixes trailing speech chunks being stranded when NVDA's native 32-bit SAPI5 proxy reports completion during the stale-event guard. Early completion is now deferred for the same speech generation and replayed after the guard, preserving announcements such as "heading, level 4" while keeping the 80 ms post-CJK pause.

Version 0.4.3 adds a fixed 80 ms pause after each completed CJK speech chunk before the next chunk starts. Version 0.4.2 changes the CJK backend to prefer NVDA 2026's native 32-bit SAPI5 synth-host proxy instead of the custom PowerShell bridge. This gives CJK speech the same start, cancel, index, and done-speaking lifecycle as NVDA's built-in 32-bit SAPI5 driver. If the native proxy is unavailable, the compatibility bridge now runs explicitly in STA mode and pumps Windows messages while asynchronous SAPI speech is active.


Version 0.3.3 reduces the cross-synth handoff delay by another 30 ms and fixes number routing so the “Speak numbers with Latin / IBM TTS” setting is authoritative.

Use NVDA menu > Tools > Dual IBM TTS / SAPI5: Configure CJK voice... to choose the CJK SAPI5 voice, rate, pitch, volume, and number routing.


### Version 0.4.7
Latin chunks now wait for IBM TTS actual done-speaking/audio-idle notification after their private completion index before the 90 ms backend handoff. CJK chunks continue to use exact private completion indexes. This prevents CJK from starting while buffered IBM audio is still playing.

### Version 0.4.8
Both IBM/Latin and 32-bit SAPI5/CJK chunks now require their exact private completion marker followed by that backend's done-speaking notification before the routed queue advances. New speech interrupts only the currently active backend instead of purging both synths, and an interrupted replacement utterance gets a 90 ms settle window. The existing 90 ms Latin↔CJK handoff gaps are retained.

### Version 0.4.9
Replacement speech now waits behind a strict cancel/ownership barrier before either backend can start, preventing a new heading or Latin-only announcement from beginning while the previous backend is still draining. Both backends still require their private completion marker and done-speaking notification, but completion is additionally held until a conservative minimum audible-time window has elapsed; this specifically handles the native 32-bit SAPI proxy reporting marker + done only a few milliseconds after CJK submission. Latin↔CJK handoffs remain 90 ms, and same-backend routed tails get a small 30 ms gap.

## 0.5.2

- Heading navigation now speaks `heading level <n> <content>` with the actual heading content before surrounding browse-mode context.
- Backward/forward heading replacements can release a completed cancel barrier shortly after the cancelled backend reports done, reducing silent Shift+4 navigation.
- Added a 260 ms Latin-to-CJK author-name boundary gap for names such as `by michael_chen 陳暐民`.
- Retains the Latin-only fast path, punctuation pauses, and guarded mixed-language completion.

## 0.5.1

- Heading speech is normalized before routing so browse-mode headings speak as `heading 4 <content>` instead of leaving `heading` / `level 4` at the end of mixed-language content.
- Added explicit punctuation pauses: comma `,` / `，` = 1105 ms; colon `:` / `：` = 120 ms; period `.` / `。` = 130 ms.
