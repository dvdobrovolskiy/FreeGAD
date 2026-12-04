# SPDX-License-Identifier: AGPL-3.0-or-later
[CmdletBinding()]
param([Parameter(Mandatory)][ValidatePattern('^\d+\.\d+\.\d+$')][string]$Version)
$ErrorActionPreference = 'Stop'
$encoding = [Text.UTF8Encoding]::new($false)
$fields = @{
    'package.xml' = '(?<=<version>)\d+\.\d+\.\d+(?=</version>)'
    'freegad\__init__.py' = '(?m)(?<=^__version__ = ")\d+\.\d+\.\d+(?=")'
    'freegad\ui.py' = '(?m)(?<=^VERSION = ")\d+\.\d+\.\d+(?=")'
}
foreach ($entry in $fields.GetEnumerator()) {
    $file = Join-Path $PSScriptRoot $entry.Key
    $source = [IO.File]::ReadAllText($file, $encoding)
    if ([regex]::Matches($source, $entry.Value).Count -ne 1) { throw "Expected one version field in $file" }
    [IO.File]::WriteAllText($file, [regex]::Replace($source, $entry.Value, $Version), $encoding)
}
