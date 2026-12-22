"""Ephemeral user-space TLS certificate generator for the local loopback test proxy.

All keys and certificates are generated fresh per test run strictly inside the
caller's temporary `state_dir` and passed to child processes via standard user-space
env vars (`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`).
Nothing is ever installed into OS trust stores or `/etc/hosts`.

Uses `cryptography` when available, with a zero-dependency `openssl` CLI fallback
so airgapped/staging runners with no PyPI access work seamlessly.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import shutil
import ssl
import subprocess
import tempfile
import threading
from pathlib import Path


def _system_ca_bundle_bytes() -> bytes:
    try:
        import certifi

        return Path(certifi.where()).read_bytes()
    except Exception:
        pass
    for candidate in (
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/ssl/cert.pem",
        "/etc/pki/tls/certs/ca-bundle.crt",
    ):
        p = Path(candidate)
        if p.is_file():
            try:
                return p.read_bytes()
            except OSError:
                continue
    return b""


class EphemeralLoopbackTls:
    """Per-run ephemeral CA + cached per-hostname TLS server contexts for CONNECT tunneling."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.ca_cert_path = self.state_dir / "ephemeral-ca.pem"
        self.ca_key_path = self.state_dir / "ephemeral-ca-key.pem"
        self.ca_bundle_path = self.state_dir / "ephemeral-ca-bundle.pem"
        self._leaf_dir = self.state_dir / "leaf-certs"
        self._leaf_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._contexts: dict[str, ssl.SSLContext] = {}
        self._use_cryptography = False
        self._ca_key: object = None
        self._ca_cert: object = None
        self.ca_spki_sha256 = ""

        try:
            self._init_with_cryptography()
            self._use_cryptography = True
        except ImportError:
            self._init_with_openssl()

        ca_pem = self.ca_cert_path.read_bytes()
        bundle_parts = [ca_pem]
        sys_bundle = _system_ca_bundle_bytes()
        if sys_bundle:
            bundle_parts.append(sys_bundle)
        self.ca_bundle_path.write_bytes(b"\n".join(bundle_parts))

    def _init_with_cryptography(self) -> None:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.datetime.now(datetime.UTC)
        subject = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Unity Gateway Local Mock Test CA"),
                x509.NameAttribute(NameOID.COMMON_NAME, "ug-mock-loopback-ephemeral-ca"),
            ]
        )
        ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
        aki = x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski)
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(ski, critical=False)
            .add_extension(aki, critical=False)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(ca_key, hashes.SHA256())
        )
        self._ca_key = ca_key
        self._ca_cert = ca_cert
        self.ca_cert_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
        self.ca_key_path.write_bytes(
            ca_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        spki_der = ca_key.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        self.ca_spki_sha256 = base64.b64encode(hashlib.sha256(spki_der).digest()).decode("ascii")

    def _init_with_openssl(self) -> None:
        openssl = shutil.which("openssl")
        if not openssl:
            raise RuntimeError("Neither Python cryptography nor openssl CLI is available")
        cfg = self.state_dir / "ca.cnf"
        cfg.write_text(
            "[req]\n"
            "distinguished_name = dn\n"
            "x509_extensions = v3_ca\n"
            "prompt = no\n"
            "[dn]\n"
            "O = Unity Gateway Local Mock Test CA\n"
            "CN = ug-mock-loopback-ephemeral-ca\n"
            "[v3_ca]\n"
            "subjectKeyIdentifier = hash\n"
            "authorityKeyIdentifier = keyid:always,issuer\n"
            "basicConstraints = critical, CA:true, pathlen:0\n"
            "keyUsage = critical, digitalSignature, keyCertSign, cRLSign\n",
            encoding="utf-8",
        )
        subprocess.run(  # noqa: TID251
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "2",
                "-keyout",
                str(self.ca_key_path),
                "-out",
                str(self.ca_cert_path),
                "-config",
                str(cfg),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        pub = subprocess.run(  # noqa: TID251
            [openssl, "x509", "-in", str(self.ca_cert_path), "-pubkey", "-noout"],
            check=True,
            capture_output=True,
        ).stdout
        der = subprocess.run(  # noqa: TID251
            [openssl, "pkey", "-pubin", "-outform", "DER"],
            input=pub,
            check=True,
            capture_output=True,
        ).stdout
        self.ca_spki_sha256 = base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")

    def _mint_leaf_cryptography(self, hostname: str) -> Path:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        ca_key = self._ca_key
        ca_cert = self._ca_cert
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.datetime.now(datetime.UTC)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
        ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())  # type: ignore[union-attr]
        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_cert.subject)  # type: ignore[union-attr]
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
                critical=False,
            )
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(hostname)]),
                critical=False,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())  # type: ignore[arg-type]
        )
        cert_pem = leaf_cert.public_bytes(serialization.Encoding.PEM)
        key_pem = leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        with tempfile.NamedTemporaryFile(
            dir=self._leaf_dir, prefix="leaf-", suffix=".pem", delete=False
        ) as fh:
            fh.write(cert_pem)
            fh.write(key_pem)
            return Path(fh.name)

    def _mint_leaf_openssl(self, hostname: str) -> Path:
        openssl = shutil.which("openssl") or "openssl"
        safe = "".join(c if c.isalnum() or c in ".-" else "_" for c in hostname)
        key_p = self._leaf_dir / f"{safe}.key.pem"
        csr_p = self._leaf_dir / f"{safe}.csr.pem"
        crt_p = self._leaf_dir / f"{safe}.crt.pem"
        ext_p = self._leaf_dir / f"{safe}.ext.cnf"
        combo_p = self._leaf_dir / f"{safe}.bundle.pem"
        ext_p.write_text(
            "basicConstraints = critical, CA:FALSE\n"
            "subjectKeyIdentifier = hash\n"
            "authorityKeyIdentifier = keyid,issuer\n"
            "keyUsage = critical, digitalSignature, keyEncipherment\n"
            "extendedKeyUsage = serverAuth\n"
            f"subjectAltName = DNS:{hostname}\n",
            encoding="utf-8",
        )
        subprocess.run(  # noqa: TID251
            [
                openssl,
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key_p),
                "-out",
                str(csr_p),
                "-subj",
                f"/CN={hostname}",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(  # noqa: TID251
            [
                openssl,
                "x509",
                "-req",
                "-in",
                str(csr_p),
                "-CA",
                str(self.ca_cert_path),
                "-CAkey",
                str(self.ca_key_path),
                "-CAcreateserial",
                "-out",
                str(crt_p),
                "-days",
                "1",
                "-extfile",
                str(ext_p),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        combo_p.write_bytes(crt_p.read_bytes() + b"\n" + key_p.read_bytes())
        return combo_p

    def ssl_context_for_host(self, hostname: str) -> ssl.SSLContext:
        cleaned = hostname.strip().lower().strip("[]")
        with self._lock:
            existing = self._contexts.get(cleaned)
            if existing is not None:
                return existing
            leaf_path = (
                self._mint_leaf_cryptography(cleaned)
                if self._use_cryptography
                else self._mint_leaf_openssl(cleaned)
            )
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(leaf_path))
            self._contexts[cleaned] = ctx
            return ctx
