ChatGPT Composer Repair 0.2.30 - unified upload test build

This update uses the 0.2.19 caret and editing code. A single upload watcher reads
the current Send button through Windows UI Automation, as in the Composer Send
probe. It watches screenshot pastes, long text converted by ChatGPT into an
attachment, and files chosen in ChatGPT's Windows file dialog. It does not use
file extensions to classify uploads. It does not require AutoHotkey.

The watcher distinguishes an enabled Send button from a new attachment. A
normal inline paste or canceled file picker should not announce completion. A
very fast attachment can announce "Upload complete" without first announcing
"Uploading". One file or a batch added together gets one completion cue.

It does not move focus, inspect clipboard contents, or submit the message.
Native ChatGPT and NVDA notifications from outside this add-on are unaffected.

On Windows, open the .nvda-addon file to install it in NVDA and restart NVDA.
There is no separate script to run. Keep 0.2.19 as a rollback if needed.

Suggested Windows checks in an empty ChatGPT composer:
1. Choose the ZIP and wait without sending. Listen for one "Upload complete".
2. Paste long text that ChatGPT converts to an attachment. Expect the same cue.
3. Check a screenshot paste and a log file. Expect the same cue.
4. Paste a short inline message and cancel a picker. Expect no upload cue.

This build was tested with replayed Send timings and mocked accessibility
controls. The end-to-end speech check on Windows is still needed.

License: GNU General Public License version 2 or later. See LICENSE.txt.
