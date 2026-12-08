CJK QuickReview 1.9.9 - IME caret fix
12 October 2026

INSTALL

Open CJK_QuickReview-1.9.9.nvda-addon, accept the NVDA add-on update, and
restart NVDA when prompted. It updates the existing CJK_QuickReview add-on.

If the file is saved under D:\Accton\Downloads, run this in PowerShell:

Start-Process -FilePath 'D:\Accton\Downloads\CJK_QuickReview-1.9.9.nvda-addon'

The source archive also contains the installable .nvda-addon. The source
directory retains the original CJK_QuickReview/globalPlugins layout.

WHAT CHANGED

1. Chromium edit controls, including the Teams message editor shown in the
   supplied log, now use NVDA's native caret-bookmark polling. A pending caret
   event alone no longer declares that the caret moved. This addresses stale,
   repeated, skipped, and blank character announcements after IME commit.
   Chrome and Edge IA2 edit controls also receive this overlay. NVDA's existing
   caret movement timeout and interruption behavior continue to apply.

2. IME Backspace feedback uses the active reading/composition string and its
   current selection offsets. It identifies the character to the left of the
   caret, including after a caret-only move. It no longer assumes that the
   last character of the entire composition was deleted.

3. U+3000 IME boundary padding and its offsets are normalized together. Real
   ASCII spaces remain intact. Unknown offsets and selection deletion use
   NVDA's ordinary feedback.

4. reportNewText callbacks queue their work onto NVDA's main event queue.
   Field equality, character-description lookup, state processing, and speech
   no longer run in the IME/RPC callback thread. Physical-key snapshots read
   only NVDA's cached Python IME text/offset fields.

5. New input cancels superseded composition review speech. Focus changes and
   add-on reload also invalidate delayed review. Duplicate raw/expanded
   Backspace echoes within the same short transaction are suppressed.

6. The previous fallback that shortened the composition cache without a real
   IME update was removed. Feedback never edits NVDA's actual composition
   string, caret, or selection. The add-on does not send an extra navigation
   key or change the application's caret.

EVIDENCE AND LIMITS

The supplied NVDA 2026.2 log loads CJK_QuickReview 1.9.8 and identifies the
Teams editor as NVDAObjects.IAccessible.chromium.Editor. At 13:51:36.579 and
13:51:36.767, consecutive Left presses announce the same character. At
13:51:54.218, Left after End announces blank. Those moves report "Caret move
detected using event" before speech. A premature Chromium event is a likely
cause; the log does not include the actual pre/post caret bookmarks, so it
cannot establish the application's physical caret location.

34 automated regression tests pass in the portable test environment. The
caret tests execute NVDA's actual _hasCaretMoved method from the bundled
upstream source against a delayed provider. The composition tests execute
NVDA's actual compositionUpdate method and load the complete fixed add-on.
Speech, Windows accessibility objects, and the NVDA runtime are simulated.
Live Windows, Microsoft IME, Teams, braille-display, and other-add-on testing
has not been performed in this environment.

LOCAL CHECK

In Teams, type a CJK phrase and commit it with Enter. Use Left/Right and
Home/End; verify that each announcement matches the current caret character.
While a phrase is still composing, move to its middle and press Backspace;
verify that the character immediately left of the IME caret is announced.
Check the reading string, the start/end boundaries, and a move to another
edit field. Normal typing and candidate selection should continue to work.

TESTS

Extract the source archive and run:

python -m unittest discover -s tests -v

No NVDA/Windows installation or third-party Python package is required to
run these portable regression checks. They are not a substitute for the
local check above.

SOURCE AND LICENSE

Based on the supplied CJK_QuickReview 1.9.8 source. The upstream project is
https://github.com/m11chen/CJK_QuickReview

The two test fixtures are unmodified NV Access source retrieved on
12 October 2026 from:
https://raw.githubusercontent.com/nvaccess/nvda/master/source/editableText.py
https://raw.githubusercontent.com/nvaccess/nvda/master/source/NVDAObjects/inputComposition.py

Fixture hashes and package verification results are in verification.txt.
The original GNU General Public License is preserved in
CJK_QuickReview/COPYING.txt. Tests and modifications use that license.

VERSION CHECK

NVDA's log should contain:
CJK QuickReview IME caret repair loaded build=1.9.9-caret-position

In Chromium editors, normal arrow movement should now log "Caret move
detected using bookmarks" when the reported position changes, rather than
accepting a pending caret event alone.
