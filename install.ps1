[CmdletBinding()]
param(
    [switch]$Antigravity,
    [switch]$Claude,
    [switch]$All
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not $Antigravity -and -not $Claude -and -not $All) {
    $All = $true
}
if ($All) {
    $Antigravity = $true
    $Claude = $true
}

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$SkillSrc = Join-Path $RepoDir "skills\codex-whip"

function Install-Junction([string]$Src, [string]$ParentDir, [string]$Name, [string]$Label) {
    New-Item -ItemType Directory -Path $ParentDir -Force | Out-Null
    $dest = Join-Path $ParentDir $Name
    if (Test-Path $dest) {
        $item = Get-Item $dest -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Remove-Item $dest -Force
        } else {
            throw "Cannot overwrite existing non-link directory for ${Label}: $dest"
        }
    }
    New-Item -ItemType Junction -Path $dest -Target $Src | Out-Null
    Write-Output "Installed ${Label}: $dest -> $Src"
}

if ($Antigravity) {
    Install-Junction -Src $RepoDir -ParentDir (Join-Path $HOME ".gemini\config\plugins") -Name "codex-whip" -Label "Antigravity Plugin"
    $legacySkill = Join-Path $HOME ".gemini\config\skills\codex-whip"
    if (Test-Path $legacySkill) {
        $legacyItem = Get-Item $legacySkill -Force
        if ($legacyItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Remove-Item $legacySkill -Force
            Write-Output "Cleaned legacy Antigravity skill junction: $legacySkill"
        }
    }
}
if ($Claude) {
    Install-Junction -Src $SkillSrc -ParentDir (Join-Path $HOME ".claude\skills") -Name "codex-whip" -Label "Claude Code Skill"
}

$codexCmd = Get-Command codex -ErrorAction SilentlyContinue
if ($codexCmd) {
    Write-Output "Detected Codex CLI: $($codexCmd.Source)"
} else {
    Write-Output "Note: 'codex' CLI not found in PATH yet. Install Codex CLI or set `$env:CODEX_BIN."
}

Write-Output ""
Write-Output "Done!"
Write-Output "  - Antigravity: plugin 'codex-whip' is enabled by default (toggle on/off in Settings -> Plugins)."
Write-Output "  - Claude Code (optional): copy rules\AGENTS.md into ~\.claude\CLAUDE.md to enable always-on routing."
Write-Output '  - Live Codex logs: Get-Content "$env:TEMP\codex-whip-latest.log" -Wait'
