import io
import os
import ssl
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app as app_module  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setitem(app_module.app.config, "UPLOAD_FOLDER", str(tmp_path))
    monkeypatch.setattr(app_module, "TEMPLATE_FOLDER", str(tmp_path))
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def test_allowed_file():
    assert app_module.allowed_file("report.PDF")
    assert not app_module.allowed_file("run.exe")
    assert not app_module.allowed_file("noextension")


def test_upload_rejects_disallowed_type(client):
    r = client.post("/upload", data={"file": (io.BytesIO(b"x"), "evil.exe")})
    assert r.status_code == 400


def test_upload_sanitizes_filename(client, tmp_path):
    r = client.post("/upload", data={"file": (io.BytesIO(b"x"), "../../evil.txt")})
    assert r.status_code == 200
    assert r.get_json()["filename"] == "evil.txt"
    assert (tmp_path / "evil.txt").exists()


def test_uploads_named_in_other_scripts_keep_their_extension_and_do_not_collide(client, tmp_path):
    names = []
    for original, data in [("简历.pdf", b"cv"), ("发票.pdf", b"invoice"), ("отчёт.docx", b"report")]:
        r = client.post("/upload", data={"file": (io.BytesIO(data), original)})
        assert r.status_code == 200
        names.append(r.get_json()["filename"])

    assert len(set(names)) == 3
    assert [n.rsplit(".", 1)[1] for n in names] == ["pdf", "pdf", "docx"]
    assert [(tmp_path / n).read_bytes() for n in names] == [b"cv", b"invoice", b"report"]


def test_ascii_upload_names_are_kept(client):
    r = client.post("/upload", data={"file": (io.BytesIO(b"x"), "Quarterly report.xlsx")})
    assert r.get_json()["filename"] == "Quarterly_report.xlsx"


def test_attachment_path_traversal_is_blocked(client, tmp_path, monkeypatch):
    secret = tmp_path.parent / "secret.txt"
    secret.write_text("top secret")
    sent = {}

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def starttls(self, context=None):
            pass

        def login(self, *a):
            pass

        def send_message(self, msg):
            sent["msg"] = msg

        def quit(self):
            pass

    monkeypatch.setattr(app_module.smtplib, "SMTP", FakeSMTP)
    ok = app_module.EmailSender().send_email(
        "a@example.com", "s", "b", attachments=["../secret.txt"]
    )
    # secure_filename turns this into "secret.txt" inside the upload dir, which does not exist
    assert ok is False
    assert "msg" not in sent


def test_save_template_roundtrip(client, tmp_path):
    r = client.post(
        "/save_template",
        json={"name": "My Tpl", "subject": "Hi", "body": "<p>x</p>"},
    )
    assert r.status_code == 200
    assert (tmp_path / "My_Tpl.json").exists()


def test_save_template_rejects_bad_input(client):
    assert client.post("/save_template", json={"name": "x"}).status_code == 400
    assert client.post("/save_template", json={"name": "///", "subject": "s", "body": "b"}).status_code == 400
    assert client.post("/save_template", data="not json", content_type="application/json").status_code == 400


def test_home_skips_malformed_templates(client, tmp_path):
    (tmp_path / "broken.json").write_text("{not json")
    (tmp_path / "partial.json").write_text('{"name": "only-name"}')
    r = client.post("/save_template", json={"name": "ok", "subject": "s", "body": "b"})
    assert r.status_code == 200
    assert client.get("/").status_code == 200


def test_send_emails_rejects_non_list_recipients(client):
    assert client.post("/send_emails", json={"recipients": "a@b.com"}).status_code == 400


def test_smtp_connection_verifies_certificates_and_has_a_timeout(monkeypatch):
    seen = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            seen["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context=None):
            seen["context"] = context

        def login(self, *a):
            pass

        def send_message(self, msg):
            pass

    monkeypatch.setattr(app_module.smtplib, "SMTP", FakeSMTP)

    assert app_module.EmailSender().send_email("a@example.com", "s", "b")
    assert seen["timeout"] > 0
    assert seen["context"].verify_mode == ssl.CERT_REQUIRED
    assert seen["context"].check_hostname


@pytest.mark.parametrize("host", ["localhost:5000", "127.0.0.1:5000"])
def test_local_host_names_are_served(client, host):
    assert client.get("/", headers={"Host": host}).status_code == 200


def test_rebound_domain_cannot_send_mail(client, monkeypatch):
    sent = []
    monkeypatch.setattr(app_module.EmailSender, "send_email", lambda *a: sent.append(a))
    r = client.post(
        "/send_emails",
        json={"recipients": ["a@example.com"]},
        headers={"Host": "attacker.example:5000"},
    )
    assert r.status_code == 400
    assert sent == []


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"},
    # Another local port is a different origin even though the host is trusted
    {"Sec-Fetch-Site": "same-site", "Origin": "http://localhost:3000"},
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
])
def test_cross_site_upload_is_refused(client, tmp_path, headers):
    r = client.post("/upload", data={"file": (io.BytesIO(b"x"), "invoice.txt")}, headers=headers)

    assert r.status_code == 403
    assert not (tmp_path / "invoice.txt").exists()


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "same-origin", "Origin": "http://localhost"},
    {"Origin": "http://localhost"},
])
def test_same_origin_upload_is_allowed(client, headers):
    r = client.post("/upload", data={"file": (io.BytesIO(b"x"), "invoice.txt")}, headers=headers)

    assert r.status_code == 200


@pytest.mark.parametrize("payload, message", [
    ({"recipients": "a@example.com"}, "recipients"),
    ({"recipients": [1]}, "recipients"),
    ({"recipients": ["a@example.com"], "subject": 5}, "subject"),
    ({"recipients": ["a@example.com"], "attachments": "report.pdf"}, "attachments"),
    ({"recipients": ["a@example.com"], "attachments": ["gone.pdf"]}, "gone.pdf"),
    ({"recipients": ["a@example.com"], "attachments": [".."]}, "not found"),
    ({"recipients": ["a@example.com, b@example.com"]}, "single email address"),
    ({"recipients": ["a@example.com\r\nBcc: b@example.com"]}, "single email address"),
    ({"recipients": ["not-an-address"]}, "single email address"),
    ({"recipients": [""]}, "single email address"),
    ({"recipients": ["a@example.com"], "subject": "Hi\r\nBcc: b@example.com"}, "single line"),
])
def test_send_emails_refuses_bad_requests_before_connecting(client, monkeypatch, payload, message):
    def no_smtp(*args, **kwargs):
        raise AssertionError("must not connect")

    monkeypatch.setattr(app_module.smtplib, "SMTP", no_smtp)

    response = client.post("/send_emails", json=payload)

    assert response.status_code == 400
    assert message in response.get_json()["error"]


@pytest.mark.parametrize("address", ["a@example.com", "Ann Lee <ann@example.com>", '"Lee, Ann" <ann@example.com>'])
def test_single_addresses_are_accepted(address):
    assert app_module.is_single_address(address)


class RecordingSMTP:
    """An SMTP server stand-in that records logins and refuses one address."""

    logins = 0
    sent = []
    refuse = "refused@example.com"

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def starttls(self, context=None):
        pass

    def login(self, *args):
        RecordingSMTP.logins += 1

    def send_message(self, msg):
        if msg["To"] == self.refuse:
            raise app_module.smtplib.SMTPRecipientsRefused({self.refuse: (550, b"no such user")})
        RecordingSMTP.sent.append(msg)


@pytest.fixture
def mail_account(monkeypatch):
    monkeypatch.setenv("EMAIL", "sender@example.com")
    monkeypatch.setenv("PASSWORD", "app-password")
    RecordingSMTP.logins, RecordingSMTP.sent = 0, []
    monkeypatch.setattr(app_module.smtplib, "SMTP", RecordingSMTP)


def test_a_mailing_logs_in_once_and_sends_each_recipient_their_own_message(
    client, tmp_path, mail_account
):
    (tmp_path / "report.pdf").write_bytes(b"%PDF")
    recipients = ["a@example.com", "b@example.com", "c@example.com"]

    response = client.post("/send_emails", json={
        "recipients": recipients, "subject": "Hi", "body": "<p>x</p>",
        "attachments": ["report.pdf"],
    })

    assert response.status_code == 200
    assert all(r["success"] for r in response.get_json()["results"])
    assert RecordingSMTP.logins == 1
    assert [m["To"] for m in RecordingSMTP.sent] == recipients
    assert all(len(m.get_payload()) == 2 for m in RecordingSMTP.sent)


def test_a_refused_recipient_does_not_stop_the_others(client, mail_account):
    recipients = ["a@example.com", RecordingSMTP.refuse, "c@example.com"]

    response = client.post("/send_emails", json={"recipients": recipients})

    assert [r["success"] for r in response.get_json()["results"]] == [True, False, True]
    assert [m["To"] for m in RecordingSMTP.sent] == ["a@example.com", "c@example.com"]


def test_sending_without_a_mail_account_says_so(client, monkeypatch):
    monkeypatch.delenv("EMAIL", raising=False)
    monkeypatch.delenv("PASSWORD", raising=False)

    def no_smtp(*args, **kwargs):
        raise AssertionError("must not connect")

    monkeypatch.setattr(app_module.smtplib, "SMTP", no_smtp)

    response = client.post("/send_emails", json={"recipients": ["a@example.com"]})

    assert response.status_code == 503
    assert "EMAIL and PASSWORD" in response.get_json()["error"]


def serialized_to_header(msg):
    import email
    from email import policy

    raw = msg.as_bytes()
    return email.message_from_bytes(raw, policy=policy.default)["To"]


@pytest.mark.parametrize("recipient, address", [
    ("José Núñez <jose@example.com>", "jose@example.com"),
    ("Zoë <zoe@example.com>", "zoe@example.com"),
    ('"Doe, John" <john@example.com>', "john@example.com"),
    ("plain@example.com", "plain@example.com"),
])
def test_a_display_name_with_accents_keeps_the_address_readable(
    client, mail_account, recipient, address
):
    response = client.post("/send_emails", json={"recipients": [recipient]})

    assert response.get_json()["results"][0]["success"]
    to = serialized_to_header(RecordingSMTP.sent[0])
    assert [a.addr_spec for a in to.addresses] == [address]
    assert app_module.getaddresses([str(to)])[0][0] == app_module.getaddresses([recipient])[0][0]


def test_oversized_upload_gets_a_json_error(client, monkeypatch):
    monkeypatch.setitem(app_module.app.config, "MAX_CONTENT_LENGTH", 1024 * 1024)
    r = client.post("/upload", data={"file": (io.BytesIO(b"x" * (2 * 1024 * 1024)), "big.pdf")})
    assert r.status_code == 413
    assert r.get_json() == {"error": "File too large: the limit is 1 MB"}
