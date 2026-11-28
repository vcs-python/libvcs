"""Foundational tools to set up a VCS manager in libvcs.sync."""

from __future__ import annotations

import collections.abc
import dataclasses
import logging
import pathlib
import typing as t
from urllib import parse as urlparse

from libvcs._internal.run import _CMD, CmdLoggingAdapter, ProgressCallbackProtocol, run
from libvcs._internal.types import StrPath

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True, slots=True)
class WorkingCopyPosition:
    """Describe a checkout using the backend's local metadata.

    Attributes
    ----------
    revision : str
        Full commit identifier or Subversion base revision.
    ref_name : str
        Branch, bookmark, detached commit, or checkout URL.
    ref_kind : str
        Meaning of ``ref_name`` in the backend.
    follows : bool
        Whether the selected ref follows new revisions on update.
    mixed : bool
        Whether Subversion entries have different base revisions.
    switched : bool
        Whether a Subversion subtree follows a different repository URL.
    """

    revision: str
    ref_name: str
    ref_kind: t.Literal["branch", "bookmark", "tag", "commit", "url"]
    follows: bool
    mixed: bool = False
    switched: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class SyncTarget:
    """Select one backend ref; omission from a sync call follows the current ref.

    Attributes
    ----------
    branch : str | None
        Branch or Mercurial bookmark to follow; mutually exclusive with ``tag``,
        ``commit``, and ``rev``.
    tag : str | None
        Tag name to check out detached; unsupported on Subversion.
    commit : str | None
        Commit or changeset identifier to check out detached; unsupported on
        Subversion.
    rev : str | int | None
        Backend revision selector (branch/tag/commit fallback on Git and
        Mercurial; nonnegative revision number or ``"HEAD"`` on Subversion).
    remote : str | None
        Remote alias supplying branch or revision refs; unsupported on
        Subversion.
    """

    branch: str | None = None
    tag: str | None = None
    commit: str | None = None
    rev: str | int | None = None
    remote: str | None = None

    def __post_init__(self) -> None:
        """Reject ambiguous targets and option-like native arguments."""
        selectors = (self.branch, self.tag, self.commit, self.rev)
        if sum(value is not None for value in selectors) != 1:
            msg = "target requires exactly one of branch, tag, commit, or rev"
            raise ValueError(msg)
        for name in ("branch", "tag", "commit", "rev", "remote"):
            value = getattr(self, name)
            if value is None:
                continue
            if name == "rev" and type(value) is int and value >= 0:
                continue
            if not isinstance(value, str):
                msg = f"{name} must be a string" + (
                    " or nonnegative integer" if name == "rev" else ""
                )
                raise TypeError(msg)
            if not value or value.startswith("-") or "\0" in value:
                msg = f"{name} must be nonempty without a leading '-' or NUL"
                raise ValueError(msg)


@dataclasses.dataclass(frozen=True, slots=True)
class SyncPolicy:
    """Control configured-target drift and local changes independently.

    Attributes
    ----------
    drift : {"keep", "follow", "warn"}
        How existing checkouts react when their position differs from the
        resolved target (``"follow"`` updates; ``"keep"`` and ``"warn"`` leave
        existing checkouts unchanged offline).
    dirty : {"abort", "preserve", "discard"}
        How updates treat uncommitted local changes (``"abort"`` refuses the
        update; ``"preserve"`` captures and restores changes with a retained
        :class:`RecoveryToken`; ``"discard"`` removes supported local changes).
    """

    drift: t.Literal["keep", "follow", "warn"] = "follow"
    dirty: t.Literal["abort", "preserve", "discard"] = "abort"

    def __post_init__(self) -> None:
        """Reject unsupported policies before repository access."""
        if self.drift not in ("keep", "follow", "warn"):
            msg = "drift must be keep, follow, or warn"
            raise ValueError(msg)
        if self.dirty not in ("abort", "preserve", "discard"):
            msg = "dirty must be abort, preserve, or discard"
            raise ValueError(msg)


@dataclasses.dataclass(frozen=True, slots=True)
class RecoveryToken:
    """Identify retained private recovery material until explicit release.

    Attributes
    ----------
    id : str
        Unique operation identifier within the recovery store.
    backend : str
        VCS backend that captured the material (``"git"``, ``"hg"``, or
        ``"svn"``).
    location : str
        Filesystem path to the private token directory holding the operation
        record and sealed material.
    """

    id: str
    backend: str
    location: str


@dataclasses.dataclass(frozen=True, slots=True)
class SyncConflict:
    """Identify a conflicting relative path and its stable backend reason.

    Attributes
    ----------
    path : str
        Working-copy path relative to the repository root.
    reason : str
        Backend conflict classification, such as ``"text"``, ``"binary"``,
        ``"tree"``, ``"untracked-obstruction"``, or
        ``"missing-intent-upstream-changed"``.
    """

    path: str
    reason: str


@dataclasses.dataclass
class SyncError:
    """An error encountered during a sync step.

    Attributes
    ----------
    step : str
        Name of the sync step that failed, e.g. ``"fetch"`` or ``"checkout"``.
    message : str
        Human-readable description of what went wrong.
    exception : Exception | None
        Underlying exception, or ``None`` when the step reported a failure
        without raising.

    Examples
    --------
    >>> error = SyncError(step="fetch", message="remote not found")
    >>> error.step
    'fetch'
    >>> error.message
    'remote not found'
    >>> error.exception is None
    True
    """

    step: str
    message: str
    exception: Exception | None = None


@dataclasses.dataclass
class SyncResult:
    """Result of a repository synchronization.

    Attributes
    ----------
    ok : bool
        Whether every sync step succeeded. :meth:`SyncResult.add_error` flips
        this to ``False``.
    errors : list[SyncError]
        Errors recorded during the sync, in the order they happened. Empty
        while the sync is still clean.
    recovery : RecoveryToken | None
        Token identifying retained local-change recovery material, or ``None``
        when no capture began.
    update_state : {"not-started", "completed", "failed", "unknown"}
        Outcome of advancing or creating the target checkout.
    preservation_state : str
        Outcome of capturing and restoring local changes under
        ``SyncPolicy(dirty="preserve")`` (``"not-needed"``, ``"saved"``,
        ``"restored"``, ``"conflicted"``, ``"failed"``, or ``"unknown"``).
    conflicts : tuple[SyncConflict, ...]
        Unresolved working-copy conflicts detected after update or restoration.

    Examples
    --------
    >>> result = SyncResult()
    >>> result.ok
    True
    >>> bool(result)
    True

    >>> result = SyncResult()
    >>> result.add_error(step="fetch", message="remote not found")
    >>> result.ok
    False
    >>> bool(result)
    False
    >>> result.errors[0].step
    'fetch'
    """

    ok: bool = True
    errors: list[SyncError] = dataclasses.field(default_factory=list)

    recovery: RecoveryToken | None = None
    update_state: t.Literal["not-started", "completed", "failed", "unknown"] = (
        "not-started"
    )
    preservation_state: t.Literal[
        "not-needed", "saved", "restored", "conflicted", "failed", "unknown"
    ] = "not-needed"
    conflicts: tuple[SyncConflict, ...] = ()

    def __bool__(self) -> bool:
        """Return True if the sync succeeded without errors.

        Returns
        -------
        bool
            True if no errors were recorded, False otherwise.
        """
        return self.ok

    def add_error(
        self,
        step: str,
        message: str,
        exception: Exception | None = None,
    ) -> None:
        """Record an error and mark the result as failed.

        Parameters
        ----------
        step : str
            Name of the sync step that failed (e.g. ``"fetch"``, ``"checkout"``).
        message : str
            Human-readable description of the error.
        exception : Exception or None, optional
            The underlying exception, if available.
        """
        self.ok = False
        self.errors.append(SyncError(step=step, message=message, exception=exception))


class VCSLocation(t.NamedTuple):
    """Generic VCS Location (URL and optional revision).

    Attributes
    ----------
    url : str
        Repository URL, with any revision suffix stripped.
    rev : str | None
        Revision to check out, or ``None`` when unspecified.
    """

    url: str
    rev: str | None


def convert_pip_url(pip_url: str) -> VCSLocation:
    """Parse pip URL via `libvcs.sync.base.BaseSync.url`."""
    error_message = (
        "Sorry, '%s' is a malformed VCS url. "
        "The format is <vcs>+<protocol>://<url>, "
        "e.g. svn+http://myrepo/svn/MyApp#egg=MyApp"
    )
    assert "+" in pip_url, error_message % pip_url
    url = pip_url.split("+", 1)[1]
    scheme, netloc, path, query, _frag = urlparse.urlsplit(url)
    rev = None
    if "@" in path:
        path, rev = path.rsplit("@", 1)
    url = urlparse.urlunsplit((scheme, netloc, path, query, ""))
    return VCSLocation(url=url, rev=rev)


class BaseSync:
    """Base class for repositories."""

    log_in_real_time = None
    """Log command output to buffer"""

    bin_name: str = ""
    """VCS app name, e.g. 'git'"""

    schemes: tuple[str, ...] = ()
    """List of supported schemes to register in ``urlparse.uses_netloc``"""

    def __init__(
        self,
        *,
        url: str,
        path: StrPath,
        progress_callback: ProgressCallbackProtocol | None = None,
        rev: str | None = None,
    ) -> None:
        r"""Initialize a tool to manage a local VCS Checkout, Clone, Copy, or Work tree.

        Parameters
        ----------
        progress_callback : func
            Retrieve live progress from ``sys.stderr`` (useful for certain vcs commands
            like ``git pull``. Use ``progress_callback``:

            >>> import os
            >>> import sys
            >>> def progress_cb(output, timestamp):
            ...     sys.stdout.write(output)
            ...     sys.stdout.flush()
            >>> class Project(BaseSync):
            ...     bin_name = 'git'
            ...     def obtain(self, *args, **kwargs):
            ...         self.ensure_dir()
            ...         self.run(
            ...             ['clone', '--progress', self.url, self.path],
            ...             log_in_real_time=True
            ...         )
            >>> r = Project(
            ...     url=f'file://{create_git_remote_repo()}',
            ...     path=str(tmp_path),
            ...     progress_callback=progress_cb
            ... )
            >>> r.obtain()
            Cloning into '...'...
            remote: Enumerating objects: ...
            remote: Counting objects: ...% (...)...
            ...
            remote: Total ... (delta 0), reused 0 (delta 0), pack-reused 0
            ...
            Receiving objects: ...% (...)...
            ...
            >>> assert r.path.exists()
            >>> assert pathlib.Path(r.path / '.git').exists()
        """
        self.url = url

        #: Callback for run updates
        self.progress_callback = progress_callback

        #: Directory to check out
        self.path: pathlib.Path
        if isinstance(path, pathlib.Path):
            self.path = path
        else:
            self.path = pathlib.Path(path)

        self.rev = rev

        # Register more schemes with urlparse for various version control
        # systems
        if hasattr(self, "schemes"):
            urlparse.uses_netloc.extend(self.schemes)
            # Python >= 2.7.4, 3.3 doesn't have uses_fragment
            if getattr(urlparse, "uses_fragment", None):
                urlparse.uses_fragment.extend(self.schemes)

        #: Logging attribute
        self.log: CmdLoggingAdapter = CmdLoggingAdapter(
            bin_name=self.bin_name,
            keyword=self.repo_name,
            logger=logger,
            extra={},
        )

    @property
    def repo_name(self) -> str:
        """Return the short name of a repo checkout."""
        return self.path.stem

    @classmethod
    def from_pip_url(cls, pip_url: str, **kwargs: t.Any) -> BaseSync:
        """Create synchronization object from pip-style URL."""
        url, rev = convert_pip_url(pip_url)
        return cls(url=url, rev=rev, **kwargs)

    def run(
        self,
        cmd: _CMD,
        cwd: None = None,
        check_returncode: bool = True,
        log_in_real_time: bool | None = None,
        *args: t.Any,
        **kwargs: t.Any,
    ) -> str:
        """Return combined stderr/stdout from a command.

        This method will also prefix the VCS command bin_name. By default runs
        using the cwd `libvcs.sync.base.BaseSync.path` of the repo.

        Parameters
        ----------
        cwd : str
            dir command is run from, defaults to `libvcs.sync.base.BaseSync.path`.

        check_returncode : bool
            Indicate whether a :exc:`~exc.CommandError` should be raised if return code
            is different from 0.

        Returns
        -------
        str
            combined stdout/stderr in a big string, newlines retained
        """
        if cwd is None:
            cwd = getattr(self, "path", None)

        if isinstance(cmd, collections.abc.Sequence):
            cmd = [self.bin_name, *cmd]
        else:
            cmd = [self.bin_name, cmd]

        return run(
            cmd,
            callback=(
                self.progress_callback if callable(self.progress_callback) else None
            ),
            check_returncode=check_returncode,
            log_in_real_time=log_in_real_time or self.log_in_real_time or False,
            cwd=cwd,
        )

    def get_position(self) -> WorkingCopyPosition:
        """Read the backend's local checkout metadata without contacting a remote.

        Returns
        -------
        WorkingCopyPosition
            Current revision, ref identity, and attachment flags.
        """
        raise NotImplementedError

    def resolve_target(self, target: SyncTarget | None = None) -> WorkingCopyPosition:
        """Resolve a target from available metadata without fetching or checking out.

        Parameters
        ----------
        target : SyncTarget | None, optional
            Explicit target selector; defaults to the constructor ``rev`` or
            the checkout's current tracked ref.

        Returns
        -------
        WorkingCopyPosition
            Resolved revision and ref identity from local metadata.

        Raises
        ------
        ValueError
            If ``target`` is unsupported for the backend or cannot be resolved
            offline.
        """
        raise NotImplementedError

    def is_dirty(self) -> bool:
        """Read native local-change metadata without contacting a remote.

        Returns
        -------
        bool
            ``True`` when tracked modifications, schedules, or untracked files
            are present.
        """
        raise NotImplementedError

    def list_recoveries(self) -> tuple[SyncResult, ...]:
        """List retained and interrupted operations without resuming their updates.

        Returns
        -------
        tuple[SyncResult, ...]
            Snapshots carrying each retained :class:`RecoveryToken` and any
            record or material validation errors.
        """
        raise NotImplementedError

    def recover_changes(
        self, token: RecoveryToken, *, destination: StrPath
    ) -> SyncResult:
        """Recover original state into a new destination while retaining the token.

        Parameters
        ----------
        token : RecoveryToken
            Token returned by ``update_repo()`` or ``list_recoveries()``.
        destination : StrPath
            Absent target directory outside the source checkout and recovery
            store; its parent directory must already exist.

        Returns
        -------
        SyncResult
            Offline recovery outcome with ``token`` retained for repeat use
            until :meth:`release_changes` is called.
        """
        raise NotImplementedError

    def release_changes(self, token: RecoveryToken) -> None:
        """Release owned recovery material explicitly, without changing the checkout.

        Parameters
        ----------
        token : RecoveryToken
            Token whose verified private artifacts should be deleted.

        Raises
        ------
        ValueError
            If ``token`` does not match this backend/store or its owned
            material is missing or ambiguous.
        """
        raise NotImplementedError

    def ensure_dir(self, *args: t.Any, **kwargs: t.Any) -> bool:
        """Assure destination path exists. If not, create directories."""
        if self.path.exists():
            return True

        if not self.path.parent.exists():
            self.path.parent.mkdir(parents=True)

        if not self.path.exists():
            self.log.debug(
                f"Project directory for {self.repo_name} does not exist @ {self.path}",
            )
            self.path.mkdir(parents=True)

        return True

    def update_repo(self, *args: t.Any, **kwargs: t.Any) -> SyncResult:
        """Pull latest changes to here from remote repository.

        Returns
        -------
        SyncResult
            Result of the sync operation, with any errors recorded.
        """
        raise NotImplementedError

    def obtain(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Checkout initial VCS repository or working copy from remote repository."""
        raise NotImplementedError

    def __repr__(self) -> str:
        """Representation of a VCS management object."""
        return f"<{self.__class__.__name__} {self.repo_name}>"
