#Requires AutoHotkey v2.0
#SingleInstance Force

; Ctrl+Alt+Shift+M. Request sync and close MirrorFolder. NVDA reads the new Windows notifications.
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
    ; Synchronize via the existing UIA action without opening Notification Center.
    if !ActivateControl(button)
        throw Error("MirrorFolder's Synchronize all button does not expose a UI Automation action.")
    target := "ahk_id " hwnd
    if WinExist(target)
        try WinClose target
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



