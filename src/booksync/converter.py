"""Socket conversion seam and the isolated Calibre worker.

The app never executes a parser or trusts a pathname returned by the worker.
Only a bounded copy from an opened regular-file fd crosses into private storage.
"""

import ctypes
import fcntl
import json
import logging
import os
import shutil
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol, cast
from uuid import UUID, uuid4

from booksync.config import Settings
from booksync.errors import ApiError
from booksync.storage import CHUNK_SIZE, IncomingBlob

logger = logging.getLogger(__name__)
MAX_MESSAGE = 8192
PROC = Path("/proc")
INPUT_EXTENSIONS = ("mobi", "epub")


def conversion_failed(detail: str) -> ApiError:
    return ApiError(422, "conversion_failed", "Conversion failed", detail[:200])


class ConverterUnavailable(ApiError):
    """The worker could not be reached or did not answer.

    Over HTTP this is the same response as any other failed conversion; bulk
    import catches the type to stop sending work to a dead converter.
    """

    def __init__(self) -> None:
        super().__init__(
            422,
            "conversion_failed",
            "Conversion failed",
            "Converter unavailable or unsafe output.",
        )


class Converter(Protocol):
    def convert(self, source: Path, output: IncomingBlob) -> None:
        """Copy converted bytes into app-private output, or raise ApiError."""
        ...

    def repair(self, source: Path, output: IncomingBlob) -> None:
        """Rewrite a malformed EPUB into output, or raise ApiError."""
        ...


def _read_line(connection: socket.socket, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    data = bytearray()
    while b"\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Converter protocol timed out")
        connection.settimeout(remaining)
        chunk = connection.recv(min(1024, MAX_MESSAGE + 1 - len(data)))
        if not chunk:
            raise ValueError("Incomplete converter reply")
        data.extend(chunk)
        if len(data) > MAX_MESSAGE:
            raise ValueError("Converter message too large")
    message = json.loads(data.split(b"\n", 1)[0])
    if not isinstance(message, dict):
        raise ValueError("Invalid converter message")
    return message


def _copy_output(spool_fd: int, job: str, output: IncomingBlob) -> None:
    job_fd = os.open(job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=spool_fd)
    try:
        # NONBLOCK prevents a malicious FIFO from hanging before fstat rejects it.
        fd = os.open(
            "out.epub", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=job_fd
        )
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise conversion_failed("Converter output is not a regular file.")
            if info.st_size > output.max_size:
                raise conversion_failed("Converted EPUB exceeds the upload limit.")
            while chunk := source.read(CHUNK_SIZE):
                # Enforce the streaming bound too: fstat's size can change.
                if output.size + len(chunk) > output.max_size:
                    raise conversion_failed("Converted EPUB exceeds the upload limit.")
                output.write(chunk)
    finally:
        os.close(job_fd)


def _converter_busy() -> ApiError:
    return ApiError(
        503,
        "unavailable",
        "Converter busy",
        "Conversion queue is full. Retry shortly.",
        headers={"Retry-After": "1"},
    )


def _remove_job(spool_fd: int, job: str) -> None:
    try:
        # fd-relative rmtree does not follow symlinks. A parser may
        # have replaced the top-level job directory with a symlink.
        shutil.rmtree(job, dir_fd=spool_fd)
    except OSError:
        try:
            os.unlink(job, dir_fd=spool_fd)
        except OSError:
            logger.exception("Could not clean converter job %s", job)


def _is_job_name(name: str) -> bool:
    try:
        return str(UUID(name)) == name
    except ValueError:
        return False


def _remove_leftovers(spool_fd: int) -> None:
    """Delete dead clients' inputs and anything a parser left in the spool.

    Call only while holding the lock.
    """
    try:
        info = os.stat("converter.sock", dir_fd=spool_fd, follow_symlinks=False)
        # Without the worker's socket this may be a misconfigured directory
        # with files of its own: then remove only what is certainly a job.
        dedicated = stat.S_ISSOCK(info.st_mode)
    except FileNotFoundError:
        dedicated = False
    for name in os.listdir(spool_fd):
        if name != "converter.sock" and (dedicated or _is_job_name(name)):
            _remove_job(spool_fd, name)


class SocketConverter:
    """Client of the worker. Only one job at a time may be in the spool.

    The parser can read the whole spool, so every client (the app and any CLI
    import) takes a flock in the data directory, which the converter container
    does not mount, from staging its input until it has removed it.

    The kernel drops the lock if a client dies, and a client may give up on a
    reply, while the worker is still parsing. So the lock file also records the
    deadline of a job that has been sent and not answered; nothing is staged
    before it passes.
    """

    def __init__(self, settings: Settings, *, wait_for_turn: bool = False):
        self.spool = settings.convert_spool_dir
        self.lock_path = settings.data_dir / "converter.lock"
        # Both attempts share convert_timeout_s. Allow up to three five-second
        # namespace sweeps (one per attempt and the handler's final sweep).
        self.timeout = settings.convert_timeout_s + 15
        # Uploads fail fast; a bulk import can sit out other clients' jobs.
        self.queue_timeout = 2.0 * self.timeout if wait_for_turn else 1.0
        self.slots = threading.BoundedSemaphore(settings.convert_concurrency)

    def convert(self, source: Path, output: IncomingBlob) -> None:
        self._run(source, output, "mobi")

    def repair(self, source: Path, output: IncomingBlob) -> None:
        self._run(source, output, "epub")

    def _run(self, source: Path, output: IncomingBlob, ext: str) -> None:
        try:
            with self._turn() as lock_fd:
                self._convert(source, output, ext, lock_fd)
        except ApiError:
            raise
        except (OSError, ValueError) as exc:
            logger.error("Converter unavailable or unsafe output: %s", exc)
            raise conversion_failed("Converter unavailable or unsafe output.") from exc

    @contextmanager
    def _turn(self) -> Iterator[int]:
        """Hold the cross-process conversion lock, waiting a bounded time."""
        deadline = time.monotonic() + self.queue_timeout
        if not self.slots.acquire(timeout=self.queue_timeout):
            raise _converter_busy()
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        if not self._job_in_flight(fd):
                            break
                    if time.monotonic() >= deadline:
                        raise _converter_busy()
                    time.sleep(0.05)
                yield fd
            finally:
                os.close(fd)  # also releases the lock
        finally:
            self.slots.release()

    def _job_in_flight(self, lock_fd: int) -> bool:
        try:
            until = float(os.pread(lock_fd, 64, 0))
        except ValueError:
            return False
        # The upper bound keeps a clock step from blocking conversions for long.
        now = time.time()
        return now < until <= now + self.timeout

    def _convert(
        self, source: Path, output: IncomingBlob, ext: str, lock_fd: int
    ) -> None:
        try:
            spool_fd = os.open(self.spool, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            logger.error("Converter spool unavailable: %s", exc)
            raise ConverterUnavailable() from exc
        job = str(uuid4())
        created = False
        try:
            _remove_leftovers(spool_fd)
            space = os.fstatvfs(spool_fd)
            if space.f_bavail * space.f_frsize < 3 * source.stat().st_size:
                raise ApiError(
                    503,
                    "unavailable",
                    "Converter unavailable",
                    "Conversion spool is full.",
                )
            os.mkdir(job, mode=0o700, dir_fd=spool_fd)
            created = True
            job_fd = os.open(
                job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=spool_fd
            )
            try:
                fd = os.open(
                    f"in.{ext}",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=job_fd,
                )
                with os.fdopen(fd, "wb") as target, source.open("rb") as incoming:
                    shutil.copyfileobj(incoming, target, CHUNK_SIZE)
            finally:
                os.close(job_fd)
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.settimeout(self.timeout)
                    connection.connect(str(self.spool / "converter.sock"))
                    os.ftruncate(lock_fd, 0)
                    os.pwrite(lock_fd, str(time.time() + self.timeout).encode(), 0)
                    connection.sendall(
                        json.dumps({"job": job, "ext": ext}).encode() + b"\n"
                    )
                    reply = _read_line(connection, self.timeout)
                    # The worker replies only after killing the job's processes.
                    os.ftruncate(lock_fd, 0)
            except (OSError, ValueError) as exc:
                logger.error("Converter unavailable: %s", exc)
                raise ConverterUnavailable() from exc
            if reply.get("ok") is not True:
                error = str(reply.get("error", "Conversion failed."))
                logger.error("Converter rejected job %s: %s", job, error)
                if reply.get("code") == "unsupported_format":
                    raise ApiError(
                        422,
                        "unsupported_format",
                        "Unsupported format",
                        "Calibre is not installed.",
                    )
                # The worker and its parser can supply arbitrary paths or other
                # private text. Diagnostics belong only in the server log.
                raise conversion_failed("Calibre conversion failed.")
            _copy_output(spool_fd, job, output)
        finally:
            if created:
                _remove_job(spool_fd, job)
            os.close(spool_fd)


def _kill_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run_conversion(
    settings: Settings,
    job_dir: Path,
    ext: str = "mobi",
    *,
    verify_socket: Callable[[], None] | None = None,
) -> dict:
    """Runs only in converter-serve, never in the application process."""
    executable = shutil.which("ebook-convert")
    launcher = shutil.which("prlimit")
    if executable is None:
        return {
            "ok": False,
            "code": "unsupported_format",
            "error": "Calibre is not installed.",
        }
    if launcher is None:
        return {"ok": False, "error": "Converter resource launcher is not installed."}
    timeout = settings.convert_timeout_s
    command = [
        launcher,
        f"--as={2 * 1024**3}",
        f"--cpu={timeout + 10}",
        f"--fsize={settings.max_upload_mb * 1024**2}",
        "--nofile=256",
        "--nproc=128",
        "--",
        executable,
        f"in.{ext}",
        "out.epub",
    ]
    deadline = time.monotonic() + timeout
    try:
        for attempt in range(2):
            # Generate retry paths only after the first parser has been swept:
            # neither partial output nor parser-created log links are reused.
            prefix = f"retry-{uuid4()}-" if attempt else ""
            output_name = f"{prefix}out.epub"
            log_names = (f"{prefix}stderr.log", f"{prefix}stdout.log")
            attempt_command = [*command[:-1], output_name]
            if attempt:
                attempt_command.extend(["--flow-size", "0"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(attempt_command, timeout)
            process = None
            try:
                with (
                    (job_dir / log_names[1]).open("wb") as stdout,
                    (job_dir / log_names[0]).open("wb") as stderr,
                ):
                    process = subprocess.Popen(
                        attempt_command,
                        cwd=job_dir,
                        env={
                            "PATH": os.environ.get("PATH", os.defpath),
                            "HOME": str(job_dir),
                            "TMPDIR": str(job_dir),
                            "QT_QPA_PLATFORM": "offscreen",
                        },
                        stdout=stdout,
                        stderr=stderr,
                        start_new_session=True,
                    )
                    returncode = process.wait(
                        timeout=max(0, deadline - time.monotonic())
                    )
                    # Kill descendants even if the parent returned normally.
                    _kill_group(process)
            except BaseException:
                if process is not None:
                    _kill_group(process)
                raise
            finally:
                _sweep_processes()
                if verify_socket is not None:
                    verify_socket()
            if not returncode:
                if attempt:
                    os.replace(job_dir / output_name, job_dir / "out.epub")
                return {"ok": True}
            diagnostics, split_error = _diagnostics(job_dir, log_names, deadline)
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(attempt_command, timeout)
            logger.warning("Calibre failed: %s", diagnostics)
            if not attempt and split_error:
                continue
            return {"ok": False, "error": "Calibre conversion failed."}
    except subprocess.TimeoutExpired:
        logger.warning("Calibre timed out in job %s", job_dir.name)
        return {"ok": False, "error": "Conversion timed out."}
    except OSError:
        logger.exception("Calibre launcher failed")
        return {"ok": False, "error": "Converter process failed."}


def _diagnostics(
    job_dir: Path, log_names: tuple[str, str], deadline: float
) -> tuple[str, bool]:
    # Treat log files as hostile too (symlinks/FIFOs must never block reads).
    parts = []
    budget = 4096
    split_error = False
    marker = b"SplitError"
    for name in log_names:
        fd = os.open(job_dir / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                tail = b""
                # Search beyond the bounded diagnostic excerpt, without loading
                # entire logs or letting log scanning outlive the job budget.
                while time.monotonic() < deadline:
                    data = source.read(CHUNK_SIZE)
                    if not data:
                        break
                    excerpt = data[:budget]
                    budget -= len(excerpt)
                    if excerpt:
                        parts.append(excerpt.decode("utf-8", "replace"))
                    split_error |= marker in tail + data
                    tail = data[-(len(marker) - 1) :]
    return " ".join(" ".join(parts).split()), split_error


def _process_uid(pid: int) -> int | None:
    """Real uid of a process, or None if it vanished while we looked."""
    try:
        status = (PROC / str(pid) / "status").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return None
    # Only "\n" ends a line. The process chooses its Name, in which the kernel
    # escapes newlines but not "\r" and friends that splitlines() would honour.
    for line in status.split(b"\n"):
        if line.startswith(b"Uid:"):
            return int(line.split()[1])
    raise ValueError(f"No Uid in status of process {pid}")


def _sweep_processes() -> None:
    """Kill/reap every process of our uid in the worker PID namespace except us.

    Other users' processes are left alone: a Docker healthcheck exec briefly
    puts a root-owned `runc init` here, which we may not signal. A parser runs
    as our uid and cannot change it (no capabilities, no-new-privileges).

    Process groups cannot contain a hostile parser that forks and setsid().
    The worker therefore runs as PID 1 with private /proc, handles one job at
    a time, and sweeps at startup and before replying/releasing its job slot.
    Repeat until empty: a process may fork during a scan. If cleanup cannot
    finish, exit PID 1, which tears down the namespace, rather than accept a
    later job with surviving processes. Do not use an init wrapper or host PID
    mode for this single-purpose container.
    """
    if os.getpid() != 1:
        raise RuntimeError("Converter worker must run as PID 1 in its own container")
    try:
        deadline = time.monotonic() + 5
        while True:
            # PID 1 adopts escaped/double-forked children; reap their zombies
            # as well so repeated jobs cannot exhaust the container PID limit.
            while True:
                try:
                    child, _ = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    break
                if child == 0:
                    break
            own, vanished = [], False
            for entry in PROC.iterdir():
                if not entry.name.isdecimal() or int(entry.name) == 1:
                    continue
                uid = _process_uid(int(entry.name))
                if uid is None:
                    # It may have forked just before exiting: look again.
                    vanished = True
                elif uid == os.getuid():
                    own.append(int(entry.name))
            if not own and not vanished:
                return
            for pid in own:
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    # PermissionError: it changed user since we looked. The
                    # next scan decides, and the deadline still fails closed.
                    pass
            if time.monotonic() >= deadline:
                raise TimeoutError("Converter process cleanup did not finish")
            time.sleep(0.01)
    except BaseException:
        logger.exception("Converter process cleanup failed; terminating namespace")
        os._exit(1)


def _peer_is_outside_namespace(connection: socket.socket) -> bool:
    """Whether the peer connected from outside our PID namespace.

    The kernel records the peer at connect() and reports its pid as seen from
    our namespace: 0 for the app's container (or the host), non-zero for
    anything in this container, even if it has since exited.
    """
    size = struct.calcsize("3i")
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
    pid, _uid, _gid = struct.unpack("3i", credentials)
    return pid == 0


class ConversionServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, settings: Settings):
        _sweep_processes()
        self.settings = settings
        # Mandatory serialization makes namespace-wide cleanup safe.
        self.slots = threading.BoundedSemaphore(1)
        self.socket_path = settings.convert_spool_dir / "converter.sock"
        # A parser may have left anything at this path before a restart.
        try:
            self.socket_path.unlink(missing_ok=True)
        except IsADirectoryError:
            shutil.rmtree(self.socket_path)
        super().__init__(str(self.socket_path), _ConversionHandler)
        os.chmod(self.socket_path, 0o600)
        # The listening socket pins this inode, so it cannot be reused.
        self.socket_id = self._socket_id()

    def _socket_id(self) -> tuple[int, int]:
        info = os.lstat(self.socket_path)
        return info.st_dev, info.st_ino

    def verify_socket(self) -> None:
        """Exit if a parser replaced our socket; the restart policy rebinds it."""
        try:
            if self._socket_id() == self.socket_id:
                return
        except OSError:
            pass
        logger.error("Converter socket was replaced; terminating")
        os._exit(1)

    def verify_request(self, request, client_address):
        # A parser shares our uid, so it can connect to the socket and queue a
        # job to run after its own is swept, among the next client's files.
        # Checked at accept time, before the request can wait for the slot.
        if _peer_is_outside_namespace(request):
            return True
        logger.warning("Refused a connection from inside the converter")
        return False

    def process_request(self, request, client_address):
        # Acquire before spawning a thread: queued sockets do not create an
        # unbounded thread population within the container's pids limit.
        self.slots.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def server_close(self):
        super().server_close()
        self.socket_path.unlink(missing_ok=True)


class _ConversionHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = cast(ConversionServer, self.server)
        try:
            message = _read_line(self.request, 5)
            job = message.get("job")
            if not isinstance(job, str) or str(UUID(job)) != job:
                raise ValueError("Job must be a canonical UUID")
            ext = message.get("ext")
            if ext not in INPUT_EXTENSIONS:
                raise ValueError("Unsupported converter extension")
            job_dir = server.settings.convert_spool_dir / job
            if job_dir.is_symlink() or not job_dir.is_dir():
                raise ValueError("Invalid job directory")
            reply = run_conversion(
                server.settings,
                job_dir,
                ext,
                verify_socket=server.verify_socket,
            )
        except (OSError, ValueError):
            reply = {"ok": False, "error": "Invalid conversion request."}
        finally:
            _sweep_processes()
            server.verify_socket()
        try:
            self.request.sendall(json.dumps(reply).encode() + b"\n")
        except OSError:
            logger.warning("Converter client disconnected")


_PR_SET_DUMPABLE = 4


def _make_undumpable() -> None:
    """Stop same-uid parsers from ptracing the worker or writing /proc/1/mem.

    The flag is per process and execve resets it, so parsers stay dumpable
    (the sweep still sees them) while the worker does not.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def serve(settings: Settings) -> None:
    _make_undumpable()
    with ConversionServer(settings) as server:
        server.serve_forever()
