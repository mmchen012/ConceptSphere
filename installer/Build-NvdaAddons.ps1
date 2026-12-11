<# Stage plain NVDA add-on directories from the ConceptSphere source tree. #>

function Get-ConceptNvdaManifestValue {
    param([string]$Manifest, [string]$Key)
    $pattern = '(?m)^[ \t]*' + [regex]::Escape($Key) + '[ \t]*=[ \t]*([^\r\n]+)'
    $matches = [regex]::Matches($Manifest, $pattern)
    if ($matches.Count -ne 1) { throw "Expected one NVDA manifest value for $Key." }
    return $matches[0].Groups[1].Value.Trim().Trim([char[]]@('"', "'"))
}

function New-ConceptNvdaAddonFolders {
    param([string]$AddonRoot, [string]$PrimarySource, [string]$SetupVersion, [string]$Destination)

    $primary = (Resolve-Path -LiteralPath $PrimarySource).ProviderPath.TrimEnd('\')
    $sources = @($primary) + @(
        Get-ChildItem -LiteralPath $AddonRoot -Directory | Sort-Object Name | Where-Object {
            $_.Name -notin @('ConceptSphere','ConceptSphereTools') -and $_.FullName -ine $primary -and
            (Test-Path -LiteralPath (Join-Path $_.FullName 'manifest.ini') -PathType Leaf)
        } | ForEach-Object FullName
    )
    New-Item -ItemType Directory -Path $Destination -Force | Out-Null
    $ids = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($source in $sources) {
        $manifest = [IO.File]::ReadAllText((Join-Path $source 'manifest.ini'))
        $id = Get-ConceptNvdaManifestValue $manifest 'name'
        $version = Get-ConceptNvdaManifestValue $manifest 'version'
        if ($source -ieq $primary) {
            if ($id -notin @('conceptSphere','ConceptSphereTools')) { throw "Unexpected primary NVDA add-on: $id." }
            $version = $SetupVersion
            $manifest = [regex]::Replace($manifest, '(?m)^[ \t]*version[ \t]*=[^\r\n]*', "version = $version")
        }
        if ($id -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$' -or $id.EndsWith('.') -or
            $version -notmatch '^[A-Za-z0-9][A-Za-z0-9._+-]*$' -or -not $ids.Add($id)) {
            throw "Invalid or duplicate NVDA add-on ID/version in $source."
        }
        $target = Join-Path $Destination $id
        New-Item -ItemType Directory -Path $target | Out-Null
        foreach ($file in (Get-ChildItem -LiteralPath $source -File -Recurse -Force)) {
            $relative = $file.FullName.Substring($source.Length + 1)
            if ($relative -ieq 'manifest.ini' -or
                $relative -match '(?i)(^|[\\/])(\.git|\.pytest_cache|__pycache__)([\\/]|$)' -or
                $relative -match '(?i)\.(py[co]|nvda-addon|bak)$' -or $file.BaseName -match '_BK(?:_|$)') { continue }
            $destinationFile = Join-Path $target $relative
            [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destinationFile)) | Out-Null
            Copy-Item -LiteralPath $file.FullName -Destination $destinationFile
        }
        [IO.File]::WriteAllText((Join-Path $target 'manifest.ini'), $manifest, [Text.UTF8Encoding]::new($false))
        $id
    }
}
