ChatGPT Composer Repair 0.2.10
2026-12-07

What this update adds

The existing add-on now watches the ChatGPT Send button after a keyboard
paste. The same check is used for a pasted screenshot and a large block of
text that ChatGPT processes before it can be sent.

- Say "Uploading" once when Send is unavailable and a paste-processing cycle
  is detected.
- Say "Upload complete" once when Send becomes available after that cycle.
- Keep focus and the caret in the message field. You press Enter to send.
- An ordinary paste that is ready immediately does not create a fake upload
  announcement.

The original add-on identity is unchanged: chatGPTComposerRepair. Install
this package as an update to the existing add-on.

How to use

Paste in a recognized ChatGPT message field using Ctrl+V, Shift+Insert, or
Ctrl+Shift+V. Each shortcut is forwarded to the browser once, with its normal
browser meaning. A shortcut that the browser does not accept as an attachment
paste will not be converted into a different action by this add-on.

Keep focus in the message field while waiting. The watch stops when focus
leaves the field or the active application/conversation changes. Escape
cancels the watch. The add-on does not activate Send, move focus, read clipboard
contents, or inspect the pasted prompt text.

The monitor needs a readable Send button and evidence that processing started.
An idle empty field, a missing button, an ambiguous result, and an inaccessible
provider are not evidence that an upload has completed. When ChatGPT exposes
an upload-error status or its Stop button, the watch stops without announcing
completion.

"Upload complete" is the requested spoken phrase for the composer becoming
ready to send after processing. This add-on checks browser accessibility
information; it does not independently verify a server-side file upload.

Installation

1. Open chatGPTComposerRepair-0.2.10.nvda-addon.
2. Accept the update to ChatGPT Composer Repair in NVDA's installer.
3. Restart NVDA when prompted.

The source ZIP also contains the installable add-on and install.ps1. Extract
the entire ZIP before running install.ps1. The script checks the add-on's
SHA256, unblocks that package, and opens the standard NVDA installer. It does
not require administrator privileges or change PowerShell execution policy.

Live check on your PC

1. Focus the ChatGPT message field in Edge or its installed web-app window.
2. Paste a screenshot that takes time to process. Expect "Uploading", then
   "Upload complete" once Send becomes available.
3. Repeat with a large text paste that takes time to process.
4. Paste a short ordinary line: an immediately ready paste should stay quiet.
5. Verify the existing Left/Right, Home/End, Up/Down, selection, and Backspace
   behavior still feels normal.

Compatibility and limits

The manifest retains the supplied add-on's NVDA 2026.1 minimum and 2026.2
compatibility declaration. This update has not been run in a live Windows,
Edge, or NVDA session here. It has been checked with simulated UIA and IA2
providers; the validation report describes those checks precisely.

Detection uses the existing ChatGPT composer recognition and English Send,
processing, and attachment-control labels. It starts on the supported
keyboard paste shortcuts, not drag-and-drop or the file picker. If the site
exposes different labels or a different accessibility layout, the monitor
may remain silent. The check looks for processing to begin within two seconds
of the paste and watches a detected cycle for up to two minutes. After either
limit, it stops quietly without claiming completion. A bounded accessibility
scan runs only near the composer;
it does not scan the conversation history. Slow or incomplete scans fail
quietly instead of claiming completion.

Existing editor behavior

The 0.2.7 caret-repair functions remain in the add-on: native navigation keys,
character and line reporting, line-boundary feedback, selection, and deletion.
The paste monitor adds status speech alongside those functions. Diagnostic
logging contains operational metadata, not clipboard contents or prompt text.

Source and tests

The source ZIP contains the add-on source, installable package, installation
launcher, tests, validation report, change notes, build script, and the original
0.2.7 README for historical context. Test counts in the historical README refer
to that earlier release; those original tests were not present in the supplied
archive and are not claimed as validation of this update.

Run the supplied tests from the extracted source directory:
python -m unittest discover -s tests -v

The existing GPL-2.0-or-later license is included.
