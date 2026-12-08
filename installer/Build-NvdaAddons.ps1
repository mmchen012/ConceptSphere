<# Build and validate the separate NVDA add-on archives that Setup carries. #>

function Get-ConceptNvdaManifestValue {
    param([string]$Manifest, [string]$Key)
    $pattern = '(?m)^[ \t]*' + [regex]::Escape($Key) + '[ \t]*=[ \t]*([^\r\n]+)'
    $found = [regex]::Matches($Manifest, $pattern)
    if ($found.Count -ne 1) { throw "Expected one NVDA manifest value for $Key." }
    return $found[0].Groups[1].Value.Trim().Trim([char[]]@('"', "'"))
}

function Test-ConceptNvdaPackage {
    param([string]$Path, [string]$Id, [string]$Version)
    $zip = [IO.Compression.ZipFile]::OpenRead($Path)
    try {
        $manifest = @($zip.Entries | Where-Object { $_.FullName -ceq 'manifest.ini' })
        if ($manifest.Count -ne 1) { throw "Missing or duplicate root manifest in $Path." }
        $reader = [IO.StreamReader]::new($manifest[0].Open())
        try { $text = $reader.ReadToEnd() }
        finally { $reader.Dispose() }
        if ((Get-ConceptNvdaManifestValue $text 'name') -ine $Id -or
            (Get-ConceptNvdaManifestValue $text 'version') -cne $Version) {
            throw "The package manifest does not match $Id $Version in $Path."
        }
    } finally {
        $zip.Dispose()
    }
}

function New-ConceptNvdaPackages {
    param(
        [string]$AddonRoot, [string]$PrimarySource, [string]$SetupVersion,
        [string]$Destination, [switch]$SkipAddon
    )

    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
    $primary = (Resolve-Path -LiteralPath $PrimarySource).ProviderPath
    $sources = @($primary) + @(
        Get-ChildItem -LiteralPath $AddonRoot -Directory | Sort-Object Name | Where-Object {
            $_.Name -ine 'ConceptSphereTools' -and $_.FullName -ine $primary -and
            (Test-Path -LiteralPath (Join-Path $_.FullName 'manifest.ini') -PathType Leaf)
        } | ForEach-Object FullName
    )
    New-Item -ItemType Directory -Path $Destination -Force | Out-Null
    $ids = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($source in $sources) {
        $manifestText = [IO.File]::ReadAllText((Join-Path $source 'manifest.ini'))
        $id = Get-ConceptNvdaManifestValue $manifestText 'name'
        $version = Get-ConceptNvdaManifestValue $manifestText 'version'
        $stem = $id
        if ($source -ieq $primary) {
            if ($id -ine 'ConceptSphereTools') { throw "Unexpected primary add-on name: $id." }
            $stem = 'ConceptSphereTools'
            $version = $SetupVersion
            $manifestText = [regex]::Replace($manifestText, '(?m)^[ \t]*version[ \t]*=[^\r\n]*', "version = $version")
        }
        if ($id -notmatch '^[a-zA-Z0-9][a-zA-Z0-9._-]*$' -or
            $version -notmatch '^[a-zA-Z0-9][a-zA-Z0-9._+-]*$' -or -not $ids.Add($id)) {
            throw "Unexpected or duplicate NVDA add-on name/version in $source."
        }
        $package = Join-Path $Destination "$stem-$version.nvda-addon"
        if ($SkipAddon) {
            if (-not (Test-Path -LiteralPath $package -PathType Leaf)) {
                throw "Prebuilt package missing at $package. Rerun without -SkipAddon to create it."
            }
            Test-ConceptNvdaPackage $package $id $version
            $package
            continue
        }

        $temp = Join-Path $Destination ('.nvda-' + [Guid]::NewGuid().ToString('N') + '.tmp')
        try {
            $zip = [IO.Compression.ZipFile]::Open($temp, 'Create')
            try {
                $manifestEntry = $zip.CreateEntry('manifest.ini', 'Optimal')
                $writer = [IO.StreamWriter]::new($manifestEntry.Open(), [Text.UTF8Encoding]::new($false))
                try { $writer.Write($manifestText) }
                finally { $writer.Dispose() }
                foreach ($file in (Get-ChildItem -LiteralPath $source -File -Recurse | Sort-Object FullName)) {
                    $name = $file.FullName.Substring($source.Length + 1).Replace('\', '/')
                    if ($name -ieq 'manifest.ini' -or $name -match '(?i)(^|/)(\.git|\.pytest_cache|__pycache__)(/|$)' -or
                        $name -match '(?i)\.(py[co]|nvda-addon)$' -or $file.BaseName -match '_BK(?:_|$)') { continue }
                    [IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                        $zip, $file.FullName, $name, [IO.Compression.CompressionLevel]::Optimal
                    ) | Out-Null
                }
            } finally {
                $zip.Dispose()
            }
            Test-ConceptNvdaPackage $temp $id $version
            Move-Item -LiteralPath $temp -Destination $package -Force
        } finally {
            if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force }
        }
        $package
    }
}
