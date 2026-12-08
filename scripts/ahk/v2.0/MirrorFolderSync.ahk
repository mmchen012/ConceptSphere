#Requires AutoHotkey v2.0
#SingleInstance Force

; Ctrl+Alt+Shift+M. Focus Notification Center, request sync, and close MirrorFolder.
^!+m:: {
    KeyWait "m"
    try {
        hwnd := OpenMirrorFolder()
        SynchronizeMirrors(hwnd)
    } catch Error as problem {
        MsgBox problem.Message, "Sync hotkey for MirrorFolder", "Icon!"
    }
}

OpenMirrorFolder() {
    shortcut := FindMirrorFolderShortcut()
    windowTitle := "MirrorFolder"
    if shortcut != "" {
        target := ""
        try FileGetShortcut shortcut, &target
        if RegExMatch(target, "i)\.exe$") && FileExist(target)
            windowTitle .= " ahk_exe " target
    }

    hwnd := WinExist(windowTitle)
    if !hwnd && shortcut != "" {
        Run '"' shortcut '"'
        hwnd := WinWait(windowTitle, , 8)
    }
    if !hwnd
        throw Error("Open MirrorFolder and select Mirror List, then press the hotkey again.")
    if WinGetMinMax(hwnd) = -1
        WinRestore hwnd
    return hwnd
}

FindMirrorFolderShortcut() {
    for programs in [A_Programs, A_ProgramsCommon] {
        Loop Files programs "\MirrorFolder*.lnk", "FR" {
            if RegExMatch(A_LoopFileName, "i)^MirrorFolder(?: (?:Configuration|v?\d+(?:\.\d+)*))?\.lnk$")
                return A_LoopFileFullPath
        }
    }
    return ""
}

SynchronizeMirrors(hwnd) {
    static automation := ComObject("{FF48DBA4-60EF-4201-AA87-54103EEF594E}",
        "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
    static syncTypes := Map(50000, true, 50011, true, 50031, true) ; Button, MenuItem, SplitButton
    static pageTypes := Map(50000, true, 50007, true, 50011, true, 50013, true,
        50019, true, 50024, true) ; Button, ListItem, MenuItem, RadioButton, TabItem, TreeItem

    ComCall(6, automation, "Ptr", hwnd, "Ptr*", &rootPtr := 0) ; ElementFromHandle
    root := ComValue(13, rootPtr)
    ComCall(18, automation, "Ptr*", &conditionPtr := 0) ; ControlViewCondition
    condition := ComValue(13, conditionPtr)

    button := FindControl(root, condition, "i)^(?:(?:Synchronize|Sync) all|Start synchronizing all mirror paths now\.?)$", syncTypes)
    if !button {
        page := FindControl(root, condition, "i)^Mirror List$", pageTypes)
        if page && ActivateControl(page, true) {
            ; Allow the toolbar to be rebuilt after changing pages.
            Loop 10 {
                button := FindControl(root, condition, "i)^(?:Synchronize all|Sync(?: all)?|Start synchronizing all mirror paths now\.?)$", syncTypes)
                if button
                    break
                Sleep 100
            }
        }
    }

    if !button
        throw Error("Could not find the Synchronize all button. Select Mirror List and try again.")
    ; Open the panel before requesting sync. UI Automation can invoke the
    ; prepared button without explicitly moving focus into MirrorFolder.
    center := 0
    try center := MirrorFolderFocusNotificationCenter()
    if !ActivateControl(button)
        throw Error("MirrorFolder's Synchronize all button does not expose a UI Automation action.")

    ; Close only the MirrorFolder configuration window.
    target := "ahk_id " hwnd
    if WinExist(target) {
        try WinClose target
        if center
            try WinWaitClose target, , 0.15
    }

    ; If activation took focus, restore the identified Notification Center.
    if center {
        try {
            restored := MirrorFolderFocusNotificationCenter(center)
            if restored
                MirrorFolderFocusNotice(automation, condition, restored)
        }
    }
}

MirrorFolderFocusNotificationCenter(preferred := 0) {
    active := WinExist("A")
    if active && (active = preferred || MirrorFolderIsNotificationCenter(active))
        return active

    panel := preferred
    if !MirrorFolderWindowShown(panel)
        panel := MirrorFolderFindNotificationCenter()
    if panel {
        target := "ahk_id " panel
        try WinActivate target
        if WinWaitActive(target, , 0.18)
            return panel

        active := WinExist("A")
        if MirrorFolderIsNotificationCenter(active)
            return active

        ; Do not send a toggle keystroke to a panel that is still open.
        if MirrorFolderWindowShown(panel)
            return 0
    }

    before := WinExist("A")
    SendEvent "#n"
    Loop 20 {
        active := WinExist("A")
        if MirrorFolderIsNotificationCenter(active)
            return active
        ; Some shell builds leave the flyout title blank. Accept a newly
        ; foreground shell flyout only after sending Windows+N.
        if active && active != before && MirrorFolderIsShellFlyout(active)
            return active
        Sleep 25
    }
    return 0
}

MirrorFolderFindNotificationCenter() {
    for exe in ["ShellExperienceHost.exe", "ShellHost.exe", "explorer.exe"] {
        for hwnd in WinGetList("ahk_exe " exe) {
            if MirrorFolderIsNotificationCenter(hwnd) && MirrorFolderWindowShown(hwnd)
                return hwnd
        }
    }
    return 0
}

MirrorFolderIsNotificationCenter(hwnd) {
    if !hwnd
        return false
    try {
        title := Trim(WinGetTitle("ahk_id " hwnd))
        if !RegExMatch(title, "i)^(?:(?:Windows )?Notifications? Cent(?:er|re)(?:\b|$)|Notifications and Calendar$)")
            return false
        exe := WinGetProcessName("ahk_id " hwnd)
        return !!RegExMatch(exe, "i)^(?:ShellExperienceHost|ShellHost|explorer)\.exe$")
    }
    return false
}

MirrorFolderIsShellFlyout(hwnd) {
    try {
        exe := WinGetProcessName("ahk_id " hwnd)
        if !RegExMatch(exe, "i)^(?:ShellExperienceHost|ShellHost)\.exe$")
            return false
        windowClass := WinGetClass("ahk_id " hwnd)
        return (windowClass = "Windows.UI.Core.CoreWindow"
            || windowClass = "XamlExplorerHostIslandWindow"
            || windowClass = "Microsoft.UI.Content.DesktopChildSiteBridge"
            || windowClass = "Windows.UI.Composition.DesktopWindowContentBridge")
    }
    return false
}

MirrorFolderWindowShown(hwnd) {
    if !hwnd || !DllCall("user32\IsWindowVisible", "Ptr", hwnd, "Int")
        return false
    cloaked := 0
    ; DWMWA_CLOAKED also catches a dismissed flyout that keeps WS_VISIBLE.
    try {
        result := DllCall("dwmapi\DwmGetWindowAttribute", "Ptr", hwnd, "UInt", 14,
            "UInt*", &cloaked, "UInt", 4, "Int")
        if result = 0 && cloaked
            return false
    }
    return true
}

; Focus the first matching card in the active Notification Center. There is
; no click, app launch, clear, or change to Windows notification settings.
MirrorFolderFocusNotice(automation, condition, center) {
    if !center || WinExist("A") != center || !MirrorFolderWindowShown(center)
        return false
    input := MirrorFolderLastInput()
    deadline := A_TickCount + 1500
    ComCall(6, automation, "Ptr", center, "Ptr*", &rootPtr := 0)
    if !rootPtr
        return false
    root := ComValue(13, rootPtr)
    ComCall(14, automation, "Ptr*", &walkerPtr := 0) ; ControlViewWalker
    if !walkerPtr
        return false
    walker := ComValue(13, walkerPtr)
    while A_TickCount < deadline && MirrorFolderNoticeStillActive(center, input) {
        card := 0
        try card := MirrorFolderFindNotice(root, condition, walker)
        if card && MirrorFolderNoticeStillActive(center, input) {
            try {
                if MirrorFolderHasFocus(card)
                    return true
                ComCall(3, card) ; IUIAutomationElement::SetFocus
                if MirrorFolderHasFocus(card)
                    return true
            }
            ; Some shell providers expose a card to keyboard navigation but
            ; reject SetFocus. Only try Tab with a verified target in the panel.
            return MirrorFolderTabToNotice(automation, card, center, input)
        }
        Sleep 75
    }
    return false
}

MirrorFolderFindNotice(root, condition, walker) {
    ComCall(6, root, "Int", 4, "Ptr", condition, "Ptr*", &arrayPtr := 0)
    if !arrayPtr
        return 0
    elements := ComValue(13, arrayPtr)
    ComCall(3, elements, "Int*", &count := 0)
    Loop Min(count, 240) {
        try {
            ComCall(4, elements, "Int", A_Index - 1, "Ptr*", &ptr := 0)
            if !ptr
                continue
            node := ComValue(13, ptr)
            name := ReadTextProperty(node, 23)
            if !MirrorFolderNoticeSender(name)
                continue
            if MirrorFolderIsNoticeCard(node, name) && MirrorFolderCanFocusNotice(node)
                return node

            ; A sender can be exposed as a label within a card. Require either
            ; an app-name label or the same sender on a containing card.
            field := ReadTextProperty(node, 29)
            isAppLabel := RegExMatch(field, "i)(?:App(?:lication)?Name|Attribution|SenderName)")
            parent := node
            Loop 5 {
                ComCall(3, walker, "Ptr", parent, "Ptr*", &parentPtr := 0)
                if !parentPtr
                    break
                parent := ComValue(13, parentPtr)
                owner := ReadTextProperty(parent, 23)
                if (MirrorFolderNoticeSender(owner) || (isAppLabel && owner = ""))
                    && MirrorFolderIsNoticeCard(parent, owner) && MirrorFolderCanFocusNotice(parent)
                    return parent
            }

            ; Other builds expose a named app group above its card children.
            ComCall(21, node, "Int*", &kind := 0)
            if kind = 50026 || kind = 50033 || RegExMatch(name, "i)\b(?:group|notifications)\s*$") {
                card := MirrorFolderFirstCardInGroup(node, condition)
                if card
                    return card
            }
        } catch OSError {
            ; Toasts can be replaced while the shell rebuilds its list.
            continue
        }
    }
    return 0
}

MirrorFolderNoticeSender(text) {
    static app := "Mirror[ -]?Folder(?:\s+(?:Sync|v?\d+(?:\.\d+)*)){0,2}"
    return !!RegExMatch(text, "i)^(?:(?:\d+\s+)?(?:new\s+)?notifications?[\s,:]+(?:(?:for|from|by)\s+)?)?"
        app "(?=$|\s*[,;:]|\s+(?:notifications?|group)\b)")
}

MirrorFolderIsNoticeCard(element, name) {
    if RegExMatch(name, "i)^(?:clear|dismiss|collapse|expand|manage|options|more|show all)\b")
        return false
    if RegExMatch(name, "i)\b(?:group|\d+\s+notifications)\s*$")
        return false
    ComCall(21, element, "Int*", &kind := 0)
    if kind = 50007 || kind = 50029 ; ListItem or DataItem
        return true
    if kind != 50000 && kind != 50025 && kind != 50026 && kind != 50033
        return false
    id := ReadTextProperty(element, 29) " " ReadTextProperty(element, 30)
    return !!RegExMatch(id, "i)(?:toast|notification)[\w.-]*(?:card|listitem|listviewitem|content|body)")
        || (MirrorFolderNoticeSender(name) && !!RegExMatch(name, "i)\bnotification\b"))
}

MirrorFolderFirstCardInGroup(group, condition) {
    ComCall(6, group, "Int", 4, "Ptr", condition, "Ptr*", &arrayPtr := 0)
    if !arrayPtr
        return 0
    children := ComValue(13, arrayPtr)
    ComCall(3, children, "Int*", &count := 0)
    Loop Min(count, 80) {
        ComCall(4, children, "Int", A_Index - 1, "Ptr*", &ptr := 0)
        if !ptr
            continue
        child := ComValue(13, ptr)
        if MirrorFolderIsNoticeCard(child, ReadTextProperty(child, 23)) && MirrorFolderCanFocusNotice(child)
            return child
    }
    return 0
}

MirrorFolderCanFocusNotice(element) {
    ComCall(27, element, "Int*", &focusable := 0)
    ComCall(28, element, "Int*", &enabled := 0)
    ComCall(38, element, "Int*", &offscreen := 0)
    return focusable && enabled && !offscreen
}

MirrorFolderHasFocus(element) {
    ComCall(26, element, "Int*", &focused := 0)
    return !!focused
}

MirrorFolderLastInput() {
    info := Buffer(8, 0)
    NumPut("UInt", info.Size, info)
    return DllCall("user32\GetLastInputInfo", "Ptr", info, "Int") ? NumGet(info, 4, "UInt") : -1
}

MirrorFolderNoticeStillActive(center, input) {
    return WinExist("A") = center && MirrorFolderWindowShown(center)
        && input >= 0 && MirrorFolderLastInput() = input
}

MirrorFolderTabToNotice(automation, card, center, input) {
    ComCall(8, automation, "Ptr*", &startPtr := 0) ; GetFocusedElement
    if !startPtr
        return false
    start := ComValue(13, startPtr)
    Loop 4 {
        if !MirrorFolderNoticeStillActive(center, input)
            return false
        SendEvent "{Tab}"
        input := MirrorFolderLastInput()
        Sleep 45
        if !MirrorFolderNoticeStillActive(center, input)
            return false
        try {
            if MirrorFolderHasFocus(card)
                return true
        }
    }
    ; Avoid leaving focus on another app's card after unsuccessful navigation.
    if MirrorFolderNoticeStillActive(center, input)
        try ComCall(3, start)
    return false
}

FindControl(root, condition, namePattern, controlTypes) {
    ComCall(6, root, "Int", 4, "Ptr", condition, "Ptr*", &arrayPtr := 0) ; FindAll descendants
    elements := ComValue(13, arrayPtr)
    ComCall(3, elements, "Int*", &count := 0) ; Length
    Loop count {
        try {
            ComCall(4, elements, "Int", A_Index - 1, "Ptr*", &elementPtr := 0) ; GetElement
            element := ComValue(13, elementPtr)
            ComCall(21, element, "Int*", &controlType := 0) ; CurrentControlType
            if !controlTypes.Has(controlType)
                continue
            ComCall(38, element, "Int*", &offscreen := 0) ; CurrentIsOffscreen
            if offscreen
                continue
            ; Legacy toolbar buttons can expose the label as help text.
            if (RegExMatch(ReadTextProperty(element, 23), namePattern)
                || RegExMatch(ReadTextProperty(element, 31), namePattern))
                return element
        } catch OSError {
            ; An element can disappear while MirrorFolder rebuilds its controls.
            continue
        }
    }
    return 0
}

ReadTextProperty(element, method) {
    ComCall(method, element, "Ptr*", &textPtr := 0)
    if !textPtr
        return ""
    try {
        return Trim(StrReplace(StrGet(textPtr, "UTF-16"), "&"))
    } finally {
        DllCall("OleAut32\SysFreeString", "Ptr", textPtr)
    }
}

ActivateControl(element, selectItem := false) {
    ComCall(28, element, "Int*", &enabled := 0) ; CurrentIsEnabled
    if !enabled
        throw Error("The MirrorFolder control is disabled. Close any open MirrorFolder dialog and try again.")

    if selectItem {
        selection := GetPattern(element, 10010, "{A8EFA66A-0FDA-421A-9194-38021F3578EA}")
        if selection {
            ComCall(3, selection) ; Select
            return true
        }
    }

    invoke := GetPattern(element, 10000, "{FB377FBE-8EA6-46D5-9C73-6499642D3059}")
    if invoke {
        ComCall(3, invoke) ; Invoke
        return true
    }

    legacy := GetPattern(element, 10018, "{828055AD-355B-4435-86D5-3B51C14A9B1B}")
    if legacy {
        ComCall(4, legacy) ; DoDefaultAction
        return true
    }
    return false
}

GetPattern(element, patternId, interfaceId) {
    iid := Buffer(16)
    DllCall("Ole32\IIDFromString", "WStr", interfaceId, "Ptr", iid, "HRESULT")
    result := ComCall(14, element, "Int", patternId, "Ptr", iid, "Ptr*", &patternPtr := 0, "Int")
    return result >= 0 && patternPtr ? ComValue(13, patternPtr) : 0
}


