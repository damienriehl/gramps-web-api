"""Exercise account mail against a real SMTP peer on IPv4 loopback."""

import logging
import smtplib
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from time import monotonic

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from flask import Flask

from gramps_webapi.api.util import send_email

HOST = "smtp.example.test"
SENDER = "sender@example.test"
RECIPIENT = "recipient@example.test"
USER = "test-account"
PASSWORD = "test-passphrase"
SUBJECT = "Account mail test"
BODY = "Synthetic reset message"
CERTIFICATE_ERROR = (
    "The mail server's certificate could not be verified. No mail was sent."
)


def _certificate(name, key, issuer, now, expired=False):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    is_ca = issuer is None
    issuer_name, issuer_key = (subject, key) if is_ca else issuer
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now + timedelta(days=-1 if expired else 2))
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
    )
    if is_ca:
        cert = cert.add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, None, None),
            critical=True,
        )
    else:
        cert = cert.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False
        )
    return cert.sign(issuer_key, hashes.SHA256())


@pytest.fixture
def server_context(request, tmp_path, monkeypatch):
    """Add the test issuer to the default TLS trust store for this test."""
    kind = getattr(request, "param", "valid")
    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _certificate("Test SMTP issuer", ca_key, None, now)
    trust = tmp_path / "issuer.crt"
    trust.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SSL_CERT_FILE", str(trust))

    server_key = ec.generate_private_key(ec.SECP256R1())
    if kind == "unknown_issuer":
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca = _certificate("Other test SMTP issuer", ca_key, None, now)
    name = "other.example.test" if kind == "wrong_host" else HOST
    cert = _certificate(
        name, server_key, (ca.subject, ca_key), now, expired=kind == "expired"
    )
    cert_file = tmp_path / "server.crt"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file = tmp_path / "server-key"
    key_file.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    return context


@pytest.fixture
def send_test_mail(monkeypatch):
    """Resolve the test SMTP hostname to IPv4 without consulting DNS."""
    getaddrinfo = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        assert host == HOST
        return getaddrinfo("127.0.0.1", port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "getfqdn", lambda: "client.example.test")
    monkeypatch.setattr("gramps_webapi.api.util.config_get", lambda key: None)
    app = Flask(__name__)

    def deliver(port, implicit_tls):
        app.config.update(
            EMAIL_HOST=HOST,
            EMAIL_PORT=port,
            EMAIL_HOST_USER=USER,
            EMAIL_HOST_PASSWORD=PASSWORD,
            EMAIL_USE_SSL=implicit_tls,
            EMAIL_USE_STARTTLS=not implicit_tls,
        )
        with app.app_context():
            send_email(SUBJECT, BODY, [RECIPIENT], from_email=SENDER)

    return deliver


def _wait_for_disconnect(sock):
    """Keep the peer silent and require the client to close the connection."""
    # An encrypted client may send a ClientHello before closing.
    while sock.recv(4096):
        pass


@contextmanager
def _smtp_server(
    context, implicit_tls, *, silent_at=None, reject=None, offer_starttls=True
):
    commands = []
    messages = []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(4)

        def serve():
            peer, _ = listener.accept()
            with peer, ExitStack() as stack:
                peer.settimeout(4)

                def upgrade(sock):
                    if silent_at == "tls":
                        _wait_for_disconnect(sock)
                        return None
                    try:
                        return stack.enter_context(
                            context.wrap_socket(sock, server_side=True)
                        )
                    except ssl.SSLError:
                        # The client rejected the certificate during the handshake.
                        return None

                sock = upgrade(peer) if implicit_tls else peer
                if sock is None:
                    return
                encrypted = implicit_tls
                if silent_at == "greeting":
                    _wait_for_disconnect(sock)
                    return
                sock.sendall(b"220 smtp.example.test ready\r\n")
                reader = stack.enter_context(sock.makefile("rb"))
                while line := reader.readline():
                    command = line.split()[0].upper()
                    commands.append((encrypted, command))
                    if command == b"EHLO":
                        reply = b"250-smtp.example.test\r\n"
                        if not encrypted and offer_starttls:
                            reply += b"250-STARTTLS\r\n"
                        reply += b"250 AUTH PLAIN\r\n"
                    elif command == b"STARTTLS":
                        sock.sendall(b"220 Begin TLS\r\n")
                        reader.close()
                        sock = upgrade(sock)
                        if sock is None:
                            return
                        encrypted = True
                        reader = stack.enter_context(sock.makefile("rb"))
                        continue
                    elif command == b"AUTH":
                        if silent_at == "login":
                            _wait_for_disconnect(sock)
                            return
                        reply = (
                            b"535 Rejected\r\n" if reject == "login" else b"235 OK\r\n"
                        )
                    elif command == b"MAIL" and reject == "send":
                        reply = b"550 Rejected\r\n"
                    elif command in (b"MAIL", b"RCPT", b"RSET"):
                        reply = b"250 OK\r\n"
                    elif command == b"DATA":
                        sock.sendall(b"354 End with a dot\r\n")
                        data = bytearray()
                        for line in reader:
                            if line == b".\r\n":
                                break
                            data.extend(line)
                        else:
                            raise AssertionError("Client disconnected during DATA")
                        messages.append(bytes(data))
                        reply = b"250 Accepted\r\n"
                    elif command == b"QUIT":
                        sock.sendall(b"221 Bye\r\n")
                        return
                    else:
                        raise AssertionError(f"Unexpected SMTP command {command!r}")
                    sock.sendall(reply)

        with ThreadPoolExecutor(max_workers=1) as executor:
            finished = executor.submit(serve)
            try:
                yield listener.getsockname()[1], commands, messages
            finally:
                finished.result(timeout=5)


@pytest.fixture(params=[True, False], ids=["implicit-tls", "starttls"])
def implicit_tls(request):
    return request.param


def test_mail_delivered_with_verified_certificate(
    server_context, send_test_mail, implicit_tls
):
    with _smtp_server(server_context, implicit_tls) as (port, commands, messages):
        send_test_mail(port, implicit_tls)
    assert len(messages) == 1
    assert BODY.encode() in messages[0]
    assert (True, b"AUTH") in commands
    assert (False, b"AUTH") not in commands


@pytest.mark.parametrize(
    ("server_context", "reason"),
    [
        ("expired", "certificate has expired"),
        ("wrong_host", "hostname mismatch"),
        ("unknown_issuer", "unable to get local issuer certificate"),
    ],
    indirect=["server_context"],
)
def test_invalid_certificate_blocks_login_and_mail(
    server_context, send_test_mail, implicit_tls, reason, caplog
):
    with _smtp_server(server_context, implicit_tls) as (port, commands, messages):
        with pytest.raises(ValueError) as error:
            send_test_mail(port, implicit_tls)
    assert str(error.value) == CERTIFICATE_ERROR
    expected = [] if implicit_tls else [(False, b"EHLO"), (False, b"STARTTLS")]
    assert commands == expected
    assert not messages
    errors = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
    ]
    assert len(errors) == 1
    assert CERTIFICATE_ERROR in errors[0]
    assert reason in errors[0].lower()
    for private in (HOST, SENDER, RECIPIENT, USER, PASSWORD, SUBJECT, BODY):
        assert private not in errors[0]


@pytest.mark.parametrize("silent_at", ["greeting", "tls", "login"])
def test_silent_smtp_peer_times_out(
    server_context, send_test_mail, implicit_tls, silent_at, monkeypatch, caplog
):
    smtp_type = smtplib.SMTP_SSL if implicit_tls else smtplib.SMTP

    def short_timeout(*args, timeout, **kwargs):
        assert timeout == 10
        return smtp_type(*args, timeout=0.25, **kwargs)

    monkeypatch.setattr(smtplib, smtp_type.__name__, short_timeout)
    with _smtp_server(server_context, implicit_tls, silent_at=silent_at) as (
        port,
        _,
        messages,
    ):
        start = monotonic()
        with pytest.raises(ValueError, match="Connection attempt timed out"):
            send_test_mail(port, implicit_tls)
        assert monotonic() - start < 3
    assert "SMTP connection attempt timed out." in caplog.messages
    assert not messages


def test_missing_starttls_never_sends_cleartext_login(server_context, send_test_mail):
    with _smtp_server(server_context, False, offer_starttls=False) as (
        port,
        commands,
        messages,
    ):
        with pytest.raises(ValueError, match="Error while trying to send e-mail"):
            send_test_mail(port, False)
    assert commands == [(False, b"EHLO")]
    assert not messages


@pytest.mark.parametrize("reject", ["login", "send"])
def test_smtp_failure_closes_connection(
    server_context, send_test_mail, implicit_tls, reject
):
    with _smtp_server(server_context, implicit_tls, reject=reject) as (
        port,
        commands,
        messages,
    ):
        with pytest.raises(ValueError, match="Error while trying to send e-mail"):
            send_test_mail(port, implicit_tls)
    assert (True, b"AUTH") in commands
    assert ((True, b"MAIL") in commands) == (reject == "send")
    assert not messages
