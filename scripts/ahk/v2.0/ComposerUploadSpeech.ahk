#Requires AutoHotkey v2.0
#SingleInstance Force
#HotIfTimeout 160

; Use the app's normal Ctrl+V. In known ChatGPT windows, capture the editor
; before passing it through so the inline count can be confirmed afterward.
; The native picker needs no hotkey and other windows' pastes pass through.
if (A_Args.Length && A_Args[1] = "--self-test")
    RunSelfTest()

try {
    watch := UploadWatcher()
    watch.Start()
} catch as err {
    MsgBox(err.Message, "ChatGPT upload speech r7 could not start")
    ExitApp(1)
}

^!F7::watch.TestSpeech()
^!F9::watch.Report()
^!+F9::ExitApp()

#HotIf WinActive("ahk_group ComposerUploadHosts")
$^v::watch.Paste()
#HotIf watch.CanCancel()
~Escape::watch.Cancel()
#HotIf

class UploadWatcher {
    __New() {
        this.active := 0
        this.picker := 0
        this.uiaClient := 0
        this.voice := NvdaVoice()
        this.lastReport := "Watching normal pastes and the ChatGPT file picker."
        this.timerCallback := ObjBindMethod(this, "Tick")
    }

    Start() {
        for exe in ["msedge.exe", "chrome.exe", "chatgpt.exe", "msedgewebview2.exe"]
            GroupAdd("ComposerUploadHosts", "ahk_exe " exe)
        A_IconTip := "ChatGPT upload speech r7"
        SetTimer(this.timerCallback, 45)
    }

    Paste() {
        hwnd := WinActive("ahk_group ComposerUploadHosts")
        if !hwnd
            return
        if (this.active && this.active.hwnd = hwnd && this.active.cues.started) {
            if WinActive("ahk_id " hwnd)
                SendEvent "^v" ; Keep the ongoing upload's existing cues.
            return
        }

        ; The hotkey condition only tests the active window group. Take both
        ; snapshots here, before replaying Ctrl+V once into the same window.
        pending := UploadAttempt(hwnd, false, A_TickCount)
        pending.captureMode := "composer unavailable before Ctrl+V"
        reason := ""
        try {
            ui := this.GetUiaClient()
            context := ui.GetContext(hwnd, false, &reason)
            if context {
                pending.captureMode := "before Ctrl+V"
                pending.context := context
                pending.beforeDocument := context.document
                pending.attachmentRoot := ui.AttachmentRoot(context)
                if pending.attachmentRoot {
                    try pending.baseline := ui.AttachmentCount(pending.attachmentRoot)
                }
            }
        } catch {
            pending.beforeIssue := "The before-paste accessibility read was incomplete."
        }

        if (reason != "different website") {
            ; Clipboard formats can be checked without reading the clipboard text.
            ; If the composer appears late, plain text still needs positive evidence.
            try {
                pending.cues.plainCandidate := this.IsPlainClipboard()
                if (pending.cues.plainCandidate && pending.context) {
                    sequence := DllCall("User32\GetClipboardSequenceNumber", "UInt")
                    raw := A_Clipboard
                    if (sequence != DllCall("User32\GetClipboardSequenceNumber", "UInt"))
                        pending.clipStatus := "changed during capture"
                    else if (StrLen(raw) > 262144)
                        pending.clipStatus := "too long for inline comparison"
                    else {
                        pending.expectedText := NormalizePastedText(raw)
                        pending.clipSequence := sequence
                        pending.clipCaptured := pending.expectedText != ""
                        try pending.beforeEditor := ui.ReadEditorText(pending.context.editor)
                        if pending.beforeEditor
                            pending.editorMethod := pending.beforeEditor.method
                    }
                }
            }
            if (pending.clipSequence && pending.clipSequence != DllCall("User32\GetClipboardSequenceNumber", "UInt")) {
                pending.expectedText := ""
                pending.beforeEditor := 0
                pending.clipCaptured := false
                pending.editorMethod := ""
                pending.clipStatus := "changed before Ctrl+V"
            }
        }

        if !WinActive("ahk_id " hwnd)
            return ; Do not forward a paste into a different window.
        if (reason != "different website") {
            pending.startedAt := A_TickCount
            this.active := pending
        } else
            this.active := 0
        SendEvent "^v" ; The $ hook prevents this from re-entering Paste.
    }

    IsPlainClipboard() {
        if !DllCall("User32\IsClipboardFormatAvailable", "UInt", 13, "Int") ; CF_UNICODETEXT
            return false
        static png := DllCall("User32\RegisterClipboardFormatW", "WStr", "PNG", "UInt")
        for format in [2, 8, 15, 17, png] {
            if format && DllCall("User32\IsClipboardFormatAvailable", "UInt", format, "Int")
                return false
        }
        return true
    }

    Tick() {
        foreground := WinExist("A")
        this.TrackPicker(foreground)
        pending := this.active
        if !pending
            return
        if (foreground != pending.hwnd) {
            this.Finish(pending, "Left the original ChatGPT window.")
            return
        }
        elapsed := A_TickCount - pending.startedAt
        if (pending.cues.Expired(elapsed) || (!pending.context && elapsed >= 2500)) {
            this.Finish(pending, "No further upload activity was observed.")
            return
        }

        try {
            ui := this.GetUiaClient()
            if !pending.context {
                pending.context := ui.GetContext(pending.hwnd, pending.fileMode)
                if !pending.context
                    return ; UIA may briefly lag as the file dialog closes.
                if (pending.beforeDocument && pending.context.document
                    && !ui.SameElement(pending.beforeDocument, pending.context.document)) {
                    this.Finish(pending, "The file picker did not return to the original ChatGPT document.")
                    return
                }
            }
            if !ui.StillInContext(pending.context) {
                this.Finish(pending, "Left the original ChatGPT composer.")
                return
            }
            state := ui.ReadSend(pending.context)
            newFile := false
            inlineCount := 0
            if (!pending.cues.started && IsInteger(pending.baseline) && pending.attachmentRoot) {
                ; A newly added attachment takes precedence, even if it is already ready.
                ; An unavailable attachment probe must not suppress a valid editor snapshot.
                try {
                    root := ui.AttachmentRoot(pending.context)
                    if (root && ui.SameElement(pending.attachmentRoot, root)) {
                        pending.lastAttachmentCount := ui.AttachmentCount(root)
                        newFile := pending.lastAttachmentCount > pending.baseline
                    }
                }
            }
            if (!newFile && !pending.fileMode && pending.beforeEditor && pending.expectedText != ""
                && !pending.cues.started && ui.FocusedInEditor(pending.context)) {
                try {
                    after := ui.ReadEditorText(pending.context.editor, pending.beforeEditor.method)
                    if after {
                        inlineCount := InlinePasteCount(pending.beforeEditor.text, after.text, pending.expectedText)
                        pending.maxInlineCount := Max(pending.maxInlineCount, inlineCount)
                    }
                }
            }
            if (this.active != pending || !WinActive("ahk_id " pending.hwnd))
                return
            ; Timestamp after querying UIA so a slow read cannot masquerade as a prior sample.
            sampledAt := A_TickCount - pending.startedAt
            if (state != pending.lastState) {
                pending.lastState := state
                if (pending.changes.Length < 12)
                    pending.changes.Push(sampledAt " ms: " state)
            }
            cue := pending.cues.Observe(state, sampledAt, newFile, inlineCount)
            if pending.cues.started {
                pending.expectedText := ""
                pending.beforeEditor := 0
            }
            if (cue != "") {
                try {
                    this.voice.Speak(cue)
                    pending.spoken.Push(cue)
                } catch as err {
                    pending.speechError := err.Message
                }
            }
            if pending.cues.finished
                this.Finish(pending)
        } catch as err {
            if (this.active = pending) {
                ; The initial accessibility context may not be ready yet.
                if (pending.cues.started || pending.context)
                    this.Finish(pending, "UI Automation did not finish reading the original composer.")
                else
                    pending.uiaError := err.Message
            }
        }
    }

    TrackPicker(foreground) {
        if this.picker {
            picker := this.picker
            if (foreground = picker.dialog || WinExist("ahk_id " picker.dialog))
                return
            if (foreground = picker.owner) {
                upload := UploadAttempt(picker.owner, true, A_TickCount)
                upload.baseline := picker.baseline
                upload.beforeDocument := picker.document
                upload.attachmentRoot := picker.document
                this.active := upload
                this.picker := 0
            } else if !WinExist("ahk_id " picker.owner) {
                this.picker := 0
            } else if !picker.closedAt {
                picker.closedAt := A_TickCount
            } else if (A_TickCount - picker.closedAt > 1500) {
                this.picker := 0
            }
            return
        }

        ; Inspect the native window only when foreground changes, not the UIA tree.
        if (foreground = this.lastForeground)
            return
        this.lastForeground := foreground
        owner := this.PickerOwner(foreground)
        if !owner
            return
        picker := {dialog: foreground, owner: owner, baseline: "", document: 0, closedAt: 0}
        this.picker := picker
        try {
            ; Optional evidence for a small file whose busy state passes between samples.
            ; Read the underlying window without activating it or inspecting filenames.
            ui := this.GetUiaClient()
            doc := ui.PickerDocument(owner)
            if (doc && this.picker = picker && WinActive("ahk_id " foreground)) {
                count := ui.AttachmentCount(doc)
                if (this.picker = picker && WinActive("ahk_id " foreground)) {
                    picker.baseline := count
                    picker.document := doc
                }
            }
        }
    }

    PickerOwner(hwnd) {
        if !hwnd
            return 0
        try {
            if (WinGetClass("ahk_id " hwnd) != "#32770")
                return 0
            ; Same native dialog/owner check as the successful r3 probe.
            ; A dialog by itself never counts as an upload.
            Loop 8 {
                hwnd := DllCall("User32\GetWindow", "Ptr", hwnd, "UInt", 4, "Ptr") ; GW_OWNER
                if !hwnd
                    break
                if (WinExist("ahk_id " hwnd " ahk_group ComposerUploadHosts")
                    && WinGetClass("ahk_id " hwnd) != "#32770")
                    return hwnd
            }
        }
        return 0
    }

    GetUiaClient() {
        if !this.uiaClient
            this.uiaClient := UploadUIA()
        return this.uiaClient
    }

    CanCancel() {
        foreground := WinExist("A")
        return (this.active && foreground = this.active.hwnd)
            || (this.picker && foreground = this.picker.dialog)
    }

    Cancel() {
        foreground := WinExist("A")
        if (this.picker && foreground = this.picker.dialog)
            this.picker := 0
        if (this.active && foreground = this.active.hwnd)
            this.Finish(this.active, "Canceled with Escape.")
    }

    Finish(attempt, note := "") {
        if (this.active != attempt)
            return
        this.active := 0
        mode := attempt.fileMode ? "File picker" : "Paste"
        this.lastReport := mode ". NVDA accepted " attempt.spoken.Length " cue(s)."
        if !attempt.fileMode {
            origin := attempt.context ? attempt.context.evidence : "no composer found"
            editor := attempt.editorMethod != "" ? attempt.editorMethod : "not captured"
            clip := attempt.clipCaptured ? "captured" : (attempt.clipStatus != "" ? attempt.clipStatus : "not captured")
            this.lastReport .= "`nCapture: " attempt.captureMode " (" origin ")."
            this.lastReport .= "`nPlain clipboard text: " clip ". Editor before paste: " editor "."
            if attempt.maxInlineCount
                this.lastReport .= "`nVerified inline characters: " attempt.maxInlineCount "."
        }
        if IsInteger(attempt.baseline) {
            lastCount := IsInteger(attempt.lastAttachmentCount) ? attempt.lastAttachmentCount : "not read"
            this.lastReport .= "`nAttachments: " attempt.baseline " before, " lastCount " after."
        } else
            this.lastReport .= "`nAttachment baseline: not captured."
        for phrase in attempt.spoken
            this.lastReport .= "`n" phrase
        for change in attempt.changes
            this.lastReport .= "`n" change
        if attempt.beforeIssue
            this.lastReport .= "`n" attempt.beforeIssue
        if attempt.speechError
            this.lastReport .= "`n" attempt.speechError
        if attempt.uiaError && !attempt.context
            this.lastReport .= "`n" attempt.uiaError
        if note
            this.lastReport .= "`n" note
    }

    TestSpeech() {
        try {
            this.voice.Check()
            this.voice.Speak("Upload speech ready")
        } catch as err {
            MsgBox(err.Message, "ChatGPT upload speech")
        }
    }

    Report() {
        if (this.active || this.picker) {
            try this.voice.Speak("Upload watcher active.")
            return
        }
        MsgBox(this.lastReport, "ChatGPT upload speech r7")
    }

    lastForeground := 0
}

class UploadAttempt {
    __New(hwnd, fileMode, startedAt) {
        this.hwnd := hwnd
        this.fileMode := fileMode
        this.startedAt := startedAt
        this.cues := UploadCueState(fileMode)
        this.context := 0
        this.baseline := ""
        this.lastAttachmentCount := ""
        this.attachmentRoot := 0
        this.beforeDocument := 0
        this.beforeEditor := 0
        this.editorMethod := ""
        this.captureMode := ""
        this.clipCaptured := false
        this.clipStatus := ""
        this.beforeIssue := ""
        this.maxInlineCount := 0
        this.expectedText := ""
        this.clipSequence := 0
        this.spoken := []
        this.lastState := ""
        this.changes := []
        this.speechError := ""
        this.uiaError := ""
    }
}

class UploadCueState {
    __New(fileMode) {
        this.picker := fileMode
        this.disabledAt := -1
        this.started := false
        this.finished := false
        this.plainCandidate := false
        this.inlineAt := -1
    }

    ; The UIA attachment may appear a few seconds after a large plain-text paste.
    Expired(elapsed) => elapsed >= (this.started ? 120000 : (this.plainCandidate ? 8000 : 2500))

    Observe(state, elapsed, newFile := false, inlineCount := 0) {
        if (this.finished || this.Expired(elapsed))
            return ""
        if (this.started) {
            if (state = "available") {
                this.finished := true
                return "Upload complete"
            }
            return ""
        }
        if newFile {
            this.started := true
            if (state = "available") {
                this.finished := true
                return "Uploading. Upload complete."
            }
            return "Uploading"
        }
        if (!this.picker && inlineCount > 0) {
            if (this.inlineAt < 0)
                this.inlineAt := elapsed
            if (elapsed - this.inlineAt >= 90) {
                this.finished := true
                return inlineCount (inlineCount = 1 ? " character pasted" : " characters pasted")
            }
            return ""
        }
        this.inlineAt := -1
        if this.plainCandidate
            return ""  ; Disabled Send alone is not proof a text paste became a file.
        if (state = "unavailable") {
            if (this.disabledAt < 0)
                this.disabledAt := elapsed
            if (this.picker || elapsed - this.disabledAt >= 110) {
                this.started := true
                return "Uploading"
            }
        } else {
            this.disabledAt := -1
        }
        return ""
    }
}

IsChatGPTDocumentUrl(url) => RegExMatch(url, "i)^https://(?:chatgpt\.com|chat\.openai\.com)(?:[/?#]|$)") != 0

ComposerMarker(id, name) {
    if (id == "prompt-textarea")
        return "composer ID"
    if RegExMatch(name, "i)^(?:(?:Work|Chat) with ChatGPT|Message ChatGPT)$")
        return "ChatGPT editor name"
    return ""
}

NormalizePastedText(text) => StrReplace(StrReplace(text, "`r`n", "`n"), "`r", "`n")

InlinePasteCount(before, after, pasted) {
    if (pasted = "" || before == after)
        return 0
    a := StrLen(before), b := StrLen(after), n := StrLen(pasted)
    removed := a + n - b
    if (n > b || removed < 0 || removed > a)
        return 0
    ; Find whether a single splice can explain the change, including a
    ; selection replacement and repeated substrings sharing either edge.
    prefix := 0
    Loop Min(a, b) {
        if !(SubStr(before, A_Index, 1) == SubStr(after, A_Index, 1))
            break
        prefix += 1
    }
    suffix := 0
    Loop Min(a, b) {
        if !(SubStr(before, a - A_Index + 1, 1) == SubStr(after, b - A_Index + 1, 1))
            break
        suffix += 1
    }
    minAt := Max(0, b - n - suffix)
    maxAt := Min(prefix, b - n, a - removed)
    if (minAt > maxAt)
        return 0
    at := InStr(after, pasted, true, minAt + 1)
    if (!at || at - 1 > maxAt)
        return 0
    return UnicodeCharacterCount(pasted)
}

UnicodeCharacterCount(text) {
    ; Count one Unicode scalar per character, not the number of UTF-16 units.
    units := StrLen(text)
    count := 0
    skipLow := false
    Loop units {
        unit := NumGet(StrPtr(text), (A_Index - 1) * 2, "UShort")
        if skipLow && unit >= 0xDC00 && unit <= 0xDFFF {
            skipLow := false
            continue
        }
        count += 1
        skipLow := unit >= 0xD800 && unit <= 0xDBFF
    }
    return count
}

RunSelfTest() {
    for urlCase in [
        ["https://chatgpt.com/", true],
        ["https://chatgpt.com/c/test", true],
        ["https://chat.openai.com?mode=web", true],
        ["HTTPS://CHATGPT.COM/#composer", true],
        ["", false],
        ["http://chatgpt.com/", false],
        ["https://chatgpt.com.example.test/", false],
        ["https://chatgpt.com@example.test/", false],
        ["https://example.test/?site=chatgpt.com", false]
    ] {
        if (IsChatGPTDocumentUrl(urlCase[1]) != urlCase[2]) {
            FileAppend("ChatGPT document recognition self-test failed." . Chr(10), "*")
            ExitApp(1)
        }
    }
    for markerCase in [
        ["prompt-textarea", "", "composer ID"],
        ["", "Chat with ChatGPT", "ChatGPT editor name"],
        ["", "Message ChatGPT", "ChatGPT editor name"],
        ["", "Type", ""],
        ["", "New chat in a project", ""],
        ["other-editor", "Not ChatGPT", ""]
    ] {
        if (ComposerMarker(markerCase[1], markerCase[2]) != markerCase[3]) {
            FileAppend("FAIL title-independent composer markers`n", "*")
            ExitApp(1)
        }
    }
    FileAppend("PASS title-independent composer markers`n", "*")

    ; Check launch and the real bound timer as well as cue playback.
    try {
        launch := UploadWatcher()
        binding := launch.timerCallback
        launch.lastForeground := WinExist("A")
        binding.Call()
    } catch as err {
        FileAppend("FAIL watcher initialization: " err.Message "`n", "*")
        ExitApp(1)
    }
    FileAppend("PASS watcher initialization and timer callback`n", "*")
    tests := [
        {name: "screenshot paste", picker: false, samples: [[47,"not found"],[219,"unavailable"],[354,"unavailable"],[3578,"available"]], want: "Uploading|Upload complete"},
        {name: "long text attachment", picker: false, plain: true, samples: [[47,"not found"],[125,"unavailable"],[260,"unavailable",true],[7563,"available"]], want: "Uploading|Upload complete"},
        {name: "delayed text attachment after original timeout", picker: false, plain: true, samples: [[15,"available"],[109,"unavailable"],[6400,"unavailable",true],[7400,"available"]], want: "Uploading|Upload complete"},
        {name: "fast text attachment", picker: false, plain: true, samples: [[15,"available"],[109,"unavailable"],[6400,"available",true]], want: "Uploading. Upload complete."},
        {name: "text without change even at timeout", picker: false, plain: true, samples: [[15,"available"],[109,"unavailable"],[7900,"unavailable"],[8100,"available"]], want: ""},
        {name: "file picker", picker: true, samples: [[46,"not found"],[250,"unavailable"],[12265,"available"]], want: "Uploading|Upload complete"},
        {name: "normal pasted text", picker: false, plain: true, samples: [[47,"not found"],[93,"available",false,42],[250,"available",false,42]], want: "42 characters pasted"},
        {name: "inline text during long disabled render", picker: false, plain: true, samples: [[90,"unavailable"],[260,"unavailable"],[400,"unavailable",false,23],[530,"available",false,23]], want: "23 characters pasted"},
        {name: "ambiguous disabled text is not called an upload", picker: false, plain: true, samples: [[90,"unavailable"],[260,"unavailable"],[400,"available"]], want: ""},
        {name: "attachment wins over simultaneous text", picker: false, plain: true, samples: [[80,"unavailable",true,5],[260,"available",false,5]], want: "Uploading|Upload complete"},
        {name: "brief disabled paste", picker: false, samples: [[50,"unavailable"],[95,"unavailable"],[140,"available"]], want: ""},
        {name: "cancelled picker", picker: true, samples: [[30,"not found"],[150,"available",false]], want: ""},
        {name: "fast file with new attachment", picker: true, samples: [[50,"available",true],[100,"available",true]], want: "Uploading. Upload complete."},
        {name: "temporary unknown after busy", picker: true, samples: [[80,"unavailable"],[120,"not found"],[250,"available"],[300,"available"]], want: "Uploading|Upload complete"},
        {name: "background timeout", picker: true, samples: [[80,"unavailable"],[120050,"available"]], want: "Uploading"}
    ]
    for test in tests {
        state := UploadCueState(test.picker)
        if test.HasOwnProp("plain")
            state.plainCandidate := test.plain
        actual := ""
        for sample in test.samples {
            cue := state.Observe(sample[2], sample[1], sample.Length > 2 ? sample[3] : false,
                sample.Length > 3 ? sample[4] : 0)
            if (cue != "")
                actual .= (actual = "" ? "" : "|") cue
        }
        if (actual != test.want) {
            FileAppend("FAIL " test.name ": " actual "`n", "*")
            ExitApp(1)
        }
        FileAppend("PASS " test.name "`n", "*")
    }
    for test in [["abc", "abcText", "Text", 4], ["abXcd", "abnewcd", "new", 3],
        ["banana", "banananana", "nana", 4], ["", "😀你", "😀你", 2],
        ["same", "same", "same", 0], ["before", "different", "pasted", 0],
        ["", "a`nb", NormalizePastedText("a`r`nb"), 3]] {
        if (InlinePasteCount(test[1], test[2], test[3]) != test[4]) {
            FileAppend("FAIL inline splice or Unicode character count`n", "*")
            ExitApp(1)
        }
    }
    FileAppend("PASS inline splice and Unicode character count`n", "*")
    ExitApp(0)
}

class NvdaVoice {
    __New() {
        this.module := 0
    }

    Check() {
        if !this.module {
            arch := A_PtrSize = 8 ? "x64" : "x86"
            paths := [A_ScriptDir "\nvda-client\" arch "\nvdaControllerClient.dll"]
            if (A_PtrSize = 8) {
                ; Compiled tool, installed optional sources, and project sources.
                paths.InsertAt(1, A_ScriptDir "\nvdaControllerClient64.dll")
                if !A_IsCompiled {
                    paths.Push(A_ScriptDir "\..\nvdaControllerClient64.dll")
                    paths.Push(A_ScriptDir "\..\..\..\installer\nvdaControllerClient64.dll")
                }
            }
            path := ""
            for candidate in paths {
                if FileExist(candidate) && !InStr(FileExist(candidate), "D") {
                    path := candidate
                    break
                }
            }
            if (path = "")
                throw Error("NV Access speech library not found. Reinstall Composer Upload Speech or keep its controller library with the source.")
            ; Search only this absolute DLL's directory and the Windows system directory for dependencies.
            h := DllCall("Kernel32\LoadLibraryExW", "WStr", path, "Ptr", 0, "UInt", 0x900, "Ptr")
            if !h
                throw Error("Could not load the NV Access speech library. Windows error " A_LastError ".")
            test := DllCall("Kernel32\GetProcAddress", "Ptr", h, "AStr", "nvdaController_testIfRunning", "Ptr")
            speak := DllCall("Kernel32\GetProcAddress", "Ptr", h, "AStr", "nvdaController_speakText", "Ptr")
            if (!test || !speak) {
                DllCall("Kernel32\FreeLibrary", "Ptr", h, "Int")
                throw Error("The included NV Access library did not expose its speech interface.")
            }
            this.testProc := test
            this.speakProc := speak
            this.module := h
        }
        result := DllCall(this.testProc, "Int")
        if result
            throw Error("NVDA is not responding to the speech connection. Make sure NVDA is running. Error " result ".")
    }

    Speak(message) {
        if !this.module
            this.Check()
        result := DllCall(this.speakProc, "WStr", message, "Int")
        if result
            throw Error("NVDA did not accept the speech request. Error " result ".")
    }

    __Delete() {
        if this.module
            DllCall("Kernel32\FreeLibrary", "Ptr", this.module, "Int")
    }
}

; Small native UIA subset. Interface method slots from UIAutomationClient.h.
class SendProbeUIA {
    __New() {
        this.api := ComObject("{FF48DBA4-60EF-4201-AA87-54103EEF594E}", "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
        this.walker := this.InterfaceOut(this.api, 16) ; get_RawViewWalker
        if !this.walker
            throw Error("Windows did not return a UI Automation tree walker.")

        either := 0
        for term in [[30011,"composer-submit-button"], [30011,"send-button"],
            [30005,"Send"], [30005,"Send prompt"], [30005,"Send message"]] {
            cond := this.PropertyCondition(term[1], term[2])
            either := either ? this.Combine(28, either, cond) : cond ; CreateOrCondition
        }
        typeButton := this.PropertyCondition(30003, 50000) ; ControlType == Button
        this.sendCondition := this.Combine(25, typeButton, either) ; CreateAndCondition
    }

    InterfaceOut(obj, slot, args*) {
        p := 0
        args.Push("Ptr*", &p)
        ComCall(slot, obj, args*)
        return p ? ComValue(13, p) : 0 ; Takes ownership of the returned IUnknown.
    }

    FocusedElement() => this.InterfaceOut(this.api, 8)

    SameElement(a, b) {
        same := 0
        ComCall(3, this.api, "Ptr", a, "Ptr", b, "Int*", &same) ; CompareElements
        return same != 0
    }

    IsWithin(element, anchor) {
        Loop 18 {
            if !element
                return false
            if this.SameElement(element, anchor)
                return true
            if (this.Property(element, 30003) = 50032)
                return false
            element := this.InterfaceOut(this.walker, 3, "Ptr", element) ; GetParentElement
        }
        return false
    }

    ComposerAncestors(focus, hwnd) {
        desktop := this.InterfaceOut(this.api, 5) ; GetRootElement, for identity only.
        window := this.InterfaceOut(this.api, 6, "Ptr", hwnd) ; ElementFromHandle
        if !desktop || !window
            throw Error("Windows did not identify the desktop and target window boundaries.")
        node := focus
        result := []
        Loop 15 {
            if !node || this.SameElement(node, desktop) || this.SameElement(node, window)
                break
            type := this.Property(node, 30003)
            if (type = 50032) ; Stop before the top-level Window.
                break
            result.Push(node)
            if (type = 50030 && A_Index > 1) ; Stop at the first containing Document.
                break
            parent := this.InterfaceOut(this.walker, 3, "Ptr", node) ; GetParentElement
            node := parent
        }
        return result
    }

    PropertyCondition(id, value) {
        data := Buffer(8 + 2 * A_PtrSize, 0) ; VARIANT: x86 = 16, x64 = 24 bytes.
        bstr := 0
        flags := 0
        if (Type(value) = "String") {
            bstr := DllCall("OleAut32\SysAllocString", "WStr", value, "Ptr")
            if !bstr
                throw Error("Windows could not allocate a UI Automation search term.")
            NumPut("UShort", 8, data, 0) ; VT_BSTR
            NumPut("Ptr", bstr, data, 8)
            flags := 1 ; PropertyConditionFlags_IgnoreCase
        } else {
            NumPut("UShort", 3, data, 0) ; VT_I4
            NumPut("Int", value, data, 8)
        }
        try {
            if (A_PtrSize = 8)
                cond := this.InterfaceOut(this.api, 24, "Int", id, "Ptr", data, "Int", flags)
            else
                cond := this.InterfaceOut(this.api, 24, "Int", id, "Int64", NumGet(data, 0, "Int64"),
                    "Int64", NumGet(data, 8, "Int64"), "Int", flags)
            if !cond
                throw Error("Windows did not return a UI Automation property condition.")
            return cond
        } finally {
            if bstr
                DllCall("OleAut32\SysFreeString", "Ptr", bstr)
        }
    }

    Combine(slot, a, b) {
        cond := this.InterfaceOut(this.api, slot, "Ptr", a, "Ptr", b)
        if !cond
            throw Error("Windows did not return a UI Automation combined condition.")
        return cond
    }

    Property(element, id) {
        data := Buffer(8 + 2 * A_PtrSize, 0)
        try {
            ComCall(11, element, "Int", id, "Int", 1, "Ptr", data) ; No provider defaults.
            switch NumGet(data, 0, "UShort") {
                case 3: return NumGet(data, 8, "Int")
                case 8:
                    p := NumGet(data, 8, "Ptr")
                    return p ? StrGet(p, "UTF-16") : ""
                case 11: return NumGet(data, 8, "Short") != 0
                default: return ""
            }
        } finally {
            DllCall("OleAut32\VariantClear", "Ptr", data, "Int")
        }
    }

    FindSend(root) {
        ; FindAll on the bounded composer ancestor, never on the desktop.
        array := this.InterfaceOut(root, 6, "Int", 4, "Ptr", this.sendCondition) ; Descendants
        if !array
            return {found: 0}
        count := 0
        ComCall(3, array, "Int*", &count) ; IUIAutomationElementArray::get_Length
        matched := 0
        Loop count {
            item := this.InterfaceOut(array, 4, "Int", A_Index - 1) ; GetElement
            if !item
                continue
            name := this.Property(item, 30005)
            if RegExMatch(name, "i)^(stop|cancel)( |$)") || (this.Property(item, 30022) = 1)
                continue
            if matched
                return {found: 2, label: "ambiguous (more than one Send)"}
            matched := item
        }
        if !matched
            return {found: 0}
        enabled := this.Property(matched, 30010)
        if !IsInteger(enabled)
            return {found: 1, label: "enabled state not exposed"}
        return {found: 1, label: enabled ? "available" : "unavailable"}
    }
}

class UploadUIA extends SendProbeUIA {
    __New() {
        super.__New()
        this.editors := this.Either(30011, ["prompt-textarea"])
        this.editors := this.Combine(28, this.editors, this.Either(30005,
            ["Type", "Work with ChatGPT", "Chat with ChatGPT", "Message ChatGPT"]))
        this.removeButtons := this.Combine(25, this.PropertyCondition(30003, 50000), this.Either(30005,
            ["Remove attachment", "Remove file", "Remove image", "Remove pasted text attachment"]))
    }

    Either(property, values) {
        combined := 0
        for value in values {
            condition := this.PropertyCondition(property, value)
            combined := combined ? this.Combine(28, combined, condition) : condition
        }
        return combined
    }

    DocumentKind(doc, hwnd) {
        if (StrLower(WinGetProcessName("ahk_id " hwnd)) = "chatgpt.exe")
            return 1
        if !doc
            return 0
        ; Chromium normally exposes the address on the Document's value.
        ; Never request the value of an editable control.
        value := this.Property(doc, 30045)
        if IsChatGPTDocumentUrl(value)
            return 1
        if RegExMatch(value, "i)^https?://")
            return -1
        return 0
    }

    IsComposer(node, kind) {
        if this.Property(node, 30011) = "prompt-textarea"
            return true
        role := this.Property(node, 30003)
        if (role != 50004 && role != 50030)
            return false
        name := this.Property(node, 30005)
        if (ComposerMarker("", name) != "" || RegExMatch(name, "i)^New chat in .+$"))
            return true
        return (name = "Type" && (kind = 1 || RegExMatch(this.Property(node, 30012), "i)\bProseMirror\b")))
    }

    DocumentIn(roots) {
        Loop roots.Length {
            candidate := roots[roots.Length - A_Index + 1]
            if (this.Property(candidate, 30003) = 50030)
                return candidate
        }
        return 0
    }

    FindEditor(scope, hwnd) {
        matches := this.InterfaceOut(scope, 6, "Int", 4, "Ptr", this.editors)
        if !matches
            return 0
        count := 0
        ComCall(3, matches, "Int*", &count)
        found := 0
        Loop Min(count, 32) {
            editor := this.InterfaceOut(matches, 4, "Int", A_Index - 1)
            if (!editor || this.Property(editor, 30022) = 1)
                continue
            roots := this.ComposerAncestors(editor, hwnd)
            doc := this.DocumentIn(roots)
            kind := this.DocumentKind(doc, hwnd)
            if (kind < 0 || !this.IsComposer(editor, kind))
                continue
            if found
                return 0 ; Don't follow an ambiguous composer.
            found := {editor: editor, roots: roots, document: doc, scope: 0,
                evidence: kind = 1 ? "ChatGPT app or page address" : "composer controls"}
        }
        return found
    }

    GetContext(hwnd, fileMode, &reason := "") {
        reason := ""
        focus := this.FocusedElement()
        if !focus
            return 0
        roots := this.ComposerAncestors(focus, hwnd)
        doc := this.DocumentIn(roots)
        kind := this.DocumentKind(doc, hwnd)
        if (kind < 0) {
            reason := "different website"
            return 0
        }
        for root in roots {
            if this.IsComposer(root, kind) {
                evidence := kind = 1 ? "ChatGPT app or page address" : "composer controls"
                return {editor: root, roots: roots, document: doc, scope: 0, evidence: evidence}
            }
        }
        if (fileMode && doc) {
            ; Focus often returns to the attachment button instead of the editor.
            return this.FindEditor(doc, hwnd)
        }
        return 0
    }

    AttachmentRoot(context) {
        if context.document
            return context.document
        return context.roots.Length ? context.roots[context.roots.Length] : 0
    }

    PickerDocument(hwnd) {
        root := this.InterfaceOut(this.api, 6, "Ptr", hwnd)
        if !root
            return 0
        context := this.FindEditor(root, hwnd)
        return context ? context.document : 0
    }

    StillInContext(context) {
        focus := this.FocusedElement()
        anchor := context.document ? context.document : context.editor
        return focus && this.IsWithin(focus, anchor)
    }

    FocusedInEditor(context) {
        focus := this.FocusedElement()
        return focus && this.IsWithin(focus, context.editor)
    }

    ReadEditorText(editor, method := "") {
        if ((method = "" || method = "value") && this.Property(editor, 30043) = 1) {
            value := this.Property(editor, 30045) ; UIA_ValueValuePropertyId
            return {text: NormalizePastedText(value), method: "value"}
        }
        if (method != "" && method != "text")
            return 0
        try {
            iid := Buffer(16)
            DllCall("Ole32\CLSIDFromString", "WStr", "{32E8EDB3-CF81-4A14-9429-68BB1D2072A6}", "Ptr", iid)
            pattern := this.InterfaceOut(editor, 14, "Int", 10014, "Ptr", iid) ; GetCurrentPatternAs
            if !pattern
                return 0
            range := this.InterfaceOut(pattern, 7) ; IUIAutomationTextPattern::DocumentRange
            if !range
                return 0
            bstr := 0
            try {
                ComCall(12, range, "Int", 262145, "Ptr*", &bstr) ; IUIAutomationTextRange::GetText
                if !bstr
                    return {text: "", method: "text"}
                value := StrGet(bstr, "UTF-16")
                if StrLen(value) >= 262145
                    return 0 ; Don't report a count from a truncated snapshot.
                return {text: NormalizePastedText(value), method: "text"}
            } finally {
                if bstr
                    DllCall("OleAut32\SysFreeString", "Ptr", bstr)
            }
        }
        return 0
    }

    ReadSend(context) {
        for root in (context.scope ? [context.scope] : context.roots) {
            result := this.FindSend(root)
            if result.found {
                if (result.found = 1 && !context.scope)
                    context.scope := root
                return result.label
            }
        }
        return "not found"
    }

    AttachmentCount(doc) {
        matches := this.InterfaceOut(doc, 6, "Int", 4, "Ptr", this.removeButtons)
        if !matches
            return 0
        count := 0
        ComCall(3, matches, "Int*", &count)
        visible := 0
        Loop Min(count, 64) {
            element := this.InterfaceOut(matches, 4, "Int", A_Index - 1)
            if !element
                continue
            ; The pasted-text chip can be outside the visible viewport while the editor is focused.
            if (this.Property(element, 30022) = 0 || this.Property(element, 30005) = "Remove pasted text attachment")
                visible += 1
        }
        return visible
    }
}


