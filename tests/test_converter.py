import json
import os
import shutil
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from booksync import converter
from booksync.config import Settings
from booksync.converter import ConversionServer, SocketConverter
from booksync.errors import ApiError
from booksync.storage import BlobStore, IncomingBlob


@pytest.fixture
def worker(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    spool.mkdir()
    executable = tmp_path / "ebook-convert"
    executable.write_text(
        "#!/usr/bin/python3\n"
        "import json, os, pathlib, resource, subprocess, sys, time\n"
        "p = pathlib.Path('.')\n"
        "mode = (p / 'in.mobi').read_bytes()\n"
        "(p / 'env.json').write_text(json.dumps(dict(os.environ)))\n"
        "(p / 'limits.json').write_text(json.dumps({name: resource.getrlimit(limit) "
        "for name, limit in [('as', resource.RLIMIT_AS), ('cpu', resource.RLIMIT_CPU), "
        "('fsize', resource.RLIMIT_FSIZE), ('nofile', resource.RLIMIT_NOFILE), "
        "('nproc', resource.RLIMIT_NPROC)]}))\n"
        "if mode == b'timeout':\n"
        "    child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(30)'])\n"
        "    (p / 'child.pid').write_text(str(child.pid))\n"
        "    time.sleep(30)\n"
        "if mode == b'drm':\n"
        "    print('DRM protected ' + 'x' * 10000, file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "(p / 'out.epub').write_bytes(b'converted bytes')\n"
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("BOOKSYNC_DATABASE_URL", "secret-that-must-not-reach-calibre")
    settings = Settings(
        convert_spool_dir=spool,
        convert_timeout_s=1,
        convert_concurrency=1,
        max_upload_mb=1,
    )
    return settings


@contextmanager
def serving(settings):
    with ConversionServer(settings) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def request(settings, message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(settings.convert_spool_dir / "converter.sock"))
        connection.sendall(json.dumps(message).encode() + b"\n")
        return converter._read_line(connection, 5)


def make_job(settings, data=b"input"):
    job = settings.convert_spool_dir / str(uuid4())
    job.mkdir()
    (job / "in.mobi").write_bytes(data)
    return job


def test_protocol_success_limits_and_minimal_env(worker):
    job = make_job(worker)
    with serving(worker):
        assert request(worker, {"job": job.name, "ext": "mobi"}) == {"ok": True}
    assert (job / "out.epub").read_bytes() == b"converted bytes"
    environment = json.loads((job / "env.json").read_text())
    assert set(environment) <= {"PATH", "HOME", "TMPDIR", "QT_QPA_PLATFORM", "LC_CTYPE"}
    assert environment["HOME"] == environment["TMPDIR"] == str(job)
    assert environment["QT_QPA_PLATFORM"] == "offscreen"
    limits = json.loads((job / "limits.json").read_text())
    assert limits == {
        "as": [2 * 1024**3] * 2,
        "cpu": [11] * 2,
        "fsize": [1024**2] * 2,
        "nofile": [256] * 2,
        "nproc": [128] * 2,
    }


@pytest.mark.parametrize(
    "message",
    [
        {"job": "../escape", "ext": "mobi"},
        {"job": "/tmp", "ext": "mobi"},
        {"job": str(uuid4()), "ext": "../../etc/passwd"},
        {"job": ["invalid"], "ext": "mobi"},
        {"job": str(uuid4()), "ext": "mobi"},  # nonexistent directory
        {},
    ],
)
def test_protocol_rejects_invalid_requests(worker, message, monkeypatch):
    def never_run(*args):
        pytest.fail("Invalid request reached launcher")

    monkeypatch.setattr(converter, "run_conversion", never_run)
    with serving(worker):
        assert request(worker, message)["ok"] is False


def test_timeout_kills_process_group_and_reaps_parent(worker, monkeypatch):
    job = make_job(worker, b"timeout")
    killed = []
    real_kill = os.killpg

    def kill_group(pid, sig):
        killed.append((pid, sig))
        real_kill(pid, sig)

    # RLIMIT_NPROC counts all threads of the host UID. The shared development
    # host can already exceed the worker's 128; only lift this limit for the
    # descendant-kill exercise. The separate limits test checks the real value.
    real_popen = converter.subprocess.Popen

    def spawn(command, **kwargs):
        assert "--nproc=128" in command
        assert kwargs["start_new_session"] is True and "preexec_fn" not in kwargs
        command = ["--nproc=65536" if arg == "--nproc=128" else arg for arg in command]
        return real_popen(command, **kwargs)

    monkeypatch.setattr(converter.subprocess, "Popen", spawn)
    monkeypatch.setattr(converter.os, "killpg", kill_group)
    with serving(worker):
        reply = request(worker, {"job": job.name, "ext": "mobi"})
    assert reply == {"ok": False, "error": "Conversion timed out."}
    assert len(killed) == 1 and killed[0][1] == signal.SIGKILL
    with pytest.raises(ChildProcessError):
        os.waitpid(killed[0][0], os.WNOHANG)
    child = int((job / "child.pid").read_text())
    # A killed orphan may await init's reap, but it must not still execute.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        status = Path(f"/proc/{child}/stat")
        if not status.exists() or status.read_text().split()[2] == "Z":
            break
        time.sleep(0.01)
    else:
        pytest.fail("Calibre descendant survived process-group kill")


def test_failure_diagnostics_bounded(worker, caplog):
    job = make_job(worker, b"drm")
    with serving(worker):
        reply = request(worker, {"job": job.name, "ext": "mobi"})
    assert not reply["ok"] and "DRM" in reply["error"]
    assert len(reply["error"]) <= 200
    assert len(caplog.text) < 4500


def test_calibre_missing(worker, monkeypatch):
    real_which = shutil.which
    monkeypatch.setattr(
        converter.shutil,
        "which",
        lambda name: None if name == "ebook-convert" else real_which(name),
    )
    job = make_job(worker)
    with serving(worker):
        reply = request(worker, {"job": job.name, "ext": "mobi"})
    assert reply["code"] == "unsupported_format"


def copy_via_socket(worker, tmp_path):
    source = tmp_path / "uploaded"
    source.write_bytes(b"input")
    with IncomingBlob(tmp_path / "private", 1024) as output:
        SocketConverter(worker).convert(source, output)
        output.finish()
        return output.path.read_bytes()


def test_socket_client_success_and_cleanup(worker, tmp_path):
    with serving(worker):
        assert copy_via_socket(worker, tmp_path) == b"converted bytes"
    assert list(worker.convert_spool_dir.iterdir()) == []
    assert list((tmp_path / "private" / "tmp").iterdir()) == []


@pytest.mark.parametrize(
    "kind",
    [
        "outside_symlink",
        "tenant_blob_symlink",
        "job_symlink",
        "fifo",
        "dir",
        "oversize",
    ],
)
def test_hostile_spool_output_rejected(worker, tmp_path, monkeypatch, kind):
    # The worker may control the entire job dir, but never private app files.
    outside = BlobStore(tmp_path / "another-tenant").path("a" * 64)
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"private tenant bytes")
    external_dir = tmp_path / "external-dir"
    external_dir.mkdir()
    (external_dir / "out.epub").write_bytes(b"outside output")

    def hostile(settings, job):
        output = job / "out.epub"
        if kind == "outside_symlink":
            output.symlink_to(external_dir / "out.epub")
        elif kind == "tenant_blob_symlink":
            output.symlink_to(outside)
        elif kind == "job_symlink":
            shutil.rmtree(job)
            job.symlink_to(external_dir, target_is_directory=True)
        elif kind == "fifo":
            os.mkfifo(output)
        elif kind == "dir":
            output.mkdir()
        else:
            output.write_bytes(b"x" * 1025)
        return {"ok": True}

    monkeypatch.setattr(converter, "run_conversion", hostile)
    with serving(worker), pytest.raises(ApiError) as error:
        copy_via_socket(worker, tmp_path)
    assert error.value.status == 422 and error.value.code == "conversion_failed"
    assert outside.read_bytes() == b"private tenant bytes"
    assert (external_dir / "out.epub").read_bytes() == b"outside output"
    assert list(worker.convert_spool_dir.iterdir()) == []
    assert list((tmp_path / "private" / "tmp").iterdir()) == []


def test_spool_space_check(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(
        converter.os, "fstatvfs", lambda _: SimpleNamespace(f_bavail=2, f_frsize=1)
    )
    with pytest.raises(ApiError) as error:
        copy_via_socket(worker, tmp_path)
    assert error.value.status == 503
    assert list(worker.convert_spool_dir.iterdir()) == []


def test_absent_socket_fails_and_cleans(worker, tmp_path):
    with pytest.raises(ApiError) as error:
        copy_via_socket(worker, tmp_path)
    assert error.value.code == "conversion_failed"
    assert list(worker.convert_spool_dir.iterdir()) == []


@pytest.mark.parametrize("side", ["app", "worker"])
def test_concurrency_waits_for_slot(worker, tmp_path, monkeypatch, side):
    active = 0
    peak = 0
    guard = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def work():
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        entered.set()
        assert release.wait(5)
        with guard:
            active -= 1

    if side == "app":
        client = SocketConverter(worker)
        monkeypatch.setattr(client, "_convert", lambda *args: work())

        def invoke(_):
            client.convert(tmp_path / "ignored", None)

        manager = nullcontext()
    else:
        monkeypatch.setattr(
            converter, "run_conversion", lambda *args: work() or {"ok": True}
        )
        jobs = [make_job(worker) for _ in range(2)]

        def invoke(index):
            assert request(worker, {"job": jobs[index].name, "ext": "mobi"})["ok"]

        manager = serving(worker)
    with manager, ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(invoke, index) for index in range(2)]
        assert entered.wait(3)
        time.sleep(0.1)
        assert peak == 1 and all(not future.done() for future in futures)
        release.set()
        for future in futures:
            future.result(timeout=5)
    assert peak == 1


def test_app_socket_deadline_and_cleanup(worker, tmp_path, monkeypatch):
    def slow_worker(*args):
        time.sleep(0.2)
        return {"ok": True}

    monkeypatch.setattr(converter, "run_conversion", slow_worker)
    client = SocketConverter(worker)
    client.timeout = 0.05
    source = tmp_path / "input"
    source.write_bytes(b"input")
    with serving(worker), IncomingBlob(tmp_path / "private", 1024) as output:
        with pytest.raises(ApiError) as error:
            client.convert(source, output)
    assert error.value.code == "conversion_failed"
    assert list(worker.convert_spool_dir.iterdir()) == []


def test_output_stream_is_bounded_even_if_stat_size_lies(worker, tmp_path, monkeypatch):
    real_stat = converter.os.fstat

    def small_stat(fd):
        fields = list(real_stat(fd))
        fields[6] = 0
        return os.stat_result(fields)

    def huge_output(settings, job):
        (job / "out.epub").write_bytes(b"x" * 1025)
        return {"ok": True}

    monkeypatch.setattr(converter, "run_conversion", huge_output)
    monkeypatch.setattr(converter.os, "fstat", small_stat)
    with serving(worker), pytest.raises(ApiError) as error:
        copy_via_socket(worker, tmp_path)
    assert error.value.code == "conversion_failed"


def test_converter_cli_starts_without_database(monkeypatch):
    from booksync import cli

    settings_seen = []
    monkeypatch.setattr(converter, "serve", settings_seen.append)
    monkeypatch.setenv("BOOKSYNC_DATABASE_URL", "not-a-database-url")

    def no_database(*args):
        pytest.fail("Converter CLI opened an application database")

    monkeypatch.setattr(cli, "create_db_engine", no_database)
    assert cli.main(["converter-serve"]) == 0
    assert len(settings_seen) == 1
