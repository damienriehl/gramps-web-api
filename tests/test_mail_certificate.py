"""Exercise account mail against a real SMTP peer on IPv4 loopback."""

import logging
import socket
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from celery import Celery
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from flask import Flask
from flask_jwt_extended import JWTManager

from gramps_webapi.api import tasks
from gramps_webapi.api.auth import create_reset_password_token
from gramps_webapi.api.reset_mail_state import loss_summary
from gramps_webapi.api.util import send_email
from gramps_webapi.auth import User, add_user, user_db
from gramps_webapi.auth.const import ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.config import DefaultConfig
from gramps_webapi.const import TREE_MULTI
from gramps_webapi.single_tree import init_single_tree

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
def smtp_hostname(monkeypatch):
    """Resolve the test SMTP hostname to IPv4 without consulting DNS."""
    getaddrinfo = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        assert host == HOST
        return getaddrinfo("127.0.0.1", port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "getfqdn", lambda: "client.example.test")


def _smtp_settings(port, implicit_tls):
    return {
        "EMAIL_HOST": HOST,
        "EMAIL_PORT": port,
        "EMAIL_HOST_USER": USER,
        "EMAIL_HOST_PASSWORD": PASSWORD,
        "EMAIL_USE_SSL": implicit_tls,
        "EMAIL_USE_STARTTLS": not implicit_tls,
    }


@pytest.fixture
def send_test_mail(monkeypatch, smtp_hostname):
    monkeypatch.setattr("gramps_webapi.api.util.config_get", lambda key: None)
    app = Flask(__name__)

    def deliver(port, implicit_tls):
        app.config.update(_smtp_settings(port, implicit_tls))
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
    context,
    implicit_tls,
    *,
    silent_at=None,
    trickle_at=None,
    reject=None,
    reject_reply=b"Rejected",
    quit_outcome=None,
    offer_starttls=True,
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

                def reply_slowly(reply):
                    try:
                        for byte in reply:
                            sock.sendall(bytes([byte]))
                            sleep(0.06)
                    except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                        return
                    _wait_for_disconnect(sock)

                encrypted = implicit_tls
                if silent_at == "greeting":
                    _wait_for_disconnect(sock)
                    return
                greeting = b"220 smtp.example.test ready\r\n"
                if trickle_at == "greeting":
                    reply_slowly(greeting)
                    return
                sock.sendall(greeting)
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
                            b"535 " + reject_reply + b"\r\n"
                            if reject == "login"
                            else b"235 OK\r\n"
                        )
                    elif command == b"MAIL" and reject == "send":
                        reply = b"550 " + reject_reply + b"\r\n"
                    elif command == b"RCPT" and reject == "recipient":
                        reply = b"550 " + reject_reply + b"\r\n"
                    elif command == b"RCPT" and reject == "temporary":
                        reply = b"450 Try later\r\n"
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
                        if reject == "data":
                            sock.sendall(b"554 " + reject_reply + b"\r\n")
                            continue
                        messages.append(bytes(data))
                        reply = b"250 Accepted\r\n"
                        if trickle_at == "data":
                            reply_slowly(reply)
                            return
                    elif command == b"QUIT":
                        if quit_outcome == "hang":
                            _wait_for_disconnect(sock)
                        elif quit_outcome == "error":
                            sock.sendall(b"500 QUIT refused\r\n")
                        elif quit_outcome != "drop":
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


@pytest.fixture
def mail_task_app(smtp_hostname):
    app = Flask(__name__)
    app.config.from_object(DefaultConfig)
    app.config.update(
        SECRET_KEY="Synthetic test key, never used outside this test.",
        TREE=TREE_MULTI,
        SQLALCHEMY_DATABASE_URI="sqlite://",
        DEFAULT_FROM_EMAIL=SENDER,
        BASE_URL="https://family.example.test",
        CELERY_CONFIG={"broker_url": "memory://"},
    )
    JWTManager(app)
    user_db.init_app(app)
    init_single_tree(app)
    with app.app_context():
        user_db.create_all()
        add_user(USER, PASSWORD, email=RECIPIENT, role=ROLE_MEMBER, tree="test-tree")
        add_user(
            "test-owner",
            PASSWORD,
            email="owner@example.test",
            role=ROLE_OWNER,
            tree="test-tree",
        )
    return app


@pytest.fixture
def eager_celery():
    with Celery(
        broker="memory://", backend="cache+memory://", set_as_current=False
    ) as celery:
        celery.conf.update(
            task_always_eager=True,
            task_store_eager_result=True,
            task_store_errors_even_if_ignored=True,
            result_extended=True,
        )

        @celery.task
        def backend_probe(marker):
            return marker

        result = backend_probe.apply_async(args=["backend probe"])
        assert celery.backend.get_task_meta(result.id)["result"] == "backend probe"
        yield celery


@pytest.mark.parametrize("quit_outcome", ["hang", "drop", "error"])
def test_accepted_reset_mail_survives_quit_failure(
    server_context, mail_task_app, eager_celery, quit_outcome, monkeypatch
):
    monkeypatch.setattr("gramps_webapi.api.util.SMTP_TOTAL_TIMEOUT", 0.75)
    with (
        _smtp_server(server_context, True, quit_outcome=quit_outcome) as (
            port,
            commands,
            messages,
        ),
        mail_task_app.app_context(),
        patch.object(tasks, "retry_password_reset") as retry,
    ):
        mail_task_app.config.update(_smtp_settings(port, True))
        task = eager_celery.tasks[tasks.request_password_reset.name]
        start = monotonic()
        result = task.apply_async(kwargs={"identifier": RECIPIENT})
        assert result.get() is None
        assert monotonic() - start < 2
        retry.apply_async.assert_not_called()
        assert loss_summary() == {"lost": 0, "last_at": None, "kind": None}
    assert len(messages) == 1
    assert commands.count((True, b"QUIT")) == 1


@pytest.mark.parametrize(
    ("reject", "command"),
    [("send", b"MAIL"), ("recipient", b"RCPT"), ("data", b"DATA"), ("login", b"AUTH")],
)
def test_mail_tasks_keep_smtp_replies_and_arguments_private(
    server_context, mail_task_app, eager_celery, caplog, reject, command
):
    caplog.set_level(logging.DEBUG)
    with mail_task_app.app_context():
        token = create_reset_password_token(
            User.query.filter_by(name=USER).one(), timedelta(hours=1)
        )
    link = f"{mail_task_app.config['BASE_URL']}/api/users/-/password/reset/?jwt={token}"
    private_values = (RECIPIENT, USER, link, token)
    reply = " ".join(private_values[:3]).encode()
    recipient = {"email": RECIPIENT, "user_name": USER, "token": token}
    cases = [
        (tasks.request_password_reset, (), {"identifier": RECIPIENT}),
        (tasks.request_password_reset, (), {"identifier": USER, "allow_email": False}),
        (
            tasks.retry_password_reset,
            (),
            {"token": token, "attempt": 1, "kind": "timeout"},
        ),
        (tasks.send_email_reset_password, (RECIPIENT, USER, token), {}),
        (tasks.send_email_confirm_email, (), recipient),
        (
            tasks.send_email_new_user,
            (),
            {
                "username": USER,
                "fullname": USER,
                "email": RECIPIENT,
                "tree": "test-tree",
                "include_admins": False,
            },
        ),
        (
            tasks.send_email_welcome,
            (),
            {**recipient, "inviter": "Test Owner", "days": 1},
        ),
    ]
    for task, args, kwargs in cases:
        caplog.clear()
        with (
            _smtp_server(server_context, True, reject=reject, reject_reply=reply) as (
                port,
                commands,
                messages,
            ),
            mail_task_app.app_context(),
            patch.object(tasks, "create_reset_password_token", return_value=token),
        ):
            mail_task_app.config.update(_smtp_settings(port, True))
            result = eager_celery.tasks[task.name].apply_async(args=args, kwargs=kwargs)
        assert commands.count((True, command)) == 1, task.name
        assert not messages
        assert "Error while trying to send e-mail." in caplog.text
        # Inspect structured Celery log data as well as fully formatted tracebacks.
        logs = caplog.text + repr([vars(record) for record in caplog.records])
        stored = eager_celery.backend.get_task_meta(result.id)
        outcomes = repr((result.result, result.traceback, stored))
        for value in private_values:
            assert value not in logs, task.name
            assert value not in outcomes, task.name
        assert stored["status"] == "PENDING", task.name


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
    assert (error.value.kind, error.value.temporary) == ("certificate", False)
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
    monkeypatch.setattr("gramps_webapi.api.util.SMTP_SOCKET_TIMEOUT", 0.25)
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


@pytest.mark.parametrize("trickle_at", ["greeting", "data"])
def test_trickling_smtp_peer_hits_total_deadline(
    server_context, send_test_mail, implicit_tls, trickle_at, monkeypatch, caplog
):
    monkeypatch.setattr("gramps_webapi.api.util.SMTP_TOTAL_TIMEOUT", 0.4)
    with _smtp_server(server_context, implicit_tls, trickle_at=trickle_at) as (
        port,
        _,
        messages,
    ):
        threads = set(threading.enumerate())
        start = monotonic()
        with pytest.raises(ValueError, match="Connection attempt timed out") as error:
            send_test_mail(port, implicit_tls)
        assert monotonic() - start < 1
        assert (error.value.kind, error.value.temporary) == ("timeout", True)
        assert set(threading.enumerate()) <= threads
    assert bool(messages) == (trickle_at == "data")
    assert "SMTP connection attempt timed out." in caplog.messages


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


@pytest.mark.parametrize(
    ("reject", "kind", "temporary"),
    [("login", "login", False), ("send", "other", False), ("temporary", "other", True)],
)
def test_smtp_failure_closes_connection(
    server_context, send_test_mail, implicit_tls, reject, kind, temporary
):
    with _smtp_server(server_context, implicit_tls, reject=reject) as (
        port,
        commands,
        messages,
    ):
        with pytest.raises(
            ValueError, match="Error while trying to send e-mail"
        ) as error:
            send_test_mail(port, implicit_tls)
    assert (error.value.kind, error.value.temporary) == (kind, temporary)
    assert (True, b"AUTH") in commands
    assert ((True, b"MAIL") in commands) == (reject != "login")
    assert not messages
