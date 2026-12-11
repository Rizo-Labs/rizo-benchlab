using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;

// Windows self-test of the TLS pin (tlspin.cs), compiled together with it by `benchlab windows-tls-check`. It needs no
// enrolment token and changes nothing on the machine: RunFixtures() checks the pin against a throwaway PKI generated in
// memory (.NET Framework 4.7.2+), and Probe() records how the pre-fix and corrected checks judge the live server.
// C# 5 only, like tlspin.cs.
public static class RbTlsPinSelfTest {
    public static X509Certificate2Collection Anchors;
    public static bool Ran;
    public static string Old, New, Sent;
    public static string[] SentSubjects = new string[0];
    public static SslPolicyErrors Errors;

    public static void EnableProbe() {
        Ran = false;
        ServicePointManager.ServerCertificateValidationCallback = Probe;
    }

    public static bool Probe(object sender, X509Certificate certificate, X509Chain chain, SslPolicyErrors errors) {
        Ran = true;
        Errors = errors;
        try {
            var sent = new List<string>();
            if (chain != null) {
                foreach (X509ChainElement el in chain.ChainElements) sent.Add(el.Certificate.Subject);
            }
            SentSubjects = sent.ToArray();
            Sent = string.Join(" | ", sent.ToArray()) + (chain == null ? "" : " (" + chain.ChainPolicy.ExtraStore.Count + " certificate(s) in the handshake)");
            if (certificate == null) { Old = "no certificate"; }
            else if ((errors & (SslPolicyErrors.RemoteCertificateNameMismatch | SslPolicyErrors.RemoteCertificateNotAvailable)) != 0) {
                Old = "name mismatch or no certificate";
            } else {
                Old = PreFix(new X509Certificate2(certificate), Anchors[0]);
            }
            New = RbTlsPin.Evaluate(certificate, chain, errors, Anchors);
        } catch (Exception ex) {
            New = "the self-test probe failed: " + ex.Message;
        }
        return New == null;
    }

    // The check shipped before the fix, verbatim apart from reporting why it refused.
    public static string PreFix(X509Certificate2 leaf, X509Certificate2 ca) {
        var ch = new X509Chain();
        ch.ChainPolicy.RevocationMode = X509RevocationMode.NoCheck;
        ch.ChainPolicy.VerificationFlags = X509VerificationFlags.AllowUnknownCertificateAuthority;
        ch.ChainPolicy.ExtraStore.Add(ca);
        bool built = ch.Build(leaf);
        var st = new List<string>();
        foreach (X509ChainStatus s in ch.ChainStatus) st.Add(s.Status.ToString());
        string status = st.Count == 0 ? "no chain errors" : string.Join(", ", st.ToArray());
        if (!built) return "chain build failed: " + status;
        var top = ch.ChainElements[ch.ChainElements.Count - 1].Certificate;
        if (top.Thumbprint != ca.Thumbprint) return "chain ends at '" + top.Subject + "' (" + status + ")";
        return null;
    }

    static byte[] Serial() {
        var b = new byte[16];
        using (var rng = RandomNumberGenerator.Create()) rng.GetBytes(b);
        b[0] &= 0x7f;
        return b;
    }

    static X509Certificate2 Ca(string cn, X509Certificate2 issuer, int pathLen, DateTimeOffset nb, DateTimeOffset na) {
        var key = ECDsa.Create(ECCurve.NamedCurves.nistP256);
        var req = new CertificateRequest("CN=" + cn, key, HashAlgorithmName.SHA256);
        req.CertificateExtensions.Add(new X509BasicConstraintsExtension(true, true, pathLen, true));
        req.CertificateExtensions.Add(new X509KeyUsageExtension(X509KeyUsageFlags.KeyCertSign | X509KeyUsageFlags.CrlSign, true));
        req.CertificateExtensions.Add(new X509SubjectKeyIdentifierExtension(req.PublicKey, false));
        if (issuer == null) return req.CreateSelfSigned(nb, na);
        return req.Create(issuer, nb, na, Serial()).CopyWithPrivateKey(key);
    }

    static X509Certificate2 Leaf(string dns, X509Certificate2 issuer, DateTimeOffset nb, DateTimeOffset na, string usage = "1.3.6.1.5.5.7.3.1") {
        var key = ECDsa.Create(ECCurve.NamedCurves.nistP256);
        var req = new CertificateRequest("CN=" + dns, key, HashAlgorithmName.SHA256);
        req.CertificateExtensions.Add(new X509BasicConstraintsExtension(false, false, 0, true));
        req.CertificateExtensions.Add(new X509KeyUsageExtension(X509KeyUsageFlags.DigitalSignature, true));
        var eku = new OidCollection();
        eku.Add(new Oid(usage));
        req.CertificateExtensions.Add(new X509EnhancedKeyUsageExtension(eku, false));
        var san = new SubjectAlternativeNameBuilder();
        san.AddDnsName(dns);
        req.CertificateExtensions.Add(san.Build());
        return Pub(req.Create(issuer, nb, na, Serial()));
    }

    // Public part only, in a store of its own: like a certificate from the wire, with no sibling certificates.
    static X509Certificate2 Pub(X509Certificate2 c) { return new X509Certificate2(c.RawData); }

    static X509Chain Handshake(params X509Certificate2[] certs) {
        var ch = new X509Chain();
        foreach (var c in certs) ch.ChainPolicy.ExtraStore.Add(Pub(c));
        return ch;
    }

    static X509Certificate2Collection Pin(params X509Certificate2[] certs) {
        var col = new X509Certificate2Collection();
        foreach (var c in certs) col.Add(Pub(c));
        return col;
    }

    static void Expect(List<string> o, ref int failed, string what, string verdict, bool accept) {
        bool ok = accept ? verdict == null : verdict != null;
        if (!ok) failed++;
        o.Add((ok ? "  PASS  " : "  FAIL  ") + what + (verdict == null ? " -> accepted" : " -> rejected: " + verdict));
    }

    public static string[] RunFixtures() {
        var o = new List<string>();
        int failed = 0;
        var now = DateTimeOffset.UtcNow;
        var rootA = Ca("BenchLab self-test root A", null, 1, now.AddDays(-30), now.AddYears(5));
        var issA = Ca("BenchLab self-test issuing A", rootA, 0, now.AddDays(-20), now.AddYears(4));
        var leafA = Leaf("selftest.benchlab.invalid", issA, now.AddDays(-10), now.AddYears(1));
        var clientOnly = Leaf("selftest.benchlab.invalid", issA, now.AddDays(-10), now.AddYears(1), "1.3.6.1.5.5.7.3.2");
        var expired = Leaf("selftest.benchlab.invalid", issA, now.AddDays(-15), now.AddDays(-1));
        var rootB = Ca("BenchLab self-test root B", null, 1, now.AddDays(-30), now.AddYears(5));
        var issB = Ca("BenchLab self-test issuing B", rootB, 0, now.AddDays(-20), now.AddYears(4));
        var leafB = Leaf("selftest.benchlab.invalid", issB, now.AddDays(-10), now.AddYears(1));
        // Same names as root A and its issuing CA, different keys: a forgery that only a name comparison would accept.
        var fakeRoot = Ca("BenchLab self-test root A", null, 1, now.AddDays(-30), now.AddYears(5));
        var fakeIss = Ca("BenchLab self-test issuing A", fakeRoot, 0, now.AddDays(-20), now.AddYears(4));
        var fakeLeaf = Leaf("selftest.benchlab.invalid", fakeIss, now.AddDays(-10), now.AddYears(1));
        var pinA = Pin(rootA);
        var chainErr = SslPolicyErrors.RemoteCertificateChainErrors;   // how Windows reports a root it does not trust

        o.Add("Fixture checks (throwaway in-memory PKI):");
        Expect(o, ref failed, "server sends leaf + issuing CA, root pinned", RbTlsPin.Evaluate(leafA, Handshake(issA), chainErr, pinA), true);
        Expect(o, ref failed, "same, Windows reporting no policy errors", RbTlsPin.Evaluate(leafA, Handshake(issA), SslPolicyErrors.None, pinA), true);
        Expect(o, ref failed, "server omits the issuing CA", RbTlsPin.Evaluate(leafA, Handshake(), chainErr, pinA), false);
        Expect(o, ref failed, "chain to a different root", RbTlsPin.Evaluate(leafB, Handshake(issB, rootB), chainErr, pinA), false);
        Expect(o, ref failed, "right chain, wrong root pinned", RbTlsPin.Evaluate(leafA, Handshake(issA), chainErr, Pin(rootB)), false);
        Expect(o, ref failed, "look-alike root with the pinned root's name", RbTlsPin.Evaluate(fakeLeaf, Handshake(fakeIss, fakeRoot), chainErr, pinA), false);
        Expect(o, ref failed, "look-alike chain, server also sends the real root", RbTlsPin.Evaluate(fakeLeaf, Handshake(fakeIss, rootA), chainErr, pinA), false);
        Expect(o, ref failed, "client authentication only certificate", RbTlsPin.Evaluate(clientOnly, Handshake(issA), chainErr, pinA), false);
        Expect(o, ref failed, "expired server certificate", RbTlsPin.Evaluate(expired, Handshake(issA), chainErr, pinA), false);
        Expect(o, ref failed, "certificate not valid for the host name", RbTlsPin.Evaluate(leafA, Handshake(issA), chainErr | SslPolicyErrors.RemoteCertificateNameMismatch, pinA), false);
        Expect(o, ref failed, "no server certificate", RbTlsPin.Evaluate(null, null, SslPolicyErrors.RemoteCertificateNotAvailable, pinA), false);
        Expect(o, ref failed, "nothing pinned", RbTlsPin.Evaluate(leafA, Handshake(issA), chainErr, new X509Certificate2Collection()), false);
        Expect(o, ref failed, "CA file holding two certificates (B, then A)", RbTlsPin.Evaluate(leafA, Handshake(issA), chainErr, Pin(rootB, rootA)), true);
        string pemErr = null;
        try { RbTlsPin.ParsePem("not a certificate"); } catch (ArgumentException ex) { pemErr = ex.Message; }
        Expect(o, ref failed, "CA text without a certificate is refused", pemErr, false);
        string preFix = PreFix(leafA, Pub(rootA));
        o.Add("  INFO  pre-fix check, leaf + issuing CA from the handshake, root pinned -> "
              + (preFix == null ? "accepted" : "rejected: " + preFix));
        o.Add(failed == 0 ? "Fixture checks: all passed" : "Fixture checks: " + failed + " FAILED");
        return o.ToArray();
    }
}
