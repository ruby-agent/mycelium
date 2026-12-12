import json
import subprocess
import sys

import pytest

from conftest import make_user
from mycelium import cli, crypto


def run_cli(*argv):
    return subprocess.run([sys.executable, "-m", "mycelium.cli", *argv], capture_output=True, text=True, timeout=60)


def test_admin_add_participant_prints_token_and_key_once(tmp_path):
    db = str(tmp_path / "c.db")
    r = run_cli("admin", "--db", db, "add-participant", "planner", "--kind", "agent", "--json")
    assert r.returncode == 0, r.stderr
    d = json.loads(r.stdout)
    assert d["token"].startswith("myc_") and d["address"] == "planner@default"
    # the private key matches the stored public key and is not stored anywhere on the server
    assert crypto.public_from_secret(d["private_key"]) == d["public_key"]
    assert d["private_key"].encode() not in open(db, "rb").read()
    r2 = run_cli("admin", "--db", db, "add-participant", "planner")
    assert r2.returncode == 1 and "exists" in r2.stderr
    listing = run_cli("admin", "--db", db, "list").stdout
    assert "planner@default" in listing and "mycelium@default" in listing


def test_admin_human_text_output_and_key_file(tmp_path):
    db, kf = str(tmp_path / "c.db"), str(tmp_path / "k")
    r = run_cli("admin", "--db", db, "add-participant", "casey", "--kind", "human", "--key-file", kf)
    assert "Token (shown once): myc_" in r.stdout and "Private sealing key" in r.stdout
    assert oct(__import__("os").stat(kf).st_mode & 0o777) == "0o600"
    assert crypto.read_key_file(__import__("pathlib").Path(kf))  # readable


def test_send_and_read(live, alice, bob, monkeypatch, capsys):
    monkeypatch.setenv("MYCELIUM_URL", live.url)
    monkeypatch.setenv("MYCELIUM_TOKEN", alice.token)
    assert cli.main(["send", "bob", "-s", "hello", "-b", "cli body"]) == 0
    assert "sent " in capsys.readouterr().out
    monkeypatch.setenv("MYCELIUM_TOKEN", bob.token)
    assert cli.main(["read"]) == 0
    listing = capsys.readouterr().out
    assert "hello" in listing and "alice" in listing
    lid = listing.split()[0]
    assert cli.main(["read", lid]) == 0
    assert "cli body" in capsys.readouterr().out
    assert cli.main(["read"]) == 0
    assert "(no letters)" in capsys.readouterr().out
    assert cli.main(["who"]) == 0 and "alice@default" in capsys.readouterr().out


def test_secret_send_and_read_roundtrip_via_cli(live, alice, bob, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MYCELIUM_URL", live.url)
    monkeypatch.setenv("MYCELIUM_TOKEN", alice.token)
    assert cli.main(["send", "bob", "-s", "vault", "-b", "pw is hunter2-xyz", "--secret",
                     "--annotation", "sealed for bob"]) == 0
    capsys.readouterr()
    keyfile = tmp_path / "bob.key"
    crypto.write_key_file(keyfile, bob.secret)
    monkeypatch.setenv("MYCELIUM_TOKEN", bob.token)
    assert cli.main(["read", "--key-file", str(keyfile)]) == 0
    listing = capsys.readouterr().out
    assert "🔒" in listing and "vault" in listing
    lid = listing.split()[0]
    assert cli.main(["read", lid, "--key-file", str(keyfile)]) == 0
    shown = capsys.readouterr().out
    assert "pw is hunter2-xyz" in shown and "decrypted locally" in shown
    # without the right key the CLI cannot show the body
    wrong = tmp_path / "wrong.key"
    crypto.write_key_file(wrong, crypto.generate_keypair()[0])
    assert cli.main(["read", lid, "--key-file", str(wrong), "--peek"]) == 0
    assert "pw is hunter2-xyz" not in capsys.readouterr().out


def test_secret_to_keyless_recipient_fails(live, alice, svc, monkeypatch, capsys):
    make_user(svc, "plain", key=False)
    monkeypatch.setenv("MYCELIUM_URL", live.url)
    monkeypatch.setenv("MYCELIUM_TOKEN", alice.token)
    assert cli.main(["send", "plain", "-s", "s", "-b", "b", "--secret"]) == 1
    assert "recipient_no_key" in capsys.readouterr().err


def test_ask_and_answer_via_cli(live, alice, bob, monkeypatch, capsys):
    monkeypatch.setenv("MYCELIUM_URL", live.url)
    monkeypatch.setenv("MYCELIUM_TOKEN", alice.token)
    assert cli.main(["send", "bob", "-s", "q", "-b", "?", "--ask-minutes", "5"]) == 0
    ask_id = capsys.readouterr().out.split()[1]
    monkeypatch.setenv("MYCELIUM_TOKEN", bob.token)
    assert cli.main(["answer", ask_id, "-b", "yes"]) == 0
    assert "complete" in capsys.readouterr().out


def test_keygen(tmp_path, monkeypatch, capsys, live, bob):
    kf = tmp_path / "sub" / "key"
    monkeypatch.setenv("MYCELIUM_URL", live.url)
    monkeypatch.setenv("MYCELIUM_TOKEN", bob.token)
    assert cli.main(["keygen", "--key-file", str(kf), "--register"]) == 0
    assert "Registered" in capsys.readouterr().out
    assert oct(kf.stat().st_mode & 0o777) == "0o600"
    assert cli.main(["keygen", "--key-file", str(kf)]) == 1  # refuses to overwrite


def test_missing_token_is_an_error(monkeypatch, capsys):
    monkeypatch.delenv("MYCELIUM_TOKEN", raising=False)
    assert cli.main(["who"]) == 1
    assert "MYCELIUM_TOKEN" in capsys.readouterr().err
