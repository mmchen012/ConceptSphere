$ErrorActionPreference = 'Stop'

# SAPI automation and older 32-bit engines can require an STA Windows message
# pump for asynchronous speech to advance reliably.  PowerShell's console loop
# does not pump window messages by itself, so explicitly load WinForms and call
# DoEvents on every control-loop iteration.
Add-Type -AssemblyName System.Windows.Forms

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

function Send-Event($Object) {
    $json = $Object | ConvertTo-Json -Compress -Depth 8
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}

function Clamp-Int($Value, $Minimum, $Maximum, $Default) {
    try { $v = [int]$Value } catch { $v = [int]$Default }
    if ($v -lt $Minimum) { return $Minimum }
    if ($v -gt $Maximum) { return $Maximum }
    return $v
}

function Percent-To-SapiRate($Value) {
    $v = Clamp-Int $Value 0 100 50
    return [int][Math]::Round(($v - 50) / 5.0)
}

function Percent-To-SapiPitch($Value) {
    $v = Clamp-Int $Value 0 100 50
    return [int][Math]::Round(($v - 50) / 5.0)
}

function Escape-XmlAttr([string]$Text) {
    return [Security.SecurityElement]::Escape($Text)
}

$voice = $null
$tokens = $null
$currentSerial = 0
$speaking = $false
$lastBookmark = $null
$lastRunningState = $null
$seenSpeakingState = $false
$startedEventSent = $false
$speakStartTick = [int64]0
$basePitch = 50

try {
    $voice = New-Object -ComObject SAPI.SpVoice
    $tokens = $voice.GetVoices()
    $voiceList = @()
    for ($i = 0; $i -lt [int]$tokens.Count; $i++) {
        $token = $tokens.Item($i)
        $language = $null
        try { $language = [string]$token.GetAttribute('Language') } catch {}
        $voiceList += [ordered]@{
            id = [string]$token.Id
            name = [string]$token.GetDescription()
            language = $language
        }
    }
    $currentVoice = ''
    try { $currentVoice = [string]$voice.Voice.Id } catch {}
    Send-Event ([ordered]@{ event = 'ready'; voice = $currentVoice; voices = $voiceList })
} catch {
    Send-Event ([ordered]@{ event = 'error'; message = $_.Exception.ToString() })
    exit 1
}

$pendingRead = [Console]::In.ReadLineAsync()
$quit = $false

while (-not $quit) {
    try {
        if ($pendingRead.IsCompleted) {
            $line = $pendingRead.Result
            if ($null -eq $line) { break }
            $pendingRead = [Console]::In.ReadLineAsync()
            if (-not [string]::IsNullOrWhiteSpace($line)) {
                try {
                    $msg = $line | ConvertFrom-Json
                    $command = [string]$msg.command
                    switch ($command) {
                        'setVoice' {
                            $target = [string]$msg.voice
                            for ($i = 0; $i -lt [int]$tokens.Count; $i++) {
                                $token = $tokens.Item($i)
                                if ([string]$token.Id -eq $target) {
                                    $voice.Voice = $token
                                    break
                                }
                            }
                        }
                        'settings' {
                            $voice.Rate = Percent-To-SapiRate $msg.rate
                            $voice.Volume = Clamp-Int $msg.volume 0 100 100
                            $basePitch = Clamp-Int $msg.pitch 0 100 50
                        }
                        'speak' {
                            try { [void]$voice.Speak('', 2) } catch {}
                            $currentSerial = [int]$msg.serial
                            $voice.Rate = Percent-To-SapiRate $msg.rate
                            $voice.Volume = Clamp-Int $msg.volume 0 100 100
                            $basePitch = Clamp-Int $msg.pitch 0 100 50
                            $pitch = Percent-To-SapiPitch $basePitch
                            $xml = [string]$msg.xml
                            if ($pitch -ne 0) {
                                $innerXml = $xml
                                if ($innerXml.StartsWith('<sapi>') -and $innerXml.EndsWith('</sapi>')) {
                                    $innerXml = $innerXml.Substring(6, $innerXml.Length - 13)
                                }
                                $xml = "<sapi><pitch absmiddle='$pitch'>$innerXml</pitch></sapi>"
                            }
                            $lastBookmark = $null
                            $lastRunningState = $null
                            $seenSpeakingState = $false
                            $startedEventSent = $false
                            $speakStartTick = [Environment]::TickCount64
                            [void]$voice.Speak($xml, 9)
                            $speaking = $true
                            Send-Event ([ordered]@{ event = 'accepted'; serial = $currentSerial })
                        }
                        'cancel' {
                            try { [void]$voice.Speak('', 2) } catch {}
                            $speaking = $false
                            $lastBookmark = $null
                            $lastRunningState = $null
                            $seenSpeakingState = $false
                            $startedEventSent = $false
                            $speakStartTick = [int64]0
                        }
                        'pause' {
                            if ([bool]$msg.pause) { $voice.Pause() } else { $voice.Resume() }
                        }
                        'quit' {
                            try { [void]$voice.Speak('', 2) } catch {}
                            $quit = $true
                        }
                    }
                } catch {
                    Send-Event ([ordered]@{ event = 'error'; message = $_.Exception.ToString() })
                }
            }
        }

        # Pump the STA message queue even when no speech is active.  This is
        # deliberately outside the `$speaking` branch so a just-queued SAPI
        # request can transition from DONE/WAITING to IS_SPEAKING immediately.
        try { [System.Windows.Forms.Application]::DoEvents() } catch {}

        if ($speaking) {
            try {
                $status = $voice.Status
                $bookmark = [string]$status.LastBookmark
                if (-not [string]::IsNullOrEmpty($bookmark) -and $bookmark -ne $lastBookmark) {
                    $lastBookmark = $bookmark
                    $indexValue = 0
                    if ([int]::TryParse($bookmark, [ref]$indexValue)) {
                        Send-Event ([ordered]@{ event = 'index'; serial = $currentSerial; index = $indexValue })
                    }
                }
                $runningState = [int]$status.RunningState
                # SPRS_DONE = 1, SPRS_IS_SPEAKING = 2.
                #
                # Important: Speak(..., SVSFlagsAsync) can return before SAPI has
                # changed RunningState from DONE to IS_SPEAKING.  The old bridge
                # considered two consecutive DONE polls to mean completion.  For
                # short CJK runs this could therefore report `done` a few
                # milliseconds *before speech had even started*.  The dual driver
                # would immediately advance to the following IBM segment and the
                # still-starting CJK audio was then purged by the next focus change.
                #
                # Do not signal completion until this utterance has actually been
                # observed in IS_SPEAKING.  The generous fallback avoids a permanent
                # queue stall with unusual SAPI engines that never expose state 2.
                if ($runningState -eq 2) {
                    $seenSpeakingState = $true
                    if (-not $startedEventSent) {
                        $startedEventSent = $true
                        Send-Event ([ordered]@{ event = 'started'; serial = $currentSerial })
                    }
                }
                $elapsedMs = [int64]0
                if ($speakStartTick -gt 0) {
                    $elapsedMs = [Environment]::TickCount64 - $speakStartTick
                }
                if ($runningState -eq 1 -and ($seenSpeakingState -or $elapsedMs -ge 350)) {
                    $speaking = $false
                    $seenSpeakingState = $false
                    $startedEventSent = $false
                    $speakStartTick = [int64]0
                    Send-Event ([ordered]@{ event = 'done'; serial = $currentSerial })
                }
                $lastRunningState = $runningState
            } catch {
                Send-Event ([ordered]@{ event = 'error'; message = $_.Exception.ToString() })
                $speaking = $false
            }
        }
    } catch {
        Send-Event ([ordered]@{ event = 'error'; message = $_.Exception.ToString() })
    }
    Start-Sleep -Milliseconds 5
}

try { if ($voice) { [void]$voice.Speak('', 2) } } catch {}
if ($voice) { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($voice) | Out-Null }
if ($tokens) { [Runtime.InteropServices.Marshal]::FinalReleaseComObject($tokens) | Out-Null }
