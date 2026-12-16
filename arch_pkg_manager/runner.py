"""Interactive PTY command runner for pacman, AUR helpers, and Flatpak."""

from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import termios
from PySide6.QtCore import QThread, Signal

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
_DETACHED_THREADS: set[QThread] = set()


def detach_qthread(thread: QThread | None, wait_ms: int = 300) -> None:
    """Safely wait or detach a running QThread so Qt never aborts on parent destruction."""
    if thread is None or not thread.isRunning():
        return
    if not thread.wait(wait_ms):
        thread.setParent(None)
        _DETACHED_THREADS.add(thread)
        thread.finished.connect(lambda t=thread: _DETACHED_THREADS.discard(t))


def privileged_cmd(cmd: list[str]) -> list[str]:
    """Prefix a command with pkexec (native KDE auth dialog) or sudo."""
    if shutil.which("pkexec"):
        return ["pkexec", *cmd]
    return ["sudo", *cmd]


def is_pacman_transaction_cmd(cmd: list[str]) -> bool:
    """Return True if cmd runs a privileged/mutating pacman or AUR transaction."""
    joined = " ".join(cmd)
    if "pkexec" in cmd:
        return True
    if any(os.path.basename(part) == "pacman" for part in cmd):
        return True
    if any(f"{h} " in joined and (" -S" in joined or " -R" in joined or " -U" in joined) for h in ("paru", "yay", "pikaur", "trizen", "aurman")):
        return True
    return False


class PtyCommandThread(QThread):
    """Run a shell/package-manager command in a real PTY and stream output."""

    output_received = Signal(str)
    password_prompted = Signal(bool)
    finished_with_code = Signal(int)

    def __init__(
        self,
        cmd: list[str],
        is_pacman_transaction: bool | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.cmd = cmd
        self.is_pacman_transaction = (
            is_pacman_transaction_cmd(cmd)
            if is_pacman_transaction is None
            else is_pacman_transaction
        )
        self._master_fd: int | None = None
        self._proc: subprocess.Popen[bytes] | None = None

    def send_input(self, text: str) -> None:
        """Write user input (e.g. sudo password or Y/n) to the PTY."""
        if self._master_fd is not None:
            try:
                os.write(self._master_fd, (text + "\r").encode("utf-8"))
            except OSError:
                pass

    def terminate_process(self, force_kill: bool = False) -> None:
        """Send SIGTERM; never SIGKILL active pacman transactions unless force_kill=True."""
        if self._proc and self._proc.poll() is None:
            pid = self._proc.pid
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            if self.is_pacman_transaction and not force_kill:
                return
            try:
                self._proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except OSError:
                    try:
                        self._proc.kill()
                    except OSError:
                        pass

    def run(self) -> None:
        master_fd, slave_fd = pty.openpty()
        self._master_fd = master_fd

        def _attach_ctty() -> None:
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

        child_env = {
            **os.environ,
            "LC_ALL": "C",
            "SUDO_PROMPT": "[sudo] password for %p: ",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
        }
        try:
            self._proc = subprocess.Popen(
                self.cmd,
                env=child_env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                preexec_fn=_attach_ctty,
            )
            os.close(slave_fd)
            slave_fd = -1

            while True:
                ready, _, _ = select.select([master_fd], [], [], 0.1)
                if ready:
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    text = _ANSI_RE.sub("", chunk.decode("utf-8", errors="replace"))
                    self.output_received.emit(text)
                    low = text.lower()
                    if "password for" in low or "[sudo]" in low:
                        self.password_prompted.emit(True)
                    elif "\n" in text:
                        self.password_prompted.emit(False)
                elif self._proc.poll() is not None:
                    # Drain any remaining bytes
                    while True:
                        r, _, _ = select.select([master_fd], [], [], 0.02)
                        if not r:
                            break
                        try:
                            chunk = os.read(master_fd, 4096)
                            if not chunk:
                                break
                            text = _ANSI_RE.sub(
                                "", chunk.decode("utf-8", errors="replace")
                            )
                            self.output_received.emit(text)
                        except OSError:
                            break
                    break

            code = self._proc.wait()
            self.finished_with_code.emit(code)
        except Exception as exc:
            self.output_received.emit(f"\n[Error] {exc}\n")
            self.finished_with_code.emit(1)
        finally:
            if slave_fd != -1:
                try:
                    os.close(slave_fd)
                except OSError:
                    pass
            if self._master_fd is not None:
                try:
                    os.close(self._master_fd)
                except OSError:
                    pass
                self._master_fd = None
