"""Descriptor-relative filesystem operations used by update transactions."""

import errno
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from .errors import ScafTransactionError, ScafValidationError
from .reconciliation import FileSnapshot, _require_no_case_alias, read_file_at
from .staging import _DIRECTORY_FLAGS, _require_same_directory, _rmdir_verified


class FileOps:
    """Filesystem adapter. Paths label the operation; syscalls use descriptors."""

    def write(self, fd, content, *, path):
        with os.fdopen(os.dup(fd), "wb") as output:
            output.write(content)
            output.flush()

    def fsync(self, fd, *, path):
        os.fsync(fd)

    def mkdir(self, name, mode, *, dir_fd, path):
        os.mkdir(name, mode, dir_fd=dir_fd)

    def replace(self, source, destination, *, dir_fd, path):
        os.replace(source, destination, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

    def rename(self, source, destination, *, dir_fd, path):
        os.rename(source, destination, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

    def unlink(self, name, *, dir_fd, path):
        os.unlink(name, dir_fd=dir_fd)

    def rmdir(self, name, *, dir_fd, path):
        os.rmdir(name, dir_fd=dir_fd)

    def chmod(self, fd, mode, *, path):
        os.fchmod(fd, mode)


file_ops = FileOps()


@contextmanager
def describe(action: str, path: Path) -> Iterator[None]:
    try:
        yield
    except (OSError, ScafValidationError, RecursionError) as error:
        raise ScafTransactionError(f"Cannot {action} {str(path)!r}: {error}") from None


@contextmanager
def open_project_root(path: Path) -> Iterator["Directory"]:
    path = path.absolute()
    with describe("open project root", path):
        entry = path.lstat()
        fd = os.open(path, _DIRECTORY_FLAGS)
        try:
            _require_same_directory(entry, os.fstat(fd), str(path))
            _require_same_directory(entry, path.lstat(), str(path))
        except BaseException:
            os.close(fd)
            raise
    try:
        yield Directory(fd, path)
    finally:
        os.close(fd)


@dataclass
class Progress:
    changed: set[Path] = field(default_factory=set)
    scratch: set[Path] = field(default_factory=set)


@dataclass(frozen=True)
class Directory:
    fd: int
    path: Path

    def entry(self, name: str) -> os.stat_result | None:
        try:
            return os.lstat(name, dir_fd=self.fd)
        except FileNotFoundError:
            return None

    def names(self) -> list[str]:
        return sorted(os.listdir(self.fd))

    def verify_child(self, child: "Directory") -> None:
        name = child.path.name
        with describe("verify directory", child.path):
            _require_same_directory(
                os.fstat(child.fd), os.lstat(name, dir_fd=self.fd), name
            )

    @contextmanager
    def child(
        self, name: str, *, missing_ok: bool = False
    ) -> Iterator["Directory | None"]:
        expected = self.entry(name)
        if expected is None and missing_ok:
            yield None
            return
        if expected is not None and not stat.S_ISDIR(expected.st_mode):
            raise ScafValidationError(
                f"Unsafe directory/ancestor {str(self.path / name)!r}."
            )
        fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=self.fd)
        try:
            if expected is None:
                raise ScafValidationError(
                    f"Directory {name!r} appeared during inspection."
                )
            _require_same_directory(expected, os.fstat(fd), name)
            directory = Directory(fd, self.path / name)
            self.verify_child(directory)
            yield directory
        finally:
            os.close(fd)

    @contextmanager
    def parent(
        self, path: str, *, check_case: bool = False
    ) -> Iterator[tuple["Directory | None", str]]:
        """Walk normalized components without following or accepting unsafe ancestors."""
        *parts, name = path.split("/")
        with ExitStack() as opened:
            parent = self
            for part in parts:
                if check_case:
                    _require_no_case_alias(parent.fd, part)
                parent = opened.enter_context(parent.child(part, missing_ok=True))
                if parent is None:
                    break
            if parent is not None and check_case:
                _require_no_case_alias(parent.fd, name)
            yield parent, name

    def snapshot(self, name: str) -> FileSnapshot | None:
        entry = self.entry(name)
        return None if entry is None else read_file_at(self.fd, name, entry)

    def require_file(self, name: str) -> FileSnapshot:
        result = self.snapshot(name)
        if result is None:
            raise ScafValidationError(f"Missing file {str(self.path / name)!r}.")
        return result

    def sync(self) -> None:
        with describe("fsync directory", self.path):
            file_ops.fsync(self.fd, path=self.path)

    def mkdir(self, name: str, mode: int, progress: Progress | None = None) -> None:
        with describe("create directory", self.path / name):
            file_ops.mkdir(name, mode, dir_fd=self.fd, path=self.path / name)
            if progress is not None:
                progress.changed.add(self.path / name)
            with self.child(name) as created:
                created.sync()
            self.sync()

    def rename(self, source: "Directory", destination: str) -> None:
        path = self.path / destination
        name = source.path.name
        with describe("rename journal to", path):
            self.verify_child(source)
            if self.entry(destination) is not None:
                raise FileExistsError(
                    f"Journal destination {str(path)!r} already exists."
                )
            file_ops.rename(name, destination, dir_fd=self.fd, path=path)

    def write(
        self,
        name: str,
        data: FileSnapshot,
        *,
        scratch: str | None = None,
        progress: Progress | None = None,
    ) -> None:
        """Create a new journal file, or durably replace a live file via its sibling."""
        path = self.path / name
        with describe("write file", path):
            fd = os.open(
                scratch or name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=self.fd,
            )
            if progress is not None and scratch is not None:
                progress.scratch.add(self.path / scratch)
            try:
                file_ops.write(fd, data.content, path=path)
                file_ops.chmod(fd, data.mode, path=path)
                if stat.S_IMODE(os.fstat(fd).st_mode) != data.mode:
                    raise OSError("Filesystem did not preserve the requested mode.")
                file_ops.fsync(fd, path=path)
            finally:
                os.close(fd)
        if scratch is not None:
            with describe("replace file", path):
                file_ops.replace(scratch, name, dir_fd=self.fd, path=path)
                if progress is not None:
                    progress.scratch.remove(self.path / scratch)
                    progress.changed.add(path)
                self.sync()

    def unlink(self, name: str, progress: Progress | None = None) -> None:
        path = self.path / name
        with describe("delete file", path):
            file_ops.unlink(name, dir_fd=self.fd, path=path)
            if progress is not None:
                progress.changed.add(path)
            self.sync()

    def rmdir(
        self, name: str, expected: os.stat_result, *, retain_nonempty: bool = False
    ) -> None:
        path = self.path / name
        with describe("remove directory", path):
            try:
                _rmdir_verified(
                    name, self.fd, expected, rmdir=partial(file_ops.rmdir, path=path)
                )
            except OSError as error:
                if not retain_nonempty or error.errno not in {
                    errno.ENOTEMPTY,
                    errno.EEXIST,
                }:
                    raise
            self.sync()

    def remove_tree(self, name: str) -> None:
        """Remove verified journal directories only, without traversing links."""
        with describe("clean up journal", self.path / name):
            with self.child(name) as directory:
                for entry in directory.names():
                    if stat.S_ISDIR(os.lstat(entry, dir_fd=directory.fd).st_mode):
                        directory.remove_tree(entry)
                    else:
                        directory.unlink(entry)
                self.rmdir(name, os.fstat(directory.fd))


def require_kind(
    directory: Directory, name: str, *, is_directory: bool = False
) -> os.stat_result | None:
    entry = directory.entry(name)
    check = stat.S_ISDIR if is_directory else stat.S_ISREG
    if entry is not None and not check(entry.st_mode):
        kind = "directory" if is_directory else "regular file"
        raise ScafValidationError(
            f"Expected a {kind} at {str(directory.path / name)!r}."
        )
    return entry


def scratch_name(identifier: str, number: int) -> str:
    return f".{identifier}.{number}.scaf-tmp"


def remove_scratch(directory: Directory, name: str, progress: Progress | None) -> None:
    if (progress is None or directory.path / name in progress.scratch) and require_kind(
        directory, name
    ) is not None:
        directory.unlink(name)
