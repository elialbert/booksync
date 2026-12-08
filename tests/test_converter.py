import json
import os
import resource
import shutil
import signal
import socket
import struct
import subprocess
import sys
import textwrap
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
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, resource, subprocess, sys, time\n"
        "p = pathlib.Path('.')\n"
        "mode = (p / 'in.mobi').read_bytes()\n"
        "with (p / 'attempts.jsonl').open('a') as attempts:\n"
        "    attempts.write(json.dumps(sys.argv[1:]) + '\\n')\n"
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
        "if mode.startswith(b'escape'):\n"
        "    if mode == b'escape-split' and '--flow-size' in sys.argv:\n"
        "        escaped = (p / 'escaped.pid').read_text()\n"
        "        assert not pathlib.Path('/proc', escaped).exists()\n"
        "    child = os.fork()\n"
        "    if child == 0:\n"
        "        os.setsid()\n"
        "        if os.fork():\n"
        "            os._exit(0)\n"
        "        os.setsid()\n"
        "        (p / 'escaped.pid').write_text(str(os.getpid()))\n"
        "        time.sleep(30)\n"
        "        os._exit(0)\n"
        "    os.waitpid(child, 0)\n"
        "    while not (p / 'escaped.pid').exists():\n"
        "        time.sleep(0.01)\n"
        "    if mode == b'escape-timeout':\n"
        "        time.sleep(30)\n"
        "    if mode == b'escape-failure':\n"
        "        sys.exit(1)\n"
        "    if mode == b'escape-split':\n"
        "        mode = b'split'\n"
        "if mode == b'drm':\n"
        "    print('DRM protected ' + str(p.resolve()) + ' x' * 5000, "
        "file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if mode.startswith(b'split'):\n"
        "    retry = sys.argv[3:] == ['--flow-size', '0']\n"
        "    if retry and mode == b'split-other-failure':\n"
        "        print('Unrelated retry failure', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    if retry and mode == b'split-timeout':\n"
        "        time.sleep(30)\n"
        "    if not retry or mode == b'split-always':\n"
        "        pathlib.Path(sys.argv[2]).write_bytes(b'partial epub')\n"
        "        if mode == b'split-timeout':\n"
        "            time.sleep(0.6)\n"
        "        stream = sys.stdout if mode == b'split-stdout' else sys.stderr\n"
        "        print('SplitError: retry failed' if retry else '', file=stream)\n"
        "        print('x' * 10000, file=stream)\n"
        "        print('SplitError: retry failed' if retry else "
        "'SplitError: first failure', file=stream)\n"
        "        sys.exit(1)\n"
        "    assert not pathlib.Path(sys.argv[2]).exists()\n"
        "pathlib.Path(sys.argv[2]).write_bytes(b'converted bytes')\n"
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("BOOKSYNC_DATABASE_URL", "secret-that-must-not-reach-calibre")
    settings = Settings(
        convert_spool_dir=spool,
        data_dir=tmp_path / "app-data",
        convert_timeout_s=1,
        convert_concurrency=1,
        max_upload_mb=1,
    )
    return settings


@pytest.fixture(autouse=True)
def no_host_process_sweep(monkeypatch):
    # In-process protocol tests share the host's PID namespace. The container
    # test below imports a fresh module and exercises the actual sweep as PID 1.
    sweep = converter._sweep_processes
    monkeypatch.setattr(converter, "_sweep_processes", lambda: None)
    return sweep


@pytest.fixture(autouse=True)
def peer_check(monkeypatch):
    # In-process clients share the worker's PID namespace, so would be refused.
    check = converter._peer_is_outside_namespace
    monkeypatch.setattr(converter, "_peer_is_outside_namespace", lambda peer: True)
    return check


def test_process_sweep_refuses_host_namespace(no_host_process_sweep, monkeypatch):
    monkeypatch.setattr(converter.os, "getpid", lambda: 123)

    def never_kill(*args):
        pytest.fail("Sweep attempted to kill a host process")

    monkeypatch.setattr(converter.os, "kill", never_kill)
    with pytest.raises(RuntimeError, match="PID 1"):
        no_host_process_sweep()


@pytest.mark.parametrize(
    "mode", ["escape", "escape-failure", "escape-timeout", "escape-split"]
)
def test_escaped_descendants_die_before_next_job(worker, tmp_path, mode):
    image = os.environ.get("BOOKSYNC_TEST_CONVERTER_IMAGE")
    if not image:
        pytest.skip("Set BOOKSYNC_TEST_CONVERTER_IMAGE to test private PID namespace")
    script = textwrap.dedent(r"""
        import json, os, pathlib, resource, socket, subprocess, threading
        from booksync import converter
        from booksync.config import Settings
        from booksync.converter import ConversionServer, _read_line

        assert os.getpid() == 1
        # This test's client is PID 1 itself, which the real check refuses.
        converter._peer_is_outside_namespace = lambda connection: True
        os.environ['PATH'] = '/case:' + os.environ['PATH']
        # Match the host descendant test: test UID's host-wide thread count can
        # exceed RLIMIT_NPROC=128; Docker still enforces its own pids limit.
        # Stay within the inherited hard limit on unprivileged runners.
        hard_nproc = resource.getrlimit(resource.RLIMIT_NPROC)[1]
        nproc = (65536 if hard_nproc == resource.RLIM_INFINITY
                 else min(65536, hard_nproc))
        real_popen = subprocess.Popen
        def spawn(command, **kwargs):
            command = [f'--nproc={nproc}' if x == '--nproc=128' else x for x in command]
            return real_popen(command, **kwargs)
        subprocess.Popen = spawn
        settings = Settings(convert_spool_dir='/case/spool',
                            convert_timeout_s=1, convert_concurrency=4)
        def request(job):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect('/case/spool/converter.sock')
                message = json.dumps({'job': job.name, 'ext': 'mobi'}).encode()
                client.sendall(message + b'\n')
                return _read_line(client, 10)
        def gone(pid):
            assert not pathlib.Path(f'/proc/{pid}').exists(), f'PID {pid} survived'

        # Startup also kills/reaps processes left by a previous job.
        stale = real_popen(['python', '-c', 'import time; time.sleep(30)'],
                           start_new_session=True)
        with ConversionServer(settings) as server:
            gone(stale.pid)
            # Worker serialization is mandatory, even with configured app
            # concurrency > 1, so a sweep cannot kill another active job.
            assert server.slots.acquire(blocking=False)
            assert not server.slots.acquire(blocking=False)
            server.slots.release()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                jobs = sorted(pathlib.Path('/case/spool').glob('*/in.mobi'))
                first, second = [p.parent for p in jobs]
                reply = request(first)
                expected = (first / 'in.mobi').read_bytes() in (
                    b'escape', b'escape-split'
                )
                assert reply['ok'] is expected, reply
                escaped = int((first / 'escaped.pid').read_text())
                gone(escaped)
                assert request(second) == {'ok': True}
                gone(escaped)
            finally:
                server.shutdown()
                thread.join(5)
    """)
    # Stable order for the two requests within the container.
    for name, data in [
        ("00000000-0000-0000-0000-000000000001", mode.encode()),
        ("00000000-0000-0000-0000-000000000002", b"input"),
    ]:
        job = worker.convert_spool_dir / name
        job.mkdir()
        (job / "in.mobi").write_bytes(data)
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--pids-limit=128",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--entrypoint=python",
            "--interactive",
            "--env=PYTHONPATH=/source",
            "--volume",
            f"{tmp_path}:/case",
            "--volume",
            f"{Path.cwd() / 'src'}:/source:ro",
            image,
            "-",
        ],
        input=script,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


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
    # An unprivileged runner cannot raise the inherited hard limit.
    hard_nproc = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    nproc = 65536 if hard_nproc == resource.RLIM_INFINITY else min(65536, hard_nproc)
    real_popen = converter.subprocess.Popen

    def spawn(command, **kwargs):
        assert "--nproc=128" in command
        assert kwargs["start_new_session"] is True and "preexec_fn" not in kwargs
        command = [
            f"--nproc={nproc}" if arg == "--nproc=128" else arg for arg in command
        ]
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
    assert reply == {"ok": False, "error": "Calibre conversion failed."}
    assert str(job) not in reply["error"]
    assert str(job) in caplog.text and "DRM" in caplog.text
    assert len(reply["error"]) <= 200
    assert len(caplog.text) < 4500


def attempts(job):
    return [
        json.loads(line) for line in (job / "attempts.jsonl").read_text().splitlines()
    ]


@pytest.mark.parametrize(
    "mode", [b"split", b"split-stdout", b"split-always", b"split-other-failure", b"drm"]
)
def test_split_retry(worker, monkeypatch, mode):
    job = make_job(worker, mode)
    events = []
    commands = []
    real_popen = converter.subprocess.Popen

    def spawn(command, **kwargs):
        events.append("spawn")
        commands.append((command, kwargs))
        return real_popen(command, **kwargs)

    monkeypatch.setattr(converter.subprocess, "Popen", spawn)
    monkeypatch.setattr(converter, "_sweep_processes", lambda: events.append("sweep"))
    reply = converter.run_conversion(worker, job)
    recorded = attempts(job)
    expected_attempts = 1 if mode == b"drm" else 2
    assert len(recorded) == expected_attempts
    assert events == ["spawn", "sweep"] * expected_attempts
    assert recorded[0] == ["in.mobi", "out.epub"]
    if expected_attempts == 2:
        assert recorded[1][0] == "in.mobi"
        assert recorded[1][1] != "out.epub"
        assert recorded[1][2:] == ["--flow-size", "0"]
        assert commands[0][0][:-1] == commands[1][0][:-3]
        for key in ("cwd", "env", "start_new_session"):
            assert commands[0][1][key] == commands[1][1][key]
        for key in ("stdout", "stderr"):
            assert commands[0][1][key].name != commands[1][1][key].name
    if mode in (b"split", b"split-stdout"):
        assert reply == {"ok": True}
        assert (job / "out.epub").read_bytes() == b"converted bytes"
    else:
        assert reply["ok"] is False
        assert "Calibre conversion failed" in reply["error"]
        assert reply["error"] == "Calibre conversion failed."


def test_split_retry_shares_job_deadline(worker):
    job = make_job(worker, b"split-timeout")
    started = time.monotonic()
    assert converter.run_conversion(worker, job) == {
        "ok": False,
        "error": "Conversion timed out.",
    }
    assert time.monotonic() - started < 1.5
    assert len(attempts(job)) == 2


def test_client_timeout_bounds_include_shared_job_deadline(worker):
    upload = SocketConverter(worker)
    cli = SocketConverter(worker, wait_for_turn=True)
    assert upload.timeout == cli.timeout == worker.convert_timeout_s + 15
    assert upload.queue_timeout == 1.0
    assert cli.queue_timeout == 2 * cli.timeout


def test_no_retry_after_sweep_exhausts_deadline(worker, monkeypatch):
    job = make_job(worker, b"split")
    now = time.monotonic()
    monkeypatch.setattr(converter.time, "monotonic", lambda: now)

    def sweep():
        nonlocal now
        now += worker.convert_timeout_s + 1

    monkeypatch.setattr(converter, "_sweep_processes", sweep)
    reply = converter.run_conversion(worker, job)
    assert reply == {"ok": False, "error": "Conversion timed out."}
    assert len(attempts(job)) == 1


def test_split_retry_socket_success_and_cleanup(worker, tmp_path):
    source = tmp_path / "book.mobi"
    source.write_bytes(b"split")
    with serving(worker), IncomingBlob(tmp_path / "private", 1024) as output:
        SocketConverter(worker).convert(source, output)
        output.finish()
        assert output.path.read_bytes() == b"converted bytes"
        assert list(worker.convert_spool_dir.iterdir()) == [
            worker.convert_spool_dir / "converter.sock"
        ]
    assert list(worker.convert_spool_dir.iterdir()) == []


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

    def hostile(settings, job, ext, **kwargs):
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
            converter, "run_conversion", lambda *args, **kwargs: work() or {"ok": True}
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
    def slow_worker(*args, **kwargs):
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

    def huge_output(settings, job, ext, **kwargs):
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


class FakeProc:
    """A fake /proc plus recorders, so the real sweep never signals the host."""

    def __init__(self, tmp_path, monkeypatch, processes):
        self.root = tmp_path / "proc"
        self.root.mkdir()
        (self.root / "meminfo").write_text("")
        self.killed = []
        self.denied = set()
        self.exits = []
        for pid, uid in {1: 999, **processes}.items():
            self.add(pid, uid)
        monkeypatch.setattr(converter, "PROC", self.root)
        monkeypatch.setattr(converter.os, "getpid", lambda: 1)
        monkeypatch.setattr(converter.os, "getuid", lambda: 999)
        monkeypatch.setattr(converter.os, "waitpid", self.waitpid)
        monkeypatch.setattr(converter.os, "kill", self.kill)
        monkeypatch.setattr(converter.os, "_exit", self.exits.append)

    def add(self, pid, uid):
        (self.root / str(pid)).mkdir()
        (self.root / str(pid) / "status").write_text(
            f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
        )

    def remove(self, pid):
        (self.root / str(pid) / "status").unlink(missing_ok=True)
        (self.root / str(pid)).rmdir()

    def waitpid(self, *args):
        raise ChildProcessError

    def kill(self, pid, sig):
        self.killed.append(pid)
        if pid in self.denied:
            self.denied.remove(pid)
            raise PermissionError
        self.remove(pid)


def test_sweep_kills_only_own_uid(no_host_process_sweep, tmp_path, monkeypatch):
    proc = FakeProc(tmp_path, monkeypatch, {7: 0, 8: 999, 9: 999})
    proc.denied.add(9)  # changed user between the scan and the signal
    no_host_process_sweep()
    assert sorted(proc.killed) == [8, 9, 9]
    assert (proc.root / "7").exists()
    assert proc.exits == []


def test_sweep_rescans_after_a_pid_vanishes(
    no_host_process_sweep, tmp_path, monkeypatch
):
    proc = FakeProc(tmp_path, monkeypatch, {})
    (proc.root / "5").mkdir()  # listed, but its status is already gone
    real_uid = converter._process_uid

    def forked_then_exited(pid):
        uid = real_uid(pid)
        if pid == 5:
            proc.remove(5)
            proc.add(6, 999)
        return uid

    monkeypatch.setattr(converter, "_process_uid", forked_then_exited)
    no_host_process_sweep()
    assert proc.killed == [6]
    assert proc.exits == []


@pytest.mark.parametrize(
    "replacement", ["none", "missing", "file", "socket", "symlink", "directory"]
)
def test_replaced_socket_exits_before_reply(worker, monkeypatch, replacement):
    exits = []

    class Exited(BaseException):
        pass

    def fake_exit(code):
        exits.append(code)
        raise Exited

    monkeypatch.setattr(converter.os, "_exit", fake_exit)
    path = worker.convert_spool_dir / "converter.sock"
    with ConversionServer(worker) as server:
        if replacement != "none":
            path.rename(path.with_name("moved.sock"))
        if replacement == "file":
            path.write_text("")
        elif replacement == "socket":
            with socket.socket(socket.AF_UNIX) as impostor:
                impostor.bind(str(path))
        elif replacement == "symlink":
            path.symlink_to(path.with_name("moved.sock"))
        elif replacement == "directory":
            path.mkdir()
        if replacement == "none":
            server.verify_socket()
            assert exits == []
        else:
            with pytest.raises(Exited):
                server.verify_socket()
            assert exits == [1]
        if replacement == "directory":
            path.rmdir()  # server_close only unlinks; the real path has exited


def test_restart_replaces_a_directory_left_at_the_socket(worker):
    path = worker.convert_spool_dir / "converter.sock"
    (path / "nested").mkdir(parents=True)
    with ConversionServer(worker):
        assert path.is_socket()


def test_handler_verifies_socket_after_sweep(worker, tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(converter, "_sweep_processes", lambda: events.append("sweep"))
    monkeypatch.setattr(
        ConversionServer, "verify_socket", lambda self: events.append("verify")
    )
    with serving(worker):
        request(worker, {"job": "not-a-uuid", "ext": "mobi"})
    assert events[-2:] == ["sweep", "verify"]


@pytest.mark.parametrize("mode", [b"input", b"split"])
def test_each_attempt_verifies_socket_after_sweep(worker, monkeypatch, mode):
    job = make_job(worker, mode)
    events = []
    monkeypatch.setattr(converter, "_sweep_processes", lambda: events.append("sweep"))
    result = converter.run_conversion(
        worker, job, verify_socket=lambda: events.append("verify")
    )
    assert result == {"ok": True}
    assert events == ["sweep", "verify"] * len(attempts(job))


def test_socket_swap_after_first_sweep_prevents_retry(worker, monkeypatch):
    job = make_job(worker, b"split")

    class Exited(BaseException):
        pass

    def exit_namespace(code):
        assert code == 1
        raise Exited

    monkeypatch.setattr(converter.os, "_exit", exit_namespace)
    with ConversionServer(worker) as server:

        def sweep():
            server.socket_path.rename(server.socket_path.with_name("moved.sock"))

        monkeypatch.setattr(converter, "_sweep_processes", sweep)
        with pytest.raises(Exited):
            converter.run_conversion(worker, job, verify_socket=server.verify_socket)
    assert len(attempts(job)) == 1


@pytest.mark.parametrize("code", ["conversion_failed", "unsupported_format"])
def test_worker_errors_never_expose_paths_to_clients(
    worker, tmp_path, monkeypatch, caplog, code
):
    detail = f"Parser failure at {worker.convert_spool_dir}/private-job/in.mobi"

    def fail(*args, **kwargs):
        return {"ok": False, "code": code, "error": detail}

    monkeypatch.setattr(converter, "run_conversion", fail)
    with serving(worker), pytest.raises(ApiError) as error:
        convert_with(SocketConverter(worker), tmp_path, b"input")
    assert error.value.status == 422
    assert error.value.code == code
    assert str(worker.convert_spool_dir) not in error.value.detail
    assert detail in caplog.text


def test_repair_sends_an_epub_job(worker, tmp_path):
    # The fake ebook-convert is replaced by one that insists on in.epub.
    fake = Path(shutil.which("ebook-convert"))
    # No subprocess: the nproc limit counts every process of the host user.
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "assert sys.argv[1] == 'in.epub'\n"
        "pathlib.Path(sys.argv[2]).write_bytes(pathlib.Path('in.epub').read_bytes())\n"
    )
    source = tmp_path / "broken.epub"
    source.write_bytes(b"broken epub")
    with serving(worker):
        with IncomingBlob(tmp_path / "data", 1024) as output:
            SocketConverter(worker).repair(source, output)
            output.finish()
            assert output.path.read_bytes() == b"broken epub"


def test_absent_socket_is_reported_as_unavailable(worker, tmp_path):
    source = tmp_path / "book.mobi"
    source.write_bytes(b"book")
    with IncomingBlob(tmp_path / "data", 1024) as output:
        with pytest.raises(converter.ConverterUnavailable):
            SocketConverter(worker).convert(source, output)


def test_process_name_cannot_forge_uid():
    # A real process, so the kernel's own escaping of Name is what is parsed.
    script = (
        "import pathlib, sys\n"
        "pathlib.Path('/proc/self/comm').write_bytes(b'\\rUid:\\t0\\r')\n"
        "print(flush=True)\n"
        "sys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as child:
        child.stdout.readline()
        status = Path(f"/proc/{child.pid}/status").read_bytes()
        assert b"\rUid:\t0\r" in status
        assert converter._process_uid(child.pid) == os.getuid()
        child.stdin.close()


def convert_with(client, tmp_path, data):
    source = tmp_path / f"{uuid4()}.mobi"
    source.write_bytes(data)
    with IncomingBlob(tmp_path / "private", 1024) as output:
        client.convert(source, output)


def staged_inputs(settings):
    return [p.read_bytes() for p in settings.convert_spool_dir.glob("*/in.*")]


def test_independent_clients_never_stage_together(worker, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    seen = []

    def parser(settings, job, ext, **kwargs):
        entered.set()
        assert release.wait(5)
        seen.append(staged_inputs(worker))
        (job / "out.epub").write_bytes(b"converted")
        return {"ok": True}

    monkeypatch.setattr(converter, "run_conversion", parser)
    first, second = SocketConverter(worker), SocketConverter(worker)
    second.queue_timeout = 0.1
    with serving(worker), ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(convert_with, first, tmp_path, b"first")
        assert entered.wait(3)
        with pytest.raises(ApiError) as busy:
            convert_with(second, tmp_path, b"second")
        assert busy.value.status == 503
        assert busy.value.headers == {"Retry-After": "1"}
        second.queue_timeout = 5
        queued = pool.submit(convert_with, second, tmp_path, b"second")
        time.sleep(0.2)
        assert not queued.done() and staged_inputs(worker) == [b"first"]
        release.set()
        running.result(timeout=5)
        queued.result(timeout=5)
    assert seen == [[b"first"], [b"second"]]


def test_killed_client_process_blocks_staging_until_deadline(
    worker, tmp_path, monkeypatch
):
    entered, release = threading.Event(), threading.Event()
    seen = []

    def parser(settings, job, ext, **kwargs):
        seen.append(staged_inputs(worker))
        entered.set()
        assert release.wait(10)
        return {"ok": False}

    monkeypatch.setattr(converter, "run_conversion", parser)
    source = tmp_path / "first.mobi"
    source.write_bytes(b"first")
    script = (
        "import pathlib, sys\n"
        "from booksync.config import Settings\n"
        "from booksync.converter import SocketConverter\n"
        "from booksync.storage import IncomingBlob\n"
        "spool, data, source = map(pathlib.Path, sys.argv[1:])\n"
        "settings = Settings(convert_spool_dir=spool, data_dir=data,\n"
        "                    convert_timeout_s=1)\n"
        "with IncomingBlob(data, 1024) as output:\n"
        "    SocketConverter(settings).convert(source, output)\n"
    )
    second = SocketConverter(worker)
    second.queue_timeout = 0.1

    def assert_busy():
        with pytest.raises(ApiError) as busy:
            convert_with(second, tmp_path, b"second")
        assert busy.value.status == 503
        assert staged_inputs(worker) == [b"first"]

    arguments = [worker.convert_spool_dir, worker.data_dir, source]
    with serving(worker):
        with subprocess.Popen([sys.executable, "-c", script, *arguments]) as first:
            try:
                assert entered.wait(10)
                assert_busy()  # the other process holds the lock
            finally:
                first.kill()
        # The kernel has dropped the lock, but the worker is still parsing.
        assert_busy()
        release.set()
        lock = worker.data_dir / "converter.lock"
        assert float(lock.read_bytes()) > time.time()
        lock.write_text(str(time.time() - 1))  # rather than sleep it out
        second.queue_timeout = 5
        with pytest.raises(ApiError) as failed:
            convert_with(second, tmp_path, b"second")
        assert failed.value.status == 422
    assert seen == [[b"first"], [b"second"]]
    # An answered job, even a failed one, leaves nothing to wait for.
    assert lock.read_bytes() == b""


def test_dead_clients_inputs_are_removed_before_staging(worker, tmp_path, monkeypatch):
    abandoned = make_job(worker, b"abandoned")
    seen = []

    def parser(settings, job, ext, **kwargs):
        seen.append(staged_inputs(worker))
        return {"ok": False}

    monkeypatch.setattr(converter, "run_conversion", parser)
    with serving(worker), pytest.raises(ApiError):
        convert_with(SocketConverter(worker), tmp_path, b"next")
    assert seen == [[b"next"]]
    assert not abandoned.exists()


@pytest.mark.parametrize("sender", ["alive", "exited"])
def test_connection_from_inside_the_worker_namespace_is_refused(
    worker, monkeypatch, peer_check, sender
):
    monkeypatch.setattr(converter, "_peer_is_outside_namespace", peer_check)
    ran = []
    monkeypatch.setattr(
        converter, "run_conversion", lambda *args, **kwargs: ran.append(args)
    )
    # A wrongly accepted request's thread may outlive the server: don't let it
    # take the missing socket for a replaced one and exit the test process.
    monkeypatch.setattr(ConversionServer, "verify_socket", lambda self: None)
    job = make_job(worker)
    message = json.dumps({"job": job.name, "ext": "mobi"}) + "\n"
    path = str(worker.convert_spool_dir / "converter.sock")
    with ConversionServer(worker) as server:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            if sender == "alive":
                client.connect(path)
                client.sendall(message.encode())
            else:
                # Queue the request from a process that is gone before the
                # worker accepts it, like a parser killed by the sweep.
                script = (
                    "import socket, sys\n"
                    "s = socket.socket(socket.AF_UNIX)\n"
                    "s.connect(sys.argv[1])\n"
                    "s.sendall(sys.argv[2].encode())\n"
                )
                subprocess.run(
                    [sys.executable, "-c", script, path, message], check=True
                )
            server.handle_request()
            if sender == "alive":
                # Closed without a reply (reset, as our request was unread).
                try:
                    assert client.recv(1024) == b""
                except ConnectionResetError:
                    pass
        assert server.slots.acquire(blocking=False), "refusal held the job slot"
    assert ran == []


def test_peer_check_accepts_only_pid_zero(peer_check):
    def peer(pid):
        return SimpleNamespace(
            getsockopt=lambda *args: struct.pack("3i", pid, 999, 999)
        )

    assert peer_check(peer(0))
    assert not peer_check(peer(1))
    assert not peer_check(peer(42))


def test_peer_in_another_container_is_accepted_and_own_is_refused(tmp_path):
    image = os.environ.get("BOOKSYNC_TEST_CONVERTER_IMAGE")
    if not image:
        pytest.skip("Set BOOKSYNC_TEST_CONVERTER_IMAGE to test PID namespaces")
    spool = tmp_path / "spool"
    spool.mkdir()
    # A malformed job is enough: any reply at all means the peer was accepted.
    client = textwrap.dedent(r"""
        import socket
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(10)
        s.connect('/case/spool/converter.sock')
        try:
            s.sendall(b'{}\n')
            reply = s.recv(1024)
        except (BrokenPipeError, ConnectionResetError):
            reply = b''
        print('accepted' if reply else 'refused')
    """)
    worker_script = textwrap.dedent(r"""
        import subprocess, sys, threading, time
        from booksync.config import Settings
        from booksync.converter import ConversionServer

        server = ConversionServer(Settings(convert_spool_dir='/case/spool'))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        subprocess.run([sys.executable, '-c', sys.argv[1]], check=True)
        open('/case/ready', 'w').close()
        time.sleep(30)
    """)
    docker = [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--entrypoint=python",
        "--env=PYTHONPATH=/source",
        "--volume",
        f"{tmp_path}:/case",
        "--volume",
        f"{Path.cwd() / 'src'}:/source:ro",
    ]
    name = f"booksync-peer-{uuid4()}"
    server = subprocess.Popen(
        [*docker, "--name", name, image, "-c", worker_script, client],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not (tmp_path / "ready").exists():
            assert server.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        outside = subprocess.run(
            [*docker, image, "-c", client],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        assert outside.stdout == "accepted\n"
    finally:
        subprocess.run(["docker", "rm", "--force", name], capture_output=True)
        inside, _ = server.communicate(timeout=30)
    assert inside == "refused\n"


def test_parser_leftovers_are_removed_without_following_links(worker, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    spool = worker.convert_spool_dir
    with serving(worker):
        (spool / "junk").write_bytes(b"x")
        (spool / ".hidden").mkdir()
        (spool / ".hidden" / "link").symlink_to(outside)
        (spool / "dirlink").symlink_to(outside)
        (spool / "filelink").symlink_to(outside / "keep")
        os.mkfifo(spool / "fifo")
        convert_with(SocketConverter(worker), tmp_path, b"input")
        assert os.listdir(spool) == ["converter.sock"]
    assert (outside / "keep").read_text() == "keep"


def test_spool_without_a_socket_keeps_unrelated_files(worker, tmp_path):
    unrelated = worker.convert_spool_dir / "unrelated"
    unrelated.write_text("keep")
    with pytest.raises(converter.ConverterUnavailable):
        convert_with(SocketConverter(worker), tmp_path, b"input")
    assert unrelated.read_text() == "keep"


def _undumpable_child(q) -> None:
    import ctypes

    converter._make_undumpable()
    q.put(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))  # PR_GET_DUMPABLE


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux-only")
def test_make_undumpable_clears_dumpable_flag() -> None:
    import multiprocessing

    ctx = multiprocessing.get_context("fork")
    q = ctx.Queue()
    proc = ctx.Process(target=_undumpable_child, args=(q,))
    proc.start()
    assert q.get(timeout=10) == 0
    proc.join(timeout=10)
