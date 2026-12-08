<#
Remove the Rizo BenchLab agent from this Windows machine. Run from an elevated PowerShell:

  & "C:\Program Files\RizoBench\current\uninstall.ps1" [-KeepConfig]

Stops and deletes the RizoBenchAgent service, revokes the large-page right if install.ps1 granted it, and removes the
release files and local state (credential, spool, logs, default scratch). -KeepConfig keeps etc\policy.conf and ca.pem.
Benchmark history on the central server is unaffected: revoke or remove the host there (Hosts > host > Revoke / Remove)
so the old credential can never be used again.
#>
[CmdletBinding()]
param([switch]$KeepConfig)
$ErrorActionPreference = "Stop"

$SvcName = "RizoBenchAgent"
$SvcAccount = "NT SERVICE\$SvcName"
$Prefix = Join-Path $env:ProgramFiles "RizoBench"
$Data = Join-Path $env:ProgramData "RizoBench"
$Etc = Join-Path $Data "etc"

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "run from an elevated PowerShell (Run as administrator)"; exit 1
}
# This script may live inside the release being removed: work from a copy-free location.
Set-Location $env:SystemRoot

$sid = $null
try { $sid = (New-Object Security.Principal.NTAccount $SvcAccount).Translate([Security.Principal.SecurityIdentifier]).Value } catch {}

# Scratch directories named in the policy (read before anything is removed): only rizobench-job-* entries are deleted.
$scratch = @()
$pol = Join-Path $Etc "policy.conf"
if (Test-Path $pol) {
    $in = $false
    foreach ($l in Get-Content $pol) {
        if ($l -match '^\s*\[(.+)\]\s*$') { $in = ($Matches[1] -eq "scratch"); continue }
        if ($in -and $l -match '^\s*[a-z0-9_-]+\s*=\s*(.+?)\s*$') { $scratch += $Matches[1] }
    }
}

$svc = Get-Service -Name $SvcName -ErrorAction SilentlyContinue
if ($svc) {
    if ($svc.Status -ne "Stopped") { Stop-Service -Name $SvcName -Force; (Get-Service $SvcName).WaitForStatus("Stopped", "00:01:00") }
    & sc.exe delete $SvcName | Out-Null
}

$marker = Join-Path $Etc "large-pages.granted"
if ((Test-Path $marker) -and $sid) {
    Add-Type -TypeDefinition @"
using System; using System.Runtime.InteropServices; using System.Security.Principal;
public static class RbLsaU {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)] struct LSA_UNICODE_STRING { public ushort Length, MaximumLength; public string Buffer; }
    [StructLayout(LayoutKind.Sequential)] struct LSA_OBJECT_ATTRIBUTES { public int Length; public IntPtr a, b; public int c; public IntPtr d, e; }
    [DllImport("advapi32.dll")] static extern uint LsaOpenPolicy(IntPtr sys, ref LSA_OBJECT_ATTRIBUTES oa, int access, out IntPtr h);
    [DllImport("advapi32.dll")] static extern uint LsaRemoveAccountRights(IntPtr h, byte[] sid, bool all, LSA_UNICODE_STRING[] r, int n);
    [DllImport("advapi32.dll")] static extern uint LsaClose(IntPtr h);
    public static uint Revoke(string sidStr, string right) {
        var oa = new LSA_OBJECT_ATTRIBUTES(); IntPtr h;
        uint st = LsaOpenPolicy(IntPtr.Zero, ref oa, 0x00000800 | 0x00000010, out h);
        if (st != 0) return st;
        try {
            var s = new SecurityIdentifier(sidStr); var b = new byte[s.BinaryLength]; s.GetBinaryForm(b, 0);
            var r = new LSA_UNICODE_STRING[] { new LSA_UNICODE_STRING { Buffer = right, Length = (ushort)(right.Length * 2), MaximumLength = (ushort)(right.Length * 2 + 2) } };
            return LsaRemoveAccountRights(h, b, false, r, 1);
        } finally { LsaClose(h); }
    }
}
"@
    $st = [RbLsaU]::Revoke($sid, "SeLockMemoryPrivilege")
    if ($st -eq 0 -or $st -eq 0xC0000034) { Write-Host "revoked SeLockMemoryPrivilege from $SvcAccount"; Remove-Item -Force $marker }
    else { Write-Host ("could not revoke SeLockMemoryPrivilege (NTSTATUS 0x{0:X8}); remove it in secpol.msc > User Rights Assignment > Lock pages in memory" -f $st) }
}

foreach ($d in $scratch) {
    if (Test-Path $d) {
        Get-ChildItem -Directory -Force $d -Filter "rizobench-job-*" | ForEach-Object { Remove-Item -Recurse -Force $_.FullName }
        if (-not (Get-ChildItem -Force $d)) { Remove-Item -Force $d }
    }
}

$cur = Join-Path $Prefix "current"
if ((Test-Path $cur) -and ((Get-Item -Force $cur).Attributes -band [IO.FileAttributes]::ReparsePoint)) { [IO.Directory]::Delete($cur, $false) }
if (Test-Path $Prefix) { Remove-Item -Recurse -Force $Prefix }
foreach ($d in @("state", "scratch")) { $p = Join-Path $Data $d; if (Test-Path $p) { Remove-Item -Recurse -Force $p } }
if (-not $KeepConfig) { Remove-Item -Recurse -Force $Data -ErrorAction SilentlyContinue }
Write-Host ("rizobench agent removed" + ($(if ($KeepConfig) { " (kept $Etc)" } else { "" })) + ".")
Write-Host "Now revoke or remove this host in BenchLab > Hosts."
