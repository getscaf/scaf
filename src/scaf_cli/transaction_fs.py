"""Descriptor-relative filesystem operations for managed project paths."""

import errno
import os
import stat
import unicodedata
from collections.abc import Collection, Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal

from .errors import ScafTransactionError, ScafValidationError
from .managed_paths import DIRECTORY_FLAGS, require_same_directory, rmdir_verified
from .paths import NameTransition, path_key, path_prefixes, same_spelling


@dataclass(frozen=True)
class FileSnapshot:
    content: bytes
    mode: int


def _same_snapshot(expected: os.stat_result, actual: os.stat_result) -> bool:
    return (
        os.path.samestat(expected, actual)
        and actual.st_mode == expected.st_mode
        and actual.st_size == expected.st_size
        and actual.st_mtime_ns == expected.st_mtime_ns
        and actual.st_ctime_ns == expected.st_ctime_ns
    )


def _check_file_unchanged(expected: os.stat_result, actual: os.stat_result) -> None:
    if not _same_snapshot(expected, actual):
        raise ScafValidationError("Current file changed during inspection.")


def read_file_at(parent_fd: int, name: str, entry: os.stat_result) -> FileSnapshot:
    """Read a freshly lstat'ed regular file without following its name."""
    if not stat.S_ISREG(entry.st_mode):
        if stat.S_ISLNK(entry.st_mode):
            kind = "symlink"
        elif stat.S_ISDIR(entry.st_mode):
            kind = "directory"
        else:
            kind = "special file"
        raise ScafValidationError(f"Expected a regular file, found {kind}.")
    # NONBLOCK also avoids hanging if a regular entry became a FIFO.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    with os.fdopen(fd, "rb") as current:
        _check_file_unchanged(entry, os.fstat(fd))
        snapshot = FileSnapshot(current.read(), stat.S_IMODE(entry.st_mode))
        _check_file_unchanged(entry, os.lstat(name, dir_fd=parent_fd))
    return snapshot


class PathSpellingError(ScafValidationError):
    """A path resolves to or collides with a differently spelled entry."""


class PathSiblingError(ScafValidationError):
    """A differently spelled sibling exists alongside the exact entry."""

    def __init__(self, name: str, sibling: str):
        self.sibling = sibling
        super().__init__(f"path component {name!a} collides with existing {sibling!a}")


# Unique names reject all aliases; spelling checks accept an exact match
# alongside a separate sibling. A filesystem-normalized spelling of the same
# entry also counts as exact; case-only differences never do.
NameCheck = Literal["alias", "spelling", "exact", "transition"]
PairLocation = Literal["same-entry", "only-old", "only-new", "both-absent"]


@dataclass(frozen=True)
class SpellingPair:
    location: PairLocation | Literal["conflicting-entries"]
    conflict: ScafValidationError | None = None

    def require_unambiguous(self) -> PairLocation:
        if self.location == "conflicting-entries":
            assert self.conflict is not None
            raise self.conflict
        return self.location


@dataclass
class PathInspection:
    """Reuse a checked directory listing across one read-only managed scan."""

    _listings: dict[Path, tuple[os.stat_result, dict[str, list[str]]]] = field(
        default_factory=dict, init=False
    )

    def spellings(self, directory: "Directory", key: str) -> Collection[str]:
        while True:
            current = os.fstat(directory.fd)
            cached = self._listings.get(directory.path)
            if cached is not None:
                original, groups = cached
                if not os.path.samestat(original, current):
                    raise ScafValidationError(
                        f"Directory {str(directory.path)!r} changed during inspection."
                    )
                if _same_snapshot(original, current):
                    return groups.get(key, ())
            groups = {}
            for entry in os.listdir(directory.fd):
                groups.setdefault(path_key(entry), []).append(entry)
            # Check that the listing stayed current while we read it.
            self._listings[directory.path] = current, groups


def _check_entry_name(
    parent_fd: int,
    name: str,
    check: NameCheck,
    entries: Collection[str],
    *,
    alternate: str | None = None,
    equivalent: str | None = None,
) -> bool:
    def listed_name(spelling: str) -> str | None:
        if spelling in entries:
            return spelling
        return _normalization_match(parent_fd, spelling, entries)

    def lookup_misses(spelling: str) -> bool:
        try:
            os.lstat(spelling, dir_fd=parent_fd)
        except FileNotFoundError:
            return True
        return False

    exact_entry = listed_name(name)
    if equivalent is not None:
        other_entry = listed_name(equivalent)
        if exact_entry != other_entry:
            if (exact_entry is None and lookup_misses(name)) or (
                other_entry is None and lookup_misses(equivalent)
            ):
                # On a normalization-sensitive filesystem, only one name may resolve.
                alternate = other_entry
            else:
                raise ScafValidationError(
                    f"Normalized spellings {name!a} and {equivalent!a} do not identify one entry."
                )
    exact = exact_entry is not None
    if check == "exact" or (check == "spelling" and exact):
        return exact
    folded = path_key(name)
    alias = min(
        (
            entry
            for entry in entries
            if entry not in (exact_entry, alternate) and path_key(entry) == folded
        ),
        default=None,
    )
    if alias is not None:
        if exact:
            # Both entries exist; this is not a local rename of the exact one.
            raise PathSiblingError(name, alias)
        if equivalent is not None and alternate in entries:
            # The saved entry and a third spelling exist, but the rendered
            # spelling is absent. Do not treat the required move as a local edit.
            raise PathSiblingError(equivalent, alias)
        raise PathSpellingError(
            f"path component {name!a} collides with existing {alias!a}"
        )
    # A filesystem's own name equivalence need not agree with ours.
    if not exact and alternate not in entries and not lookup_misses(name):
        raise PathSpellingError(f"path component {name!r} has no exact spelling")
    return exact


def _normalization_match(
    parent_fd: int, name: str, entries: Collection[str]
) -> str | None:
    normalized = unicodedata.normalize("NFC", name)
    for entry in entries:
        if unicodedata.normalize("NFC", entry) != normalized:
            continue
        try:
            if os.path.samestat(
                os.lstat(name, dir_fd=parent_fd), os.lstat(entry, dir_fd=parent_fd)
            ):
                return entry
        except FileNotFoundError:
            continue
    return None


def _check_transition_name(
    fd: int, name: str, entries: Collection[str], transition: NameTransition
) -> bool:
    if transition.kind == "normalization":
        return _check_entry_name(
            fd, name, "alias", entries, equivalent=transition.alternate
        )
    try:
        return _check_entry_name(fd, name, "alias", entries)
    except PathSpellingError:
        # Never follow the alias, and never accept simultaneous entries
        # or a third spelling. The intended counterpart must be exact.
        if not _check_entry_name(fd, transition.alternate, "alias", entries):
            raise
        return False


class FileOps:
    """Filesystem adapter. Paths label the operation; syscalls use descriptors."""

    def open_create(self, name, flags, mode, *, dir_fd, path):
        return os.open(name, flags | os.O_CREAT, mode, dir_fd=dir_fd)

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


def _unsafe_directory_kind(entry: os.stat_result) -> str:
    return "symlink" if stat.S_ISLNK(entry.st_mode) else "not a directory"


@contextmanager
def open_project_root(
    path: Path, *, inspection: PathInspection | None = None
) -> Iterator["Directory"]:
    inspecting = inspection is not None
    if not inspecting:
        path = path.absolute()
    with nullcontext() if inspecting else describe("open project root", path):
        entry = path.lstat()
        if inspecting and not stat.S_ISDIR(entry.st_mode):
            raise ScafValidationError(
                f"Unsafe project root: {_unsafe_directory_kind(entry)}."
            )
        fd = os.open(path, DIRECTORY_FLAGS)
        try:
            require_same_directory(entry, os.fstat(fd), str(path))
            if not inspecting:
                require_same_directory(entry, path.lstat(), str(path))
        except BaseException:
            os.close(fd)
            raise
    try:
        directory = Directory(fd, path, inspection=inspection)
        yield directory
        if inspecting:
            directory._verify_root()
    finally:
        os.close(fd)


_DIRECTORY_LEASE_LIMIT = 16


@dataclass
class Progress:
    lease_directories: bool = False
    # Target syscalls that returned successfully, even if the following fsync failed.
    mutated: set[Path] = field(default_factory=set)
    created: dict[Path, os.stat_result] = field(default_factory=dict)
    parents: dict[Path, tuple[tuple[int, int], ...]] = field(default_factory=dict)
    # Pin outstanding scratch inodes until replacement or live rollback.
    scratch: dict[Path, int] = field(default_factory=dict)
    _identities: dict[Path, tuple[int, int]] = field(default_factory=dict)
    _leases: dict[tuple[int, int], int] = field(default_factory=dict)

    def needs_restore(self, target: Path, scratch: str) -> bool:
        return target in self.mutated or target.with_name(scratch) in self.scratch

    def record_parent(self, directory: "Directory", name: str) -> None:
        self.parents[directory.path / name] = tuple(
            self.record_directory(ancestor) for ancestor in directory.chain()
        )

    def record_directory(self, directory: "Directory") -> tuple[int, int]:
        identity = directory.inode()
        if self._identities.setdefault(directory.path, identity) != identity:
            raise ScafTransactionError(
                f"Ancestor identity changed for {str(directory.path)!r}."
            )
        if self.lease_directories:
            # Keep recent directories pinned against inode recycling. Evicted
            # directories must still match their recorded identity on reopen.
            fd = self._leases.pop(identity, None)
            if fd is None:
                if len(self._leases) == _DIRECTORY_LEASE_LIMIT:
                    os.close(self._leases.pop(next(iter(self._leases))))
                fd = os.dup(directory.fd)
            self._leases[identity] = fd
        return identity

    def close(self) -> None:
        while self.scratch:
            os.close(self.scratch.popitem()[1])
        while self._leases:
            os.close(self._leases.popitem()[1])

    def require_parent(self, directory: "Directory", name: str) -> None:
        path = directory.path / name
        if path in self.parents and self.parents[path] != directory.identity():
            raise ScafTransactionError(f"Ancestor identity changed for {str(path)!r}.")


@dataclass(frozen=True)
class Directory:
    fd: int
    path: Path
    ancestor: "Directory | None" = None
    # Inspection reports the original errors instead of transaction diagnostics.
    inspection: PathInspection | None = None
    # Read-only probes may see the other side of a planned spelling transition.
    transitions: Mapping[Path, NameTransition] | None = None

    def entry(self, name: str) -> os.stat_result | None:
        try:
            return os.lstat(name, dir_fd=self.fd)
        except FileNotFoundError:
            return None

    def names(self) -> list[str]:
        return sorted(os.listdir(self.fd))

    def transition(
        self, path: str, *, ancestors_only: bool = False
    ) -> Literal["normalization", "case"] | None:
        kind = None
        if self.transitions:
            paths = tuple(path_prefixes(path))
            for relative in paths if ancestors_only else (*paths, path):
                change = self.transitions.get(Path(relative))
                if change is not None:
                    if change.kind == "case":
                        return "case"
                    kind = change.kind
        return kind

    def _diagnostic(self, action: str, path: Path):
        return describe(action, path) if self.inspection is None else nullcontext()

    def verify_child(self, child: "Directory") -> None:
        name = child.path.name
        with self._diagnostic("verify directory", child.path):
            require_same_directory(
                os.fstat(child.fd), os.lstat(name, dir_fd=self.fd), name
            )

    def _verify_root(self) -> None:
        with self._diagnostic("verify project root", self.path):
            require_same_directory(os.fstat(self.fd), self.path.lstat(), str(self.path))

    def verify_binding(self) -> None:
        for current in self.chain():
            if current.ancestor is not None:
                current.ancestor.verify_child(current)
            else:
                current._verify_root()

    def chain(self) -> Iterator["Directory"]:
        current = self
        while current is not None:
            yield current
            current = current.ancestor

    def inode(self) -> tuple[int, int]:
        entry = os.fstat(self.fd)
        return entry.st_dev, entry.st_ino

    def identity(self) -> tuple[tuple[int, int], ...]:
        return tuple(directory.inode() for directory in self.chain())

    @contextmanager
    def child(
        self, name: str, *, missing_ok: bool = False
    ) -> Iterator["Directory | None"]:
        expected = self.entry(name)
        if expected is None and missing_ok:
            yield None
            return
        inspecting = self.inspection is not None
        if expected is not None and not stat.S_ISDIR(expected.st_mode):
            if inspecting:
                raise ScafValidationError(
                    f"Unsafe ancestor: {_unsafe_directory_kind(expected)}."
                )
            raise ScafValidationError(
                f"Unsafe directory/ancestor {str(self.path / name)!r}."
            )
        fd = os.open(name, DIRECTORY_FLAGS, dir_fd=self.fd)
        try:
            if expected is None:
                raise ScafValidationError(
                    f"Directory {name!r} appeared during inspection."
                )
            require_same_directory(expected, os.fstat(fd), name)
            directory = Directory(
                fd, self.path / name, self, self.inspection, self.transitions
            )
            if not inspecting:  # Inspections re-verify the whole path after reading.
                self.verify_child(directory)
            yield directory
        finally:
            os.close(fd)

    @contextmanager
    def parent(
        self, path: str, *, name_check: NameCheck | None = None, check_leaf: bool = True
    ) -> Iterator[tuple["Directory | None", str]]:
        """Walk normalized components without following or accepting unsafe ancestors."""
        *parts, name = path.split("/")
        with ExitStack() as opened:
            parent = self
            for part in parts:
                if (
                    name_check is not None
                    and not parent.check_name(part, name_check)
                    and name_check == "transition"
                ):
                    yield None, name
                    if self.inspection is not None:
                        parent._verify_inspected_path(part, None, name_check)
                    return
                child = opened.enter_context(parent.child(part, missing_ok=True))
                if child is None:
                    yield None, name
                    if self.inspection is not None:
                        parent._verify_inspected_path(part, None, name_check)
                    return
                parent = child
            if name_check is not None and check_leaf:
                parent.check_name(name, name_check)
            yield parent, name

    def check_name(
        self,
        name: str,
        name_check: NameCheck,
        *,
        alternate: str | None = None,
    ) -> bool:
        entries = self._spellings(name)
        if name_check == "transition" and self.transitions:
            root = self
            while root.ancestor is not None:
                root = root.ancestor
            transition = self.transitions.get(self.path.relative_to(root.path) / name)
            if transition is not None:
                return _check_transition_name(self.fd, name, entries, transition)
        return _check_entry_name(
            self.fd,
            name,
            "alias" if name_check == "transition" else name_check,
            entries,
            alternate=alternate if name_check != "transition" else None,
        )

    def _spellings(self, name: str) -> Collection[str]:
        return (
            self.inspection.spellings(self, path_key(name))
            if self.inspection is not None
            else os.listdir(self.fd)
        )

    def spelling_pair(self, old: str, new: str) -> SpellingPair:
        """Locate two spellings under this parent using one directory listing."""
        entries = self._spellings(old)
        kind = "normalization" if same_spelling(old, new) else "case"
        try:
            at_old = _check_transition_name(
                self.fd, old, entries, NameTransition(kind, new)
            )
            at_new = _check_transition_name(
                self.fd, new, entries, NameTransition(kind, old)
            )
        except ScafValidationError as error:
            return SpellingPair("conflicting-entries", error)
        self.verify_binding()
        if at_old and at_new:
            return SpellingPair("same-entry")
        if at_old:
            return SpellingPair("only-old")
        return SpellingPair("only-new" if at_new else "both-absent")

    def check_path_names(self, name: str, name_check: NameCheck) -> None:
        for directory in self.chain():
            if directory.ancestor is not None:
                directory.ancestor.check_name(directory.path.name, name_check)
        self.check_name(name, name_check)

    def _verify_inspected_path(
        self, name: str, entry: os.stat_result | None, name_check: NameCheck | None
    ) -> None:
        directories = list(self.chain())
        directories.reverse()
        if name_check is not None:
            self.check_path_names(name, name_check)
        for ancestor, child in zip(directories, directories[1:]):
            ancestor.verify_child(child)
        if entry is not None:
            _check_file_unchanged(entry, os.lstat(name, dir_fd=self.fd))
        elif (
            self.check_name(name, "transition")
            if name_check == "transition"
            else self.entry(name) is not None
        ):
            raise ScafValidationError("Missing path appeared during inspection.")

    def snapshot(
        self, name: str, *, name_check: NameCheck | None = None
    ) -> FileSnapshot | None:
        entry = (
            None
            if name_check is not None and not self.check_name(name, name_check)
            else self.entry(name)
        )
        result = None if entry is None else read_file_at(self.fd, name, entry)
        if self.inspection is not None:
            self._verify_inspected_path(name, entry, name_check)
        return result

    def expect_file(
        self,
        name: str,
        expected: FileSnapshot | None,
        *,
        name_check: NameCheck | None = None,
    ) -> None:
        self.verify_binding()
        if self.snapshot(name, name_check=name_check) != expected:
            raise ScafValidationError(f"Target {str(self.path / name)!r} changed.")
        self.verify_binding()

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
            if progress is not None:
                progress.record_parent(self, name)
            self.verify_binding()
            file_ops.mkdir(name, mode, dir_fd=self.fd, path=self.path / name)
            if progress is not None:
                progress.mutated.add(self.path / name)
                progress.created[self.path / name] = os.lstat(name, dir_fd=self.fd)
            with self.child(name) as created:
                if progress is not None:
                    require_same_directory(
                        progress.created[created.path], os.fstat(created.fd), name
                    )
                    progress.record_directory(created)
                created.sync()
            self.sync()

    def rename(self, source: "Directory", destination: str) -> None:
        path = self.path / destination
        name = source.path.name
        with describe("rename journal to", path):
            self.verify_binding()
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
        before: FileSnapshot | None = None,
        name_check: NameCheck = "alias",
        single_link: bool = False,
    ) -> None:
        """Create a new journal file, or durably replace a live file via its sibling."""
        path = self.path / name
        fd = None
        scratch_path = None
        try:
            with describe("write file", path):
                if progress is not None and scratch is not None:
                    progress.record_parent(self, name)
                self.verify_binding()
                fd = file_ops.open_create(
                    scratch or name,
                    os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=self.fd,
                    path=path,
                )
                if progress is not None and scratch is not None:
                    scratch_path = self.path / scratch
                    progress.scratch[scratch_path] = fd
                file_ops.write(fd, data.content, path=path)
                file_ops.chmod(fd, data.mode, path=path)
                if stat.S_IMODE(os.fstat(fd).st_mode) != data.mode:
                    raise OSError("Filesystem did not preserve the requested mode.")
                file_ops.fsync(fd, path=path)
            if scratch is not None:
                with describe("replace file", path):
                    self.expect_file(name, before, name_check=name_check)
                    self.check_path_names(name, name_check)
                    self.check_scratch(scratch, fd)
                    if single_link:
                        entry = require_kind(self, name)
                        if entry is None:
                            raise ScafValidationError(f"Target {str(path)!r} changed.")
                        require_single_link(entry)
                    file_ops.replace(scratch, name, dir_fd=self.fd, path=path)
                    if progress is not None:
                        progress.mutated.add(path)
                        os.close(progress.scratch.pop(scratch_path))
                    self.sync()
        finally:
            if fd is not None and scratch_path is None:
                os.close(fd)

    def check_scratch(self, name: str, fd: int | None) -> bool:
        entry = self.entry(name)
        try:
            exact = self.check_name(name, "alias")
        except ScafValidationError as error:
            raise ScafValidationError(
                f"Transaction scratch {name!r}: {error}"
            ) from None
        if not exact and fd is None and entry is None:
            return False
        if (
            not exact
            or entry is None
            or (fd is not None and not os.path.samestat(os.fstat(fd), entry))
        ):
            raise ScafValidationError(f"Transaction scratch {name!r} changed identity.")
        if not stat.S_ISREG(entry.st_mode):
            raise ScafValidationError(
                f"Transaction scratch {name!r} is not a regular file."
            )
        return True

    def delete_file(
        self,
        name: str,
        before: FileSnapshot,
        *,
        progress: Progress | None = None,
        name_check: NameCheck = "spelling",
        inode: tuple[int, int] | None = None,
    ) -> None:
        with describe("delete file", self.path / name):
            if progress is not None:
                progress.record_parent(self, name)
            self.verify_binding()
            entry = self.entry(name) if self.check_name(name, name_check) else None
            if (
                entry is None
                or (inode is not None and (entry.st_dev, entry.st_ino) != inode)
                or read_file_at(self.fd, name, entry) != before
            ):
                raise ScafValidationError(f"Target {str(self.path / name)!r} changed.")
            self.check_path_names(name, name_check)
            self.verify_binding()
            current = os.lstat(name, dir_fd=self.fd)
            _check_file_unchanged(entry, current)
            if inode is not None:
                require_single_link(current)
            self.unlink(name, progress=progress)

    def unlink(self, name: str, *, progress: Progress | None = None) -> None:
        path = self.path / name
        with describe("delete file", path):
            self.verify_binding()
            file_ops.unlink(name, dir_fd=self.fd, path=path)
            if progress is not None:
                progress.mutated.add(path)
            self.sync()

    def rmdir(
        self, name: str, expected: os.stat_result, *, retain_nonempty: bool = False
    ) -> None:
        path = self.path / name
        with describe("remove directory", path):
            self.verify_binding()
            try:
                rmdir_verified(
                    name, self.fd, expected, rmdir=partial(file_ops.rmdir, path=path)
                )
            except OSError as error:
                if not retain_nonempty or error.errno not in {
                    errno.ENOTEMPTY,
                    errno.EEXIST,
                }:
                    raise
            self.sync()

    def remove_tree(self, name: str, *, expected: os.stat_result | None = None) -> None:
        """Remove verified journal directories only, without traversing links."""
        with describe("clean up journal", self.path / name):
            with self.child(name) as directory:
                if expected is not None:
                    require_same_directory(expected, os.fstat(directory.fd), name)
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


def require_single_link(entry: os.stat_result) -> None:
    if entry.st_nlink > 1:
        raise ScafValidationError("Cannot preserve other hard links during rollback.")


def scratch_name(identifier: str, number: int) -> str:
    return f".{identifier}.{number}.scaf-tmp"


def remove_scratch(directory: Directory, name: str, progress: Progress | None) -> None:
    path = directory.path / name
    fd = None if progress is None else progress.scratch.get(path)
    if progress is not None and fd is None:
        return
    if directory.check_scratch(name, fd):
        directory.unlink(name)
        if progress is not None:
            os.close(progress.scratch.pop(path))


def require_restorable(
    current: FileSnapshot | None,
    before: FileSnapshot | None,
    after: FileSnapshot | None,
) -> None:
    # Unlike reconciliation against managed state, journal snapshots record the
    # exact permissions. A mode-only edit is not a recognizable journal write.
    if current != before and current != after:
        raise ScafValidationError(
            "File matches neither the original nor the candidate state."
        )


def restore_file(
    directory: Directory,
    name: str,
    before: FileSnapshot | None,
    after: FileSnapshot | None,
    scratch: str,
    progress: Progress | None,
    *,
    name_check: NameCheck = "spelling",
    alternate: str | None = None,
) -> None:
    """Undo only a recognizable after-state; never infer mutations in live rollback."""
    with describe("restore file", directory.path / name):
        directory.verify_binding()
        if progress is not None:
            progress.require_parent(directory, name)
            if directory.path / name not in progress.mutated:
                remove_scratch(directory, scratch, progress)
                return
        exact = directory.check_name(name, name_check, alternate=alternate)
        current = directory.snapshot(name) if exact else None
        require_restorable(current, before, after)
        remove_scratch(directory, scratch, progress)
        if current == before:
            # May already be restored by an interrupted rollback whose last
            # directory update was not yet durable.
            directory.sync()
        elif before is None:
            directory.delete_file(name, after, name_check=name_check)
        else:
            directory.write(
                name,
                before,
                scratch=scratch,
                before=after,
                name_check=name_check,
            )
