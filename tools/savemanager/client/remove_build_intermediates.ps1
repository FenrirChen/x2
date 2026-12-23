# Run only after successful signature and certificate verification.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory=$true)][string]$InputApk,
    [Parameter(Mandatory=$true)][string]$OutputApk
)
$ErrorActionPreference = 'Stop'
$root = (Get-Item -LiteralPath (Join-Path $PSScriptRoot '..\..\..')).FullName
$stage = Join-Path $root 'runtime'
$inputFile = Get-Item -LiteralPath $InputApk
$outputFile = Get-Item -LiteralPath $OutputApk
if ($inputFile.PSIsContainer -or $outputFile.PSIsContainer -or $outputFile.Length -eq 0 -or
    $outputFile.Extension -ne '.apk' -or $outputFile.Name -like '*-unsigned.apk' -or
    $inputFile.Directory.Parent.FullName -ne $stage -or
    $inputFile.Name -notmatch '^(?:[a-z0-9_-]+-)?(Local|Remote)-unsigned\.apk$') {
    return
}
$variant = $Matches[1]
$dir = $inputFile.Directory
foreach ($folder in @($dir, $dir.Parent)) {
    if ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint) { return }
}
$files = @($inputFile.Name)
switch ($dir.Name) {
    { $_ -in 'season-ui7','sakura-ui8' } { $files += "$variant.so","$variant.json" }
    'hall-ui5' { $files += "$variant-hall","$variant.json" }
    { $_ -in 'date-ui4','ui-107-115-88','season-ui6' } {
        # Both variants use the same patch. Retain it if another APK awaits signing.
        $pending = Get-ChildItem -LiteralPath $dir.FullName -File -Filter '*-unsigned.apk' |
            Where-Object { $_.FullName -ne $inputFile.FullName }
        if (-not $pending) {
            $files += 'manifest.json'
            if ($dir.Name -eq 'season-ui6') {
                $files += 'e490f160341d6be46b0a5bfc1a02335a','6b55d27d2ac93ae488194262a4a92e04',
                          '805420050985d9943a89cbfa5b06f43b','bb36733fc9bca094d83c86938799c403',
                          '0960e8810208f4240abdf97551d05358'
            } else { $files += 'ui.so' }
        }
    }
    { $_ -in 'moon-client-20261222','leisure-client-20270126' } {
        $files += 'manifest.json','9304d53c5454c1f47a6b96089eae2240',
                  'a5a8dddd9451d0a4d8547a165ea974da','c2688ba506c9bdf469ce1183e197a365'
    }
}
foreach ($name in $files) {
    $path = Join-Path $dir.FullName $name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
    $item = Get-Item -LiteralPath $path
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
    if ($PSCmdlet.ShouldProcess($path, 'Remove verified build intermediate')) {
        Remove-Item -LiteralPath $item.FullName -ErrorAction Stop
        Write-Host "Removed build intermediate $name ($($item.Length) bytes)"
    }
}
