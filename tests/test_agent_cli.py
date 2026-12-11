"""The shpindex-agent CLI: unit tests with a fake server, then the real app."""

import json
import sys
import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.orm import Session

from booksync import agent_cli
from booksync.agent_cli import main
from booksync.auth.tokens import mint_token
from booksync.models import Device, SyncState, Tenant, User

TOKEN = "bks_SECRETSECRETSECRET"
PHONE = "5f0c0000-0000-4000-8000-000000000001"
BOOK_A = "8c1d0000-0000-4000-8000-00000000000a"
BOOK_B = "8c1d0000-0000-4000-8000-00000000000b"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SHPINDEX_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("SHPINDEX_TOKEN", TOKEN)
    monkeypatch.setenv("SHPINDEX_TOKEN_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(agent_cli, "_sleep", lambda s: None)


def desired(state=None, rev=0):
    return {"state": state, "rev": rev, "actor": "agent"}


class Fake:
    """A tiny scripted server."""

    def __init__(self):
        self.devices = [
            {
                "id": PHONE,
                "name": "Eli's iPhone",
                "platform": "ios",
                "revoked_at": None,
                "library_management": {"supported": True, "last_reported_at": "t"},
            },
            {
                "id": "77" * 16,
                "name": "agent",
                "platform": "agent",
                "revoked_at": None,
            },
        ]
        self.books = [
            {"id": BOOK_A, "title": "Dune", "authors": [{"name": "Frank Herbert"}]},
            {"id": BOOK_B, "title": "Dune Messiah", "authors": []},
        ]
        self.items = [
            {
                "book_id": BOOK_A,
                "removed": False,
                "desired": desired(),
                "on_device": None,
            },
            {
                "book_id": BOOK_B,
                "removed": False,
                "desired": desired(),
                "on_device": None,
            },
        ]
        self.posts: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.library_hits = 0
        self.library_changed_once = False
        self.post_responses: list[httpx.Response] = []
        self.redirect_to: str | None = None
        self.post_status = "applied"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        q = dict(request.url.params)
        if self.redirect_to:
            return httpx.Response(302, headers={"location": self.redirect_to})
        if path == "/v1/devices":
            return httpx.Response(200, json=self.devices)
        if path == "/v1/books":
            if q.get("removed") == "true":
                return httpx.Response(200, json={"items": [], "next_page_token": None})
            found = [
                b for b in self.books if q.get("q", "").lower() in b["title"].lower()
            ]
            return httpx.Response(200, json={"items": found, "next_page_token": None})
        if path.endswith("/library") and request.method == "GET":
            self.library_hits += 1
            if self.library_changed_once and not q.get("page_token"):
                stale = {**self.items[0], "desired": desired("pinned", 9)}
                page = self._page([stale], "p2")
                return httpx.Response(
                    200, json={**page.json(), "epoch": "stale", "head_rev": 0}
                )
            if q.get("page_token") == "p2":
                if self.library_changed_once:
                    self.library_changed_once = False
                    return httpx.Response(
                        409,
                        json={
                            "code": "precondition_failed",
                            "reason": "library_changed",
                        },
                    )
                return self._page(self.items[1:], None)
            return self._page(self.items, None)
        if path.endswith("/library/desired") and request.method == "POST":
            body = json.loads(request.content)
            self.posts.append(body)
            if self.post_responses:
                return self.post_responses.pop(0)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "op_id": i["op_id"],
                            "book_id": i["book_id"],
                            "status": self.post_status
                            if i["book_id"] == BOOK_A
                            else "gone",
                            "desired": desired(i["desired_state"], 1),
                        }
                        for i in body["items"]
                    ],
                    "head_rev": 1,
                },
            )
        if path.endswith("/library/activity"):
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "event": "intent_set",
                            "actor": "agent",
                            "book_id": BOOK_A,
                            "desired_rev": 1,
                            "desired_state": "pinned",
                            "created_at": "2026-12-11T10:00:00Z",
                        }
                    ],
                    "next_page_token": None,
                },
            )
        return httpx.Response(404, json={"code": "not_found"})

    def _page(self, items, token):
        return httpx.Response(
            200,
            json={
                "device_id": PHONE,
                "tenant_id": "t1",
                "epoch": "e1",
                "head_rev": 1,
                "items": items,
                "next_page_token": token,
            },
        )

    def run(self, argv):
        client = httpx.Client(transport=httpx.MockTransport(self))
        return main(argv, client=client)


@pytest.fixture
def fake():
    return Fake()


def test_devices_and_default_device(fake, capsys):
    assert fake.run(["devices"]) == 0
    out = capsys.readouterr().out
    assert "Eli's iPhone" in out and "supported" in out
    assert fake.run(["library"]) == 0  # default: the only supported iOS device
    assert PHONE in capsys.readouterr().out


def test_device_selection(fake, capsys):
    fake.devices.append({**fake.devices[0], "id": "9" * 32, "name": "Eli's iPad"})
    assert fake.run(["library"]) == 2
    err = capsys.readouterr().err
    assert "More than one" in err and "iPad" in err
    assert fake.run(["library", "--device", "Eli's iPh"]) == 0
    assert fake.run(["library", "--device", "Eli"]) == 2
    assert "matches several" in capsys.readouterr().err
    assert fake.run(["library", "--device", "9999"]) == 0


def test_pin_by_title_and_exit_codes(fake, capsys):
    assert fake.run(["pin", "Dune Messiah"]) == 1  # fake says gone for B
    out = capsys.readouterr().out
    assert "gone" in out
    assert fake.run(["pin", "dune"]) == 0
    body = fake.posts[-1]
    assert body["epoch"] == "e1" and body["tenant_id"] == "t1"
    item = body["items"][0]
    assert item["book_id"] == BOOK_A and item["base_rev"] == 0
    uuid.UUID(item["op_id"])
    assert "pending until app foreground" in capsys.readouterr().out


def test_title_ambiguous_or_missing_sends_nothing(fake, capsys):
    fake.books.append({"id": str(uuid.uuid4()), "title": "Dune", "authors": []})
    assert fake.run(["pin", "Dune Messiah", "Dune"]) == 2
    err = capsys.readouterr().err
    assert "ambiguous" in err and "Nothing was sent" in err
    assert fake.run(["pin", "Dune Messiah", "Nope"]) == 2
    assert "No book matches 'Nope'" in capsys.readouterr().err
    assert fake.run(["pin", "Dun"]) == 2  # partial only: candidates, no guess
    assert "matches no title exactly" in capsys.readouterr().err
    assert fake.posts == []


def test_conflict_reported_not_retried(fake, capsys):
    fake.post_status = "conflict"
    assert fake.run(["evict", BOOK_A]) == 1
    assert "conflict" in capsys.readouterr().out
    assert len(fake.posts) == 1


def test_batches_split_at_100(fake, capsys):
    ids = [str(uuid.uuid4()) for _ in range(250)]
    fake.run(["pin", *ids])
    assert [len(p["items"]) for p in fake.posts] == [100, 100, 50]
    assert len({i["op_id"] for p in fake.posts for i in p["items"]}) == 250


def test_batch_failure_stops_and_exits_2(fake, capsys):
    ids = [str(uuid.uuid4()) for _ in range(150)]
    fake.post_responses = [
        httpx.Response(200, json={"results": [], "head_rev": 1}),
        httpx.Response(410, json={"code": "cursor_expired", "reason": "epoch_changed"}),
    ]
    assert fake.run(["pin", *ids]) == 2
    assert len(fake.posts) == 2
    out = capsys.readouterr().out
    assert out.count("not_applied") == 50 and "unknown" not in out


def test_unknown_outcome_vs_not_attempted(fake, capsys):
    ids = [str(uuid.uuid4()) for _ in range(150)]
    fake.post_responses = [httpx.Response(503, json={}) for _ in range(10)]
    assert fake.run(["pin", *ids, "--json"]) == 2
    results = json.loads(capsys.readouterr().out)["results"]
    assert [r["status"] for r in results] == ["unknown"] * 100 + ["not_attempted"] * 50
    sent = {i["op_id"] for i in fake.posts[0]["items"]}
    assert {r["op_id"] for r in results[:100]} == sent
    assert len(fake.posts) == 4  # retried with the same payload, then gave up
    assert all(p == fake.posts[0] for p in fake.posts)


def test_retry_keeps_op_ids_after_5xx_and_network_error(fake, capsys):
    fake.post_responses = [httpx.Response(503, json={})]
    assert fake.run(["pin", BOOK_A]) == 0
    assert len(fake.posts) == 2 and fake.posts[0] == fake.posts[1]
    capsys.readouterr()
    calls = []

    def handler(request):
        if request.method == "POST":
            calls.append(json.loads(request.content))
            if len(calls) == 1:
                raise httpx.ReadTimeout("slow")
        return fake(request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert main(["pin", BOOK_A], client=client) == 0
    assert len(calls) == 2 and calls[0] == calls[1]


def test_server_text_is_redacted(fake, capsys):
    fake.post_responses = [
        httpx.Response(
            400, json={"code": "bad_request", "detail": f"bad header Bearer {TOKEN}"}
        )
    ]
    assert fake.run(["pin", BOOK_A]) == 2
    streams = capsys.readouterr()
    assert TOKEN not in streams.err + streams.out
    assert "[redacted]" in streams.err
    fake.post_responses = [
        httpx.Response(
            200,
            json={
                "results": [
                    {
                        "book_id": BOOK_A,
                        "status": "rejected",
                        "error": {"detail": f"echo {TOKEN}"},
                    }
                ]
            },
        )
    ]
    assert fake.run(["pin", BOOK_A]) == 1
    streams = capsys.readouterr()
    assert TOKEN not in streams.err + streams.out


def test_argparse_errors_do_not_echo_values(capsys):
    for argv in (["pin", "--token", TOKEN], ["--bogus", TOKEN], [TOKEN]):
        with pytest.raises(SystemExit) as exit_:
            main(argv)
        assert exit_.value.code == 2
        streams = capsys.readouterr()
        assert TOKEN not in streams.err + streams.out


def test_paging_restart_on_library_changed(fake, capsys):
    fake.library_changed_once = True
    fake.items[0]["desired"] = desired("pinned", 1)
    assert fake.run(["library", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    # stale page discarded: fresh epoch, fresh revision, no duplicates
    assert data["epoch"] == "e1"
    assert [(i["book_id"], i["desired"]["rev"]) for i in data["items"]] == [(BOOK_A, 1)]
    assert fake.library_hits == 3  # page 1, page 2 (409), restart: page 1


def test_unsupported_device_message(fake, capsys):
    fake.post_responses = [
        httpx.Response(409, json={"code": "device_library_unsupported"})
    ]
    assert fake.run(["pin", BOOK_A]) == 2
    assert "not enabled library management" in capsys.readouterr().err


def test_429_waits_bounded(fake, monkeypatch, capsys):
    waits = []
    monkeypatch.setattr(agent_cli, "_sleep", waits.append)
    fake.post_responses = [
        httpx.Response(429, headers={"retry-after": "3"}, json={"code": "rate_limited"})
    ]
    assert fake.run(["pin", BOOK_A]) == 0
    assert waits == [3]
    fake.post_responses = [
        httpx.Response(
            429, headers={"retry-after": "500"}, json={"code": "rate_limited"}
        )
    ]
    assert fake.run(["pin", BOOK_A]) == 2
    assert "Rate limited" in capsys.readouterr().err


def test_status_pending_then_outcome(fake, capsys):
    fake.items[0]["desired"] = desired("pinned", 5)
    assert fake.run(["status"]) == 0
    assert "pending until app foreground" in capsys.readouterr().out
    fake.items[0]["on_device"] = {
        "present": False,
        "desired_rev": 5,
        "outcome": "failed",
        "reason": "storage_full",
    }
    fake.run(["status"])
    assert "failed: storage_full" in capsys.readouterr().out
    fake.items[0]["on_device"] = {
        "present": True,
        "desired_rev": 5,
        "outcome": "downloaded",
        "reason": None,
    }
    fake.run(["status", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["items"][0]["status"] == "done"
    # an older revision's report is not an acknowledgement
    fake.items[0]["on_device"]["desired_rev"] = 4
    fake.run(["status"])
    assert "pending until app foreground" in capsys.readouterr().out


def test_activity_intent_cleared(fake, monkeypatch, capsys):
    def handler(request):
        if request.url.path.endswith("/activity"):
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "event": "intent_cleared",
                            "actor": "agent",
                            "book_id": BOOK_A,
                            "desired_rev": 2,
                            "created_at": "t",
                        }
                    ],
                    "next_page_token": None,
                },
            )
        return fake(request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert main(["activity"], client=client) == 0
    assert "Dune: agent cleared the intent (rev 2)" in capsys.readouterr().out


def test_authors_as_strings_still_listed(fake, capsys):
    fake.books[0]["authors"] = ["Frank Herbert"]
    fake.books.append({"id": str(uuid.uuid4()), "title": "Dune", "authors": []})
    assert fake.run(["pin", "Dune"]) == 2
    assert "Frank Herbert" in capsys.readouterr().err


def test_ambiguous_title_lists_object_authors(fake, capsys):
    fake.books.append({"id": str(uuid.uuid4()), "title": "Dune", "authors": []})
    assert fake.run(["pin", "Dune"]) == 2
    assert "Frank Herbert" in capsys.readouterr().err


def test_activity(fake, capsys):
    assert fake.run(["activity"]) == 0
    assert "Dune: agent set pinned" in capsys.readouterr().out


def test_refuses_plain_http_non_loopback(fake, monkeypatch, capsys):
    monkeypatch.setenv("SHPINDEX_URL", "http://books.example.com")
    assert fake.run(["devices"]) == 2
    assert "plain http" in capsys.readouterr().err
    assert fake.requests == []
    for ok in ("http://localhost:1", "http://[::1]:1", "https://books.example.com"):
        monkeypatch.setenv("SHPINDEX_URL", ok)
        assert fake.run(["devices"]) == 0


def test_does_not_follow_cross_origin_redirect(fake, capsys):
    fake.redirect_to = "https://evil.example.com/v1/devices"
    assert fake.run(["devices"]) == 2
    assert len(fake.requests) == 1
    captured = capsys.readouterr()
    assert "another origin" in captured.err and TOKEN not in captured.err + captured.out


def test_follows_same_origin_redirect(fake, capsys):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(307, headers={"location": "/v1/devices"})
        return httpx.Response(200, json=[])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert main(["devices"], client=client) == 0
    assert calls[1].headers["authorization"] == f"Bearer {TOKEN}"


def test_token_never_printed(fake, capsys):
    for argv in (
        ["--verbose", "devices"],
        ["--verbose", "pin", BOOK_A],
        ["--verbose", "library", "--json"],
    ):
        fake.run(argv)
    denied = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(401, json={}))
    )
    assert main(["--verbose", "devices"], client=denied) == 2
    streams = capsys.readouterr()
    assert TOKEN not in streams.out + streams.err


def test_network_error_has_no_token(capsys):
    def handler(request):
        raise httpx.ConnectError(f"boom {request.headers['authorization']}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert main(["--verbose", "devices"], client=client) == 2
    streams = capsys.readouterr()
    assert "Network error" in streams.err and TOKEN not in streams.err + streams.out


def test_token_file_and_permission_warning(fake, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("SHPINDEX_TOKEN")
    path = tmp_path / "tok"
    path.write_text(TOKEN + "\n")
    path.chmod(0o644)
    monkeypatch.setenv("SHPINDEX_TOKEN_FILE", str(path))
    assert fake.run(["devices"]) == 0
    assert "readable by other users" in capsys.readouterr().err
    assert fake.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    path.chmod(0o600)
    fake.run(["devices"])
    assert "readable by other" not in capsys.readouterr().err
    path.unlink()
    assert fake.run(["devices"]) == 2
    assert "No token" in capsys.readouterr().err


def test_missing_url(fake, monkeypatch, capsys):
    monkeypatch.delenv("SHPINDEX_URL")
    assert fake.run(["devices"]) == 2
    assert "SHPINDEX_URL" in capsys.readouterr().err


def test_usage_error_exit_2(capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["pin"])
    assert exit_.value.code == 2


def test_does_not_import_server_modules():
    import subprocess

    code = (
        "import sys, booksync.agent_cli;"
        "bad=[m for m in sys.modules if m.startswith('booksync.') "
        "and m != 'booksync.agent_cli'];"
        "print(bad); sys.exit(1 if bad else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


# ---------------------------------------------------- against the real app


def make_tenant(db_engine, name):
    """A tenant with one user, a registered iOS phone and an agent token."""
    with Session(db_engine) as session:
        tenant = Tenant(name=name, team_reseed_epoch=1)
        session.add(tenant)
        session.flush()
        user = User(username=f"u-{name}", password_hash="unused", tenant_id=tenant.id)
        session.add(user)
        session.flush()
        phone = Device(user_id=user.id, name=f"{name} phone", platform="ios")
        agent = Device(user_id=user.id, name="agent", platform="agent")
        session.add_all([phone, agent])
        session.flush()
        phone_secret, _ = mint_token(
            session, user_id=user.id, device_id=phone.id, kind="device"
        )
        agent_secret, _ = mint_token(
            session, user_id=user.id, device_id=agent.id, kind="agent"
        )
        epoch = session.get(SyncState, 1).epoch
        session.commit()
        return SimpleNamespace(
            phone_headers={"Authorization": f"Bearer {phone_secret}"},
            phone_id=phone.id,
            agent_token=agent_secret,
            tenant_id=str(tenant.id),
            epoch=epoch,
        )


def upload(client, tenant, epub_factory, title, marker):
    response = client.post(
        "/v1/books",
        headers=tenant.phone_headers,
        files={
            "file": (
                "b.epub",
                epub_factory(title, extra={"OEBPS/m.txt": marker.encode()}),
                "application/epub+zip",
            )
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["book"]["id"]


@pytest.fixture
def two_tenants(client, db_engine, epub_factory):
    tenants = [make_tenant(db_engine, "alpha"), make_tenant(db_engine, "beta")]
    for tenant in tenants:
        tenant.book_id = upload(
            client, tenant, epub_factory, "Shared Title", tenant.tenant_id
        )
        report = client.post(
            f"/v1/devices/{tenant.phone_id}/library/report",
            headers=tenant.phone_headers,
            json={"epoch": tenant.epoch, "tenant_id": tenant.tenant_id, "items": []},
        )
        assert report.status_code == 200, report.text
    return tenants


def run_real(client, tenant, monkeypatch, capsys, argv):
    monkeypatch.setenv("SHPINDEX_TOKEN", tenant.agent_token)
    code = main(argv, client=client)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_real_app_flow_and_tenant_isolation(client, two_tenants, monkeypatch, capsys):
    alpha, beta = two_tenants
    assert alpha.book_id != beta.book_id
    code, out, _ = run_real(client, alpha, monkeypatch, capsys, ["devices"])
    assert code == 0 and "alpha phone" in out and "supported" in out
    assert "beta phone" not in out

    code, out, _ = run_real(
        client, alpha, monkeypatch, capsys, ["pin", "Shared Title", "--json"]
    )
    assert code == 0
    results = json.loads(out)["results"]
    assert [(r["book_id"], r["status"]) for r in results] == [
        (alpha.book_id, "applied")
    ]

    # beta's copy is untouched and beta resolves only its own
    code, out, _ = run_real(client, beta, monkeypatch, capsys, ["status", "--json"])
    assert code == 0 and json.loads(out)["items"] == []
    code, out, _ = run_real(
        client, beta, monkeypatch, capsys, ["pin", "Shared Title", "--json"]
    )
    assert json.loads(out)["results"][0]["book_id"] == beta.book_id

    # the other tenant's book ID is payload-free "gone", exit 1
    code, out, _ = run_real(client, alpha, monkeypatch, capsys, ["evict", beta.book_id])
    assert code == 1 and "gone" in out

    code, out, _ = run_real(client, alpha, monkeypatch, capsys, ["library"])
    assert code == 0 and "Pinned:" in out and "Shared Title" in out

    code, out, _ = run_real(client, alpha, monkeypatch, capsys, ["status"])
    assert "pending until app foreground" in out

    # the phone reports a matching download: status flips to done
    library = client.get(
        f"/v1/devices/{alpha.phone_id}/library", headers=alpha.phone_headers
    ).json()
    item = library["items"][0]
    sha = client.get(f"/v1/books/{alpha.book_id}", headers=alpha.phone_headers).json()[
        "file"
    ]["sha256"]
    report = client.post(
        f"/v1/devices/{alpha.phone_id}/library/report",
        headers=alpha.phone_headers,
        json={
            "epoch": library["epoch"],
            "tenant_id": library["tenant_id"],
            "items": [
                {
                    "op_id": str(uuid.uuid4()),
                    "book_id": alpha.book_id,
                    "observation_seq": 1,
                    "present": True,
                    "file_sha256": sha,
                    "desired_rev": item["desired"]["rev"],
                    "outcome": "downloaded",
                    "reason": None,
                }
            ],
        },
    )
    assert report.status_code == 200, report.text
    code, out, _ = run_real(client, alpha, monkeypatch, capsys, ["status"])
    assert "done: downloaded" in out

    # a stale desired rev conflicts instead of overwriting; evict then clear work
    code, out, _ = run_real(
        client, alpha, monkeypatch, capsys, ["evict", "Shared Title"]
    )
    assert code == 0
    code, out, _ = run_real(
        client, alpha, monkeypatch, capsys, ["clear", "Shared Title"]
    )
    assert code == 0
    code, out, _ = run_real(client, alpha, monkeypatch, capsys, ["activity"])
    assert code == 0 and "Shared Title" in out and "device reported downloaded" in out


def test_real_app_title_resolution(
    client, two_tenants, epub_factory, monkeypatch, capsys
):
    alpha = two_tenants[0]
    upload(client, alpha, epub_factory, "Shared Title Two", "second")
    code, out, err = run_real(
        client, alpha, monkeypatch, capsys, ["pin", "Shared Title"]
    )
    assert code == 0  # exact match wins over the longer title
    code, out, err = run_real(client, alpha, monkeypatch, capsys, ["pin", "Shared"])
    assert code == 2 and "no title exactly" in err and "Shared Title Two" in err
    code, out, err = run_real(client, alpha, monkeypatch, capsys, ["pin", "Zzz"])
    assert code == 2 and "No book matches" in err


def test_json_output_stays_valid_when_redacting(fake, capsys):
    fake.post_responses = [
        httpx.Response(
            200,
            json={
                "results": [
                    {
                        "book_id": BOOK_A,
                        "status": "rejected",
                        "error": {"detail": f"sent Bearer {TOKEN}"},
                    }
                ]
            },
        )
    ]
    assert fake.run(["pin", BOOK_A, "--json"]) == 1
    out = capsys.readouterr().out
    assert TOKEN not in out
    data = json.loads(out)  # still valid JSON
    assert "[redacted]" in data["results"][0]["error"]["detail"]


def test_timeout_then_403_is_unknown_not_not_applied(fake, capsys):
    calls = []

    def handler(request):
        if request.method == "POST":
            calls.append(json.loads(request.content))
            if len(calls) == 1:
                raise httpx.ReadTimeout("slow")
            return httpx.Response(403, json={"code": "forbidden", "detail": "no"})
        return fake(request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert main(["pin", BOOK_A, "--json"], client=client) == 2
    results = json.loads(capsys.readouterr().out)["results"]
    assert [r["status"] for r in results] == ["unknown"]
    assert calls[0] == calls[1]
