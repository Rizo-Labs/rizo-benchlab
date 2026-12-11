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
