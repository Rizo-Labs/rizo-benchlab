<#
Rizo BenchLab agent installer for Windows. Served by the central server at /agent/install.ps1 with the win64 bundle
checksum filled in. Run from an elevated Windows PowerShell 5.1 (powershell.exe; PowerShell 7 cannot pin the CA):

  install.ps1 -Server URL -TokenFile FILE [-CaFile FILE] [-Class standalone|physical|vm] [-EnableLargePages]   # install + enrol
  install.ps1 -Server URL -Upgrade [-Force] [-EnableLargePages]                                               # upgrade in place

The copy inside an installed release (current\install.ps1, no checksum filled in) can only upgrade: it fetches the
server's current win64 manifest over the pinned TLS connection and installs that bundle.

Idempotent: re-running keeps the existing identity, policy and history. It never starts a benchmark.
TLS is always verified: against the CA given with -CaFile (pinned: the server chain must end at that CA) or the Windows
trust store. There is no option to disable it.

Layout:
  C:\Program Files\RizoBench\releases\<ver>-<sha12>\{python,app,bin}   current -> newest release (junction)
  C:\ProgramData\RizoBench\etc      policy.conf, ca.pem   (Administrators/SYSTEM: full; service: read)
  C:\ProgramData\RizoBench\state    credential, state, spool, logs   (service: modify; nobody else but admins)
  C:\ProgramData\RizoBench\scratch  default scratch (service: modify)
The service RizoBenchAgent runs rizobench-svc.exe as the virtual account NT SERVICE\RizoBenchAgent.
#>
[CmdletBinding()]
param(
    [string]$Server = "@@SERVER_URL@@",
    [string]$TokenFile,
    [string]$CaFile,
    [ValidateSet("", "standalone", "physical", "vm")][string]$Class = "",
    [switch]$Upgrade,
    [switch]$Force,
    [switch]$EnableLargePages
)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$BundleSha256 = "@@BUNDLE_SHA256@@"
$BundleFile = "@@BUNDLE_FILE@@"
$AgentVersion = "@@AGENT_VERSION@@"

$SvcName = "RizoBenchAgent"
$SvcAccount = "NT SERVICE\$SvcName"
$Prefix = Join-Path $env:ProgramFiles "RizoBench"
$Data = Join-Path $env:ProgramData "RizoBench"
$Etc = Join-Path $Data "etc"
$State = Join-Path $Data "state"
$Scratch = Join-Path $Data "scratch"

function Say($m) { Write-Host "install.ps1: $m" }
function Die($m) { Write-Host "install.ps1: ERROR: $m" -ForegroundColor Red; exit 1 }
# (not named Sc/Icacls: in Windows PowerShell `sc` is an alias of Set-Content, and aliases win over functions)
function Invoke-Icacls([string[]]$a) { $o = & icacls.exe @a 2>&1; if ($LASTEXITCODE -ne 0) { Die "icacls $($a -join ' ') failed: $o" } }
function Invoke-ScExe([string[]]$a) { $o = & sc.exe @a 2>&1; if ($LASTEXITCODE -ne 0) { Die "sc.exe $($a -join ' ') failed: $o" }; $o }
function Reset-ChildAcls($dir) {   # children take the directory's inheritable ACL; the directory's own ACL is kept
    Get-ChildItem -Force $dir | ForEach-Object { Invoke-Icacls @($_.FullName, "/reset", "/t", "/c", "/q") }
}

# ---------------------------------------------------------------- checks
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Die "run from an elevated PowerShell (Run as administrator)"
}
$Server = $Server.TrimEnd("/")
if ($Server -notmatch '^https://') { Die "-Server must be an https:// URL" }
if ($PSVersionTable.PSEdition -ne "Desktop") { Die "run from Windows PowerShell 5.1 (powershell.exe): PowerShell 7 cannot pin the BenchLab CA" }
$FromRelease = $BundleSha256 -like "*@@*"
if ($FromRelease -and -not $Upgrade) { Die "this installer must be downloaded from the BenchLab server (an installed copy can only -Upgrade)" }
if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -ne "AMD64") { Die "64-bit x86 Windows is required" }
$os = Get-CimInstance Win32_OperatingSystem
if ([int]$os.BuildNumber -lt 17763) { Die "Windows 10 1809 / Server 2019 (build 17763) or newer is required" }
if ([Environment]::ProcessorCount -gt 64) { Die "more than 64 logical processors (several processor groups) is not supported yet" }
if (-not $Class) {
    $cs = Get-CimInstance Win32_ComputerSystem
    if ("$($cs.Manufacturer) $($cs.Model)" -match 'Virtual Machine|VMware|KVM|QEMU|VirtualBox|Xen|Parallels') { $Class = "vm" }
    elseif ($os.ProductType -ne 1) { $Class = "physical" }       # Windows Server: assume a production machine
    else { $Class = "standalone" }
}
Say "$($os.Caption) build $($os.BuildNumber), policy class '$Class'"

# ---------------------------------------------------------------- TLS (verified from the first request)
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
New-Item -ItemType Directory -Force -Path $Etc | Out-Null
if ($CaFile) {
    if (-not (Test-Path $CaFile) -or -not ((Get-Content -Raw $CaFile) -match "BEGIN CERTIFICATE")) { Die "CA file $CaFile is not a PEM certificate" }
    Copy-Item -Force $CaFile (Join-Path $Etc "ca.pem.new")
    Move-Item -Force (Join-Path $Etc "ca.pem.new") (Join-Path $Etc "ca.pem")
}
$CaPem = Join-Path $Etc "ca.pem"
$Pin = $null
if (Test-Path $CaPem) {
    # Pin: the server's certificate must be valid for the host name and chain, through the intermediates it sends, to
    # this CA (system roots alone are not enough). Same check as the bootstrap command: agent/windows/tlspin.cs, kept
    # identical by the tests. The type name carries a digest of the source, so another loaded version is never reused.
    $PinSource = @'
using System;
using System.Net;
using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;

// Pinned TLS verification for Windows PowerShell 5.1 (Invoke-WebRequest goes through ServicePointManager). The server
// is accepted only if the platform found its certificate valid for the host name and the certificate chains to exactly
// one of the pinned CA certificates. The Windows bootstrap command (benchlab/hosts.py) and install.ps1 embed this
// file verbatim; tests keep the copies identical. It must stay C# 5 (the compiler Add-Type uses in Windows PowerShell).
// RbTlsPin is renamed per definition by the embedders, so a session that loaded an older version never reuses it.
public static class RbTlsPin {
    public static X509Certificate2Collection Anchors;
    public static string Failure;

    public static void Enable(string pem) {
        Anchors = ParsePem(pem);
        Failure = null;
        ServicePointManager.ServerCertificateValidationCallback = Check;
    }

    public static void Disable() {
        ServicePointManager.ServerCertificateValidationCallback = null;
    }

    public static X509Certificate2Collection ParsePem(string pem) {
        const string Begin = "-----BEGIN CERTIFICATE-----";
        const string End = "-----END CERTIFICATE-----";
        var certs = new X509Certificate2Collection();
        int at = 0;
        while (true) {
            int b = pem.IndexOf(Begin, at, StringComparison.Ordinal);
            if (b < 0) break;
            b += Begin.Length;
            int e = pem.IndexOf(End, b, StringComparison.Ordinal);
            if (e < 0) throw new ArgumentException("unterminated PEM certificate");
            var b64 = pem.Substring(b, e - b).Replace("\r", "").Replace("\n", "").Replace(" ", "").Replace("\t", "");
            certs.Add(new X509Certificate2(Convert.FromBase64String(b64)));
            at = e + End.Length;
        }
        if (certs.Count == 0) throw new ArgumentException("no PEM certificate in the CA file");
        return certs;
    }

    public static bool Check(object sender, X509Certificate certificate, X509Chain chain, SslPolicyErrors errors) {
        try {
            Failure = Evaluate(certificate, chain, errors, Anchors);
        } catch (Exception ex) {
            Failure = "the certificate check failed: " + ex.Message;
        }
        return Failure == null;
    }

    // null when the server is acceptable, otherwise the reason it is not.
    public static string Evaluate(X509Certificate certificate, X509Chain presented, SslPolicyErrors errors,
                                  X509Certificate2Collection anchors) {
        if (certificate == null || (errors & SslPolicyErrors.RemoteCertificateNotAvailable) != 0)
            return "the server sent no certificate";
        if ((errors & SslPolicyErrors.RemoteCertificateNameMismatch) != 0)
            return "the server certificate is not valid for this host name";
        if (anchors == null || anchors.Count == 0) return "no CA certificate is pinned";
        var leaf = new X509Certificate2(certificate);
        var ch = new X509Chain();
        ch.ChainPolicy.RevocationMode = X509RevocationMode.NoCheck;
        // A chain to the pin must also be authorised for TLS server authentication.
        ch.ChainPolicy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.1"));
        ch.ChainPolicy.VerificationFlags = X509VerificationFlags.NoFlag;   // statuses are judged below
        ch.ChainPolicy.ExtraStore.AddRange(anchors);
        // The intermediates the server sent. A new chain does not reliably see them, and a machine that has never
        // trusted this PKI has no other copy of the issuing CA. They are only candidates: the chain must still end at
        // a pinned certificate, and every signature on the way is checked.
        if (presented != null) {
            foreach (X509ChainElement el in presented.ChainElements) ch.ChainPolicy.ExtraStore.Add(el.Certificate);
            ch.ChainPolicy.ExtraStore.AddRange(presented.ChainPolicy.ExtraStore);
        }
        ch.Build(leaf);
        foreach (X509ChainStatus s in ch.ChainStatus) {
            // UntrustedRoot is expected: the pinned CA need not be in the Windows trust store.
            if (s.Status == X509ChainStatusFlags.NoError || s.Status == X509ChainStatusFlags.UntrustedRoot) continue;
            return "certificate chain: " + s.Status + " (" + (s.StatusInformation ?? "").Trim() + "); server certificate '"
                + leaf.Subject + "' issued by '" + leaf.Issuer + "', valid " + leaf.NotBefore.ToUniversalTime().ToString("u")
                + " to " + leaf.NotAfter.ToUniversalTime().ToString("u") + "; this computer's clock reads "
                + DateTime.UtcNow.ToString("u");
        }
        if (ch.ChainElements.Count == 0) return "no certificate chain could be built";
        var top = ch.ChainElements[ch.ChainElements.Count - 1].Certificate;
        foreach (X509Certificate2 a in anchors) {
            if (Same(top, a)) return null;
        }
        return "the certificate chain ends at '" + top.Subject + "' (SHA-1 " + top.Thumbprint + "), not at the pinned CA";
    }

    static bool Same(X509Certificate2 x, X509Certificate2 y) {
        byte[] a = x.RawData, b = y.RawData;
        if (a.Length != b.Length) return false;
        for (int i = 0; i < a.Length; i++) if (a[i] != b[i]) return false;
        return true;
    }
}
'@
    $PinDigest = -join ([Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($PinSource)) |
        Select-Object -First 6 | ForEach-Object { $_.ToString("x2") })
    $PinName = "RbTlsPin$PinDigest"
    if (-not ($PinName -as [type])) { Add-Type -TypeDefinition ($PinSource -replace '\bRbTlsPin\b', $PinName) }
    $Pin = $PinName -as [type]
    $PinPem = Get-Content -Raw $CaPem
    try { $null = $Pin::ParsePem($PinPem) } catch { Die "CA file $CaPem is not a usable PEM certificate: $($_.Exception.Message)" }
    Say "TLS pinned to the CA in $CaPem"
}
# Every request to the server goes through here: pinned while it runs, the reason reported if the pin refuses it.
function Invoke-Server([scriptblock]$Request) {
    if ($Pin) { $Pin::Enable($PinPem) }
    try { & $Request }
    catch {
        if ($Pin -and $Pin::Failure) { Die "TLS verification of $Server failed: $($Pin::Failure)" }
        throw
    }
    finally { if ($Pin) { $Pin::Disable() } }
}
function Fetch($path, $out) { Invoke-Server { Invoke-WebRequest -UseBasicParsing -Uri "$Server$path" -OutFile $out -TimeoutSec 300 } }
if ($FromRelease) {
    $m = Invoke-Server { Invoke-RestMethod -UseBasicParsing -Uri "$Server/agent/manifest-win64.json" -TimeoutSec 60 }
    if ($m.sha256 -notmatch '^[0-9a-f]{64}$' -or $m.file -notmatch '^rizobench-agent-win64-[0-9A-Za-z.\-]+\.zip$' -or $m.version -notmatch '^[0-9A-Za-z.\-]+$') {
        Die "the server's win64 manifest is malformed"
    }
    $BundleSha256, $BundleFile, $AgentVersion = $m.sha256, $m.file, $m.version
    Say "server offers agent $AgentVersion ($($BundleSha256.Substring(0, 12)))"
}

# ---------------------------------------------------------------- upgrade guard
$svc = Get-Service -Name $SvcName -ErrorAction SilentlyContinue
if ($Upgrade) {
    if (-not $svc -or -not (Test-Path (Join-Path $Prefix "current"))) { Die "no existing installation to upgrade" }
    $sj = Join-Path $State "state.json"
    if (-not $Force -and (Test-Path $sj) -and ((Get-Content -Raw $sj) -match '"current_job":\s*\{')) {
        Die "a benchmark job is running; wait for it to finish (or re-run with -Force to interrupt it)"
    }
}

# ---------------------------------------------------------------- bundle: download, verify checksum, unpack
$Tmp = Join-Path ([IO.Path]::GetTempPath()) ("rizobench-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $Tmp | Out-Null
try {
    $Rel = Join-Path $Prefix ("releases\" + $AgentVersion + "-" + $BundleSha256.Substring(0, 12))
    if (-not (Test-Path (Join-Path $Rel "bin\rizobench-svc.exe"))) {
        Say "downloading agent $AgentVersion"
        $zip = Join-Path $Tmp $BundleFile
        Fetch "/agent/bundle/$BundleFile" $zip
        $got = (Get-FileHash -Algorithm SHA256 $zip).Hash.ToLower()
        if ($got -ne $BundleSha256) { Die "bundle checksum mismatch ($got): refusing to install" }
        New-Item -ItemType Directory -Force -Path (Join-Path $Prefix "releases") | Out-Null
        if (Test-Path "$Rel.tmp") { Remove-Item -Recurse -Force "$Rel.tmp" }
        Expand-Archive -Path $zip -DestinationPath "$Rel.tmp"
        Get-ChildItem -Recurse -File "$Rel.tmp" | Unblock-File
        if (Test-Path $Rel) { Remove-Item -Recurse -Force $Rel }
        Move-Item "$Rel.tmp" $Rel
    }
    $Py = Join-Path $Rel "python\python.exe"
    function Agent([string[]]$a) { & $Py -I -m rizobench_agent @a }

    # ---------------------------------------------------------------- service (created before ACLs so its SID resolves)
    $bin = Join-Path $Prefix "current\bin\rizobench-svc.exe"
    if ($svc) {
        if ($svc.Status -ne "Stopped") { Say "stopping $SvcName"; Stop-Service -Name $SvcName -Force; (Get-Service $SvcName).WaitForStatus("Stopped", "00:01:00") }
        Invoke-ScExe @("config", $SvcName, "obj=", $SvcAccount, "start=", "delayed-auto") | Out-Null
    } else {
        Invoke-ScExe @("create", $SvcName, "binPath=", $bin, "obj=", $SvcAccount, "start=", "delayed-auto", "DisplayName=", "Rizo BenchLab agent") | Out-Null
        Say "created service $SvcName ($SvcAccount)"
    }
    # Quoted image path written directly: native-argument quoting differs between PowerShell versions, and an unquoted
    # path under "Program Files" would be an unquoted-service-path weakness.
    Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Services\$SvcName" -Name ImagePath -Value ('"' + $bin + '"') -Type ExpandString
    Invoke-ScExe @("description", $SvcName, "Rizo BenchLab benchmark agent: runs only the fixed benchmark catalogue on request from $Server, within the local policy in $Etc\policy.conf.") | Out-Null
    # Crash (not a clean stop) -> restart after 60 s; the service host already restarts the agent itself with back-off.
    Invoke-ScExe @("failure", $SvcName, "reset=", "86400", "actions=", "restart/60000/restart/60000/restart/300000") | Out-Null
    Invoke-ScExe @("sidtype", $SvcName, "unrestricted") | Out-Null
    $sid = (New-Object Security.Principal.NTAccount $SvcAccount).Translate([Security.Principal.SecurityIdentifier]).Value

    # ---------------------------------------------------------------- large pages (owner opt-in)
    $lpMarker = Join-Path $Etc "large-pages.granted"
    if (-not ("RbLsa" -as [type])) {
        Add-Type -TypeDefinition @"
using System; using System.Runtime.InteropServices; using System.Security.Principal;
public static class RbLsa {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)] struct LSA_UNICODE_STRING { public ushort Length, MaximumLength; public string Buffer; }
    [StructLayout(LayoutKind.Sequential)] struct LSA_OBJECT_ATTRIBUTES { public int Length; public IntPtr a, b; public int c; public IntPtr d, e; }
    [DllImport("advapi32.dll")] static extern uint LsaOpenPolicy(IntPtr sys, ref LSA_OBJECT_ATTRIBUTES oa, int access, out IntPtr h);
    [DllImport("advapi32.dll")] static extern uint LsaAddAccountRights(IntPtr h, byte[] sid, LSA_UNICODE_STRING[] r, int n);
    [DllImport("advapi32.dll")] static extern uint LsaRemoveAccountRights(IntPtr h, byte[] sid, bool all, LSA_UNICODE_STRING[] r, int n);
    [DllImport("advapi32.dll")] static extern uint LsaClose(IntPtr h);
    [DllImport("advapi32.dll")] static extern int LsaNtStatusToWinError(uint s);
    static void Do(string sidStr, string right, bool add) {
        var oa = new LSA_OBJECT_ATTRIBUTES(); IntPtr h;
        uint st = LsaOpenPolicy(IntPtr.Zero, ref oa, 0x00000800 | 0x00000010, out h);
        if (st != 0) throw new System.ComponentModel.Win32Exception(LsaNtStatusToWinError(st));
        try {
            var s = new SecurityIdentifier(sidStr); var b = new byte[s.BinaryLength]; s.GetBinaryForm(b, 0);
            var r = new LSA_UNICODE_STRING[] { new LSA_UNICODE_STRING { Buffer = right, Length = (ushort)(right.Length * 2), MaximumLength = (ushort)(right.Length * 2 + 2) } };
            st = add ? LsaAddAccountRights(h, b, r, 1) : LsaRemoveAccountRights(h, b, false, r, 1);
            if (st != 0 && st != 0xC0000034) throw new System.ComponentModel.Win32Exception(LsaNtStatusToWinError(st));
        } finally { LsaClose(h); }
    }
    public static void Grant(string sid, string right) { Do(sid, right, true); }
    public static void Revoke(string sid, string right) { Do(sid, right, false); }
}
"@
    }
    $privs = "SeChangeNotifyPrivilege"
    if ($EnableLargePages) {
        [RbLsa]::Grant($sid, "SeLockMemoryPrivilege")
        Set-Content -Path $lpMarker -Value "SeLockMemoryPrivilege granted to $SvcAccount ($sid) by install.ps1 on $(Get-Date -Format s); uninstall.ps1 revokes it." -Encoding ASCII
        Say "granted SeLockMemoryPrivilege to $SvcAccount (large-page latency pass enabled)"
    }
    if (Test-Path $lpMarker) { $privs += "/SeLockMemoryPrivilege" }
    # Required privileges: the service token is stripped of everything not listed here.
    Invoke-ScExe @("privs", $SvcName, $privs) | Out-Null

    # ---------------------------------------------------------------- directories and ACLs (inheritance removed)
    foreach ($d in @($Prefix, $Data, $Etc, $State, (Join-Path $State "spool"), (Join-Path $State "logs"), $Scratch)) {
        New-Item -ItemType Directory -Force -Path $d | Out-Null
    }
    $adm = "*S-1-5-32-544:(OI)(CI)F"; $sys = "*S-1-5-18:(OI)(CI)F"
    Invoke-Icacls @($Prefix, "/inheritance:r", "/grant:r", $adm, $sys, "*S-1-5-32-545:(OI)(CI)RX", "*$($sid):(OI)(CI)RX", "/q")
    Invoke-Icacls @($Data, "/inheritance:r", "/grant:r", $adm, $sys, "*$($sid):RX", "/q")
    Invoke-Icacls @($Etc, "/inheritance:r", "/grant:r", $adm, $sys, "*$($sid):(OI)(CI)RX", "/q")
    Invoke-Icacls @($State, "/inheritance:r", "/grant:r", $adm, $sys, "*$($sid):(OI)(CI)M", "/q")
    Reset-ChildAcls $State                                    # existing files take the directory's ACL (no stray grants)
    Invoke-Icacls @($Scratch, "/inheritance:r", "/grant:r", $adm, $sys, "*$($sid):(OI)(CI)M", "/q")

    # ---------------------------------------------------------------- policy
    $Policy = Join-Path $Etc "policy.conf"
    if (-not (Test-Path $Policy)) {
        $text = & $Py -I -c "from rizobench_agent.policy import render_default; print(render_default('$Class'), end='')"
        if ($LASTEXITCODE -ne 0) { Die "could not render the default policy" }
        [IO.File]::WriteAllText($Policy, (($text -join "`r`n") + "`r`n"), (New-Object Text.UTF8Encoding $false))
        Say "wrote default local safety policy $Policy (class $Class)"
    } else {
        Say "keeping existing local policy $Policy"
    }
    $dirs = Agent @("policy-check")
    if ($LASTEXITCODE -ne 0) { Die "local policy is invalid; fix $Policy and re-run" }
    foreach ($d in $dirs) {
        if (-not $d) { continue }
        New-Item -ItemType Directory -Force -Path $d | Out-Null
        if ($d -ne $Scratch) { Invoke-Icacls @($d, "/grant", "*$($sid):(OI)(CI)M", "/q") }
    }

    # ---------------------------------------------------------------- activate release
    $cur = Join-Path $Prefix "current"
    if (Test-Path $cur) {
        if (-not ((Get-Item -Force $cur).Attributes -band [IO.FileAttributes]::ReparsePoint)) { Die "$cur exists and is not a junction" }
        [IO.Directory]::Delete($cur, $false)                  # RemoveDirectory on a junction removes the link only
    }
    New-Item -ItemType Junction -Path $cur -Target $Rel | Out-Null
    # Keep the two newest releases for rollback.
    Get-ChildItem -Directory (Join-Path $Prefix "releases") | Where-Object { $_.Name -notlike "*.tmp" } |
        Sort-Object LastWriteTime -Descending | Select-Object -Skip 2 |
        Where-Object { $_.FullName -ne $Rel } | ForEach-Object { Remove-Item -Recurse -Force $_.FullName }

    # ---------------------------------------------------------------- enrolment
    $cred = Join-Path $State "credential.json"
    if ($Upgrade) {
        Say "upgrading to $AgentVersion"
    } elseif ((Test-Path $cred) -and -not $TokenFile) {
        Say "already enrolled; keeping the existing identity"
    } else {
        if (-not $TokenFile -or -not (Test-Path $TokenFile)) { Die "an enrolment token is required (-TokenFile)" }
        $tok = Join-Path $State ".enroll-token"
        Copy-Item -Force $TokenFile $tok
        $a = @("enroll", "--server", $Server, "--token-file", $tok)
        if (Test-Path $CaPem) { $a += @("--ca", $CaPem) }
        if (Test-Path $cred) { $a += "--force" }
        Agent $a
        $rc = $LASTEXITCODE
        Remove-Item -Force $tok -ErrorAction SilentlyContinue
        if ($rc -ne 0) { Die "enrolment failed" }
        Reset-ChildAcls $State
    }

    Start-Service -Name $SvcName
    $st = Agent @("status", "--wait-heartbeat", "60")
    if ($LASTEXITCODE -eq 0) {
        Say "agent $AgentVersion is running and connected to $Server"
    } else {
        $st | Write-Host
        $log = Join-Path $State "logs\agent.log"
        if (Test-Path $log) { Get-Content -Tail 20 $log | Write-Host }
        Die "agent installed but no heartbeat within 60 s (see above)"
    }
    Say "done. No benchmark has been run; start one from the BenchLab Run page. Local policy: $Policy"
} finally {
    Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue
}
