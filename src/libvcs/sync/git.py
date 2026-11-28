"""Tool to manage a local git clone from an external git repository.

.. todo::

    From https://github.com/saltstack/salt (Apache License):

    - :meth:`~libvcs.sync.git.GitSync.remote`
    - :meth:`~libvcs.sync.git.GitSync.set_remote`

    From pip (MIT License):

    - :meth:`~libvcs.sync.git.GitSync.set_remote`
    - :func:`~libvcs.sync.git.convert_pip_url`
    - :meth:`~libvcs.sync.git.GitSync.get_revision`
    - :meth:`~libvcs.sync.git.GitSync.get_git_version`
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import pathlib
import re
import typing as t
from urllib import parse as urlparse

from libvcs import exc
from libvcs._internal.run import ProgressCallbackProtocol, reject_option_like
from libvcs._internal.types import StrPath
from libvcs.cmd.git import Git
from libvcs.cmd.git_filter import Auto, GitFilterInput, filter_specs
from libvcs.sync.base import (
    BaseSync,
    SyncResult,
    VCSLocation,
    WorkingCopyPosition,
    convert_pip_url as base_convert_pip_url,
)

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True, slots=True)
class GitOptions:
    """Backend-specific options for Git synchronization.

    Attributes
    ----------
    depth : int | None
        Positive shallow-history depth applied to initial clones and submodules,
        or ``None`` for full history.
    filter : GitFilterInput | None
        Partial-clone object filter normalized to canonical ``--filter`` specs
        (or :class:`~libvcs.cmd.git_filter.Auto`), or ``None`` for unfiltered
        clones.
    tls_verify : bool
        Whether Git verifies HTTPS certificates (``False`` passes
        ``-c http.sslVerify=false``).
    """

    depth: int | None = None
    filter: GitFilterInput | None = None
    tls_verify: bool = True

    def __post_init__(self) -> None:
        """Validate and snapshot Git options without running Git."""
        if self.depth is not None and (
            isinstance(self.depth, bool)
            or not isinstance(self.depth, int)
            or self.depth < 1
        ):
            msg = "depth must be a positive integer or None"
            raise ValueError(msg)
        if not isinstance(self.tls_verify, bool):
            msg = "tls_verify must be a boolean"
            raise TypeError(msg)
        specs = filter_specs(self.filter)
        if specs == ("auto",):
            canonical_filter: GitFilterInput | None = Auto()
        else:
            canonical_filter = specs or None
        object.__setattr__(self, "filter", canonical_filter)


class GitStatusParsingException(exc.LibVCSException):
    """Raised when git status output is not in the expected format."""

    def __init__(self, git_status_output: str, *args: object) -> None:
        super().__init__(
            "Could not find match for git-status(1)" + f"Output: {git_status_output}",
        )


class GitRemoteOriginMissing(exc.LibVCSException):
    """Raised when git origin remote was not found."""

    def __init__(self, remotes: list[str], *args: object) -> None:
        super().__init__(f"Missing origin. Remotes: {', '.join(remotes)}")


class GitRemoteSetError(exc.LibVCSException):
    """Raised when a git remote could not be set."""

    def __init__(self, remote_name: str) -> None:
        super().__init__(f"Remote {remote_name} not found after setting")


class GitNoBranchFound(exc.LibVCSException):
    """Raised with git branch could not be found."""

    def __init__(self, *args: object) -> None:
        super().__init__("No branch found for git repository")


class GitRemoteRefNotFound(exc.CommandError):
    """Raised when a git remote ref (tag, branch) could not be found."""

    _message: str

    def __init__(self, git_tag: str, ref_output: str, *args: object) -> None:
        self._message = (
            f"Could not fetch remote in refs/remotes/{git_tag}. Output: {ref_output}"
        )
        super().__init__(self._message)

    def __str__(self) -> str:
        """Return descriptive message without requiring cmd attribute."""
        return self._message


@dataclasses.dataclass
class GitRemote:
    """Structure containing git working copy information.

    Attributes
    ----------
    name : str
        Remote name as git records it, e.g. ``origin``.
    fetch_url : str
        URL git fetches from for this remote.
    push_url : str
        URL git pushes to for this remote. Same as ``fetch_url`` unless a
        separate push URL is configured.
    """

    name: str
    fetch_url: str
    push_url: str


GitSyncRemoteDict = dict[str, GitRemote]
GitRemotesArgs = None | GitSyncRemoteDict | dict[str, str]


@dataclasses.dataclass
class GitStatus:
    """Git status information.

    Fields hold the ``# branch.*`` headers of ``git status -sb
    --porcelain=2`` as strings, unconverted. Each is ``None`` when the header
    is absent from the output :meth:`GitStatus.from_stdout` parsed.

    Attributes
    ----------
    branch_oid : str | None
        Commit SHA of ``HEAD``. ``None`` on an unborn branch, where git
        reports ``(initial)`` instead of a SHA.
    branch_head : str | None
        Checked-out branch name, or ``(detached)`` when ``HEAD`` points at a
        commit rather than a branch.
    branch_upstream : str | None
        Upstream branch ``HEAD`` tracks, e.g. ``origin/master``. ``None``
        when the branch has no upstream configured.
    branch_ab : str | None
        Ahead/behind counts as git prints them, e.g. ``+0 -0``. ``None``
        without an upstream to compare against.
    branch_ahead : str | None
        Commit count ahead of the upstream, taken from ``branch_ab``.
    branch_behind : str | None
        Commit count behind the upstream, taken from ``branch_ab``.
    """

    branch_oid: str | None = None
    branch_head: str | None = None
    branch_upstream: str | None = None
    branch_ab: str | None = None
    branch_ahead: str | None = None
    branch_behind: str | None = None

    @classmethod
    def from_stdout(cls, value: str) -> GitStatus:
        """Return ``git status -sb --porcelain=2`` extracted to a dict.

        Returns
        -------
        Dictionary of git repo's status
        """
        pattern = re.compile(
            r"""[\n\r]?
            (
                #
                \W+
                branch.oid\W+
                (?P<branch_oid>
                    [a-f0-9]{40}
                )
            )?
            (
                #
                \W+
                branch.head
                [\W]+
                (?P<branch_head>
                    .*
                )

            )?
            (
                #
                \W+
                branch.upstream
                [\W]+
                (?P<branch_upstream>
                    .*
                )
            )?
            (
                #
                \W+
                branch.ab
                [\W]+
                (?P<branch_ab>
                    \+(?P<branch_ahead>\d+)
                    \W{1}
                    \-(?P<branch_behind>\d+)
                )
            )?
            """,
            re.VERBOSE | re.MULTILINE,
        )
        matches = pattern.search(value)

        if matches is None:
            raise GitStatusParsingException(git_status_output=value)
        return cls(**matches.groupdict())


def convert_pip_url(pip_url: str) -> VCSLocation:
    """Convert pip-style URL to a VCSLocation.

    Prefixes stub URLs like 'user@hostname:user/repo.git' with 'ssh://'.
    That's required because although they use SSH they sometimes doesn't
    work with a ssh:// scheme (e.g. Github). But we need a scheme for
    parsing. Hence we remove it again afterwards and return it as a stub.
    The manpage for git-clone(1) refers to this as the "scp-like styntax".
    """
    if "://" not in pip_url:
        assert "file:" not in pip_url
        pip_url = pip_url.replace("git+", "git+ssh://")
        url, rev = base_convert_pip_url(pip_url)
        url = url.replace("ssh://", "")
    elif "github.com:" in pip_url:
        msg = (
            "Repo {} is malformatted, please use the convention {} for "
            "ssh / private GitHub repositories.".format(
                pip_url,
                "git+https://github.com/username/repo.git",
            )
        )
        raise exc.LibVCSException(
            msg,
        )
    else:
        url, rev = base_convert_pip_url(pip_url)

    return VCSLocation(url=url, rev=rev)


class GitSync(BaseSync):
    """Tool to manage a local git clone from an external git repository."""

    bin_name = "git"
    schemes = ("git+http", "git+https", "git+file")
    cmd: Git
    _remotes: GitSyncRemoteDict
    options_type: t.ClassVar[type[GitOptions]] = GitOptions

    def __init__(
        self,
        *,
        url: str,
        path: StrPath,
        options: GitOptions | None = None,
        remotes: GitRemotesArgs = None,
        progress_callback: ProgressCallbackProtocol | None = None,
        rev: str | None = None,
    ) -> None:
        """Local git repository.

        Parameters
        ----------
        url : str
            URL of repo

        options : GitOptions, optional
            Git-specific clone and transport configuration.

        Examples
        --------
        .. code-block:: python

            import os
            from libvcs.sync.git import GitSync

            checkout = pathlib.Path(__name__) + '/' + 'my_libvcs'

            repo = GitSync(
               url="https://github.com/vcs-python/libvcs",
               path=checkout,
               remotes={
                   'gitlab': 'https://gitlab.com/vcs-python/libvcs'
               }
            )

        .. code-block:: python

            import os
            from libvcs.sync.git import GitSync

            checkout = pathlib.Path(__name__) + '/' + 'my_libvcs'

            repo = GitSync(
               url="https://github.com/vcs-python/libvcs",
               path=checkout,
               remotes={
                   'gitlab': {
                       'fetch_url': 'https://gitlab.com/vcs-python/libvcs',
                       'push_url': 'https://gitlab.com/vcs-python/libvcs',
                   },
               }
            )
        """
        if options is None:
            options = GitOptions()
        elif not isinstance(options, GitOptions):
            msg = "options must be a GitOptions instance"
            raise TypeError(msg)
        self.options = options

        self._remotes: GitSyncRemoteDict

        if remotes is None:
            self._remotes: GitSyncRemoteDict = {
                "origin": GitRemote(name="origin", fetch_url=url, push_url=url),
            }
        elif isinstance(remotes, dict):
            self._remotes = {}
            for remote_name, remote_url in remotes.items():
                if isinstance(remote_url, str):
                    self._remotes[remote_name] = GitRemote(
                        name=remote_name,
                        fetch_url=remote_url,
                        push_url=remote_url,
                    )
                elif isinstance(remote_url, dict):
                    self._remotes[remote_name] = GitRemote(
                        fetch_url=remote_url["fetch_url"],
                        push_url=remote_url["push_url"],
                        name=remote_name,
                    )
                elif isinstance(remote_url, GitRemote):
                    self._remotes[remote_name] = remote_url

        if url and "origin" not in self._remotes:
            self._remotes["origin"] = GitRemote(
                name="origin",
                fetch_url=url,
                push_url=url,
            )
        super().__init__(
            url=url,
            path=path,
            progress_callback=progress_callback,
            rev=rev,
        )

        self.cmd = Git(path=path, progress_callback=self.progress_callback)

        origin = (
            self._remotes.get("origin")
            if "origin" in self._remotes
            else next(iter(self._remotes.items()))[1]
        )
        if origin is None:
            raise GitRemoteOriginMissing(remotes=list(self._remotes.keys()))
        self.url = self.chomp_protocol(origin.fetch_url)

    @classmethod
    def from_pip_url(cls, pip_url: str, **kwargs: t.Any) -> GitSync:
        """Clone a git repository from a pip-style URL."""
        url, rev = convert_pip_url(pip_url)
        return cls(url=url, rev=rev, **kwargs)

    def get_revision(self) -> str:
        """Return current revision. Initial repositories return 'initial'."""
        try:
            return self.cmd.rev_parse(
                verify=True, args="HEAD", check_returncode=True
            ).strip()
        except exc.CommandError:
            return "initial"

    def set_remotes(self, overwrite: bool = False) -> None:
        """Apply remotes in local repository to match GitSync's configuration."""
        remotes = self._remotes
        if isinstance(remotes, dict):
            for remote_name, git_remote_repo in remotes.items():
                existing_remote = self.remote(remote_name)
                if isinstance(git_remote_repo, GitRemote):
                    if (
                        not existing_remote
                        or existing_remote.fetch_url != git_remote_repo.fetch_url
                    ):
                        self.set_remote(
                            name=remote_name,
                            url=git_remote_repo.fetch_url,
                            overwrite=overwrite,
                        )
                        # refresh if we're setting it, so push can be checked
                        existing_remote = self.remote(remote_name)
                    if git_remote_repo.push_url and (
                        not existing_remote
                        or existing_remote.push_url != git_remote_repo.push_url
                    ):
                        self.set_remote(
                            name=remote_name,
                            url=git_remote_repo.push_url,
                            push=True,
                            overwrite=overwrite,
                        )
                elif (
                    not existing_remote
                    or existing_remote.fetch_url != git_remote_repo.fetch_url
                ):
                    self.set_remote(
                        name=remote_name,
                        url=git_remote_repo.fetch_url,
                        overwrite=overwrite,
                    )

    def obtain(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Retrieve the repository, clone if doesn't exist."""
        self.ensure_dir()

        url = self.url

        self.log.info("Cloning.")
        self.cmd.clone(
            url=url,
            progress=True,
            depth=self.options.depth,
            _filter=self.options.filter,
            config={"http.sslVerify": False} if not self.options.tls_verify else None,
            log_in_real_time=True,
            check_returncode=True,
        )

        submodule_filter = self.options.filter
        if isinstance(self.options.filter, Auto):
            tracked = self.cmd.run(["ls-files", "--stage", "-z"], check_returncode=True)
            if any(entry.startswith("160000 ") for entry in tracked.split("\0")):
                msg = (
                    "options.filter: auto cannot be applied to repository submodules; "
                    "the parent clone remains at the destination"
                )
                raise ValueError(msg)
            submodule_filter = None

        self.log.info("Initializing submodules.")
        self.cmd.submodule.init(
            log_in_real_time=True,
        )
        self.cmd.submodule.update(
            init=True,
            recursive=True,
            depth=self.options.depth,
            _filter=submodule_filter,
            config=({"http.sslVerify": False} if not self.options.tls_verify else None),
            log_in_real_time=True,
        )

        self.set_remotes(overwrite=True)

    def update_repo(
        self,
        set_remotes: bool = False,
        *args: t.Any,
        **kwargs: t.Any,
    ) -> SyncResult:
        """Pull latest changes from git remote.

        .. todo::

            Honor ``depth`` on update by deepening or unshallowing the existing
            checkout when the requested depth differs from what is on disk.
            Tracked in https://github.com/vcs-python/libvcs/issues/532. Edges to
            handle: ``git fetch --depth N`` against a full checkout truncates it
            to shallow, and ``git fetch --unshallow`` against a complete repo is
            a fatal error (guard with ``git rev-parse --is-shallow-repository``).

        Parameters
        ----------
        set_remotes : bool
            If True, configure remotes before updating.

        Returns
        -------
        SyncResult
            Result of the sync operation, with any errors recorded.
        """
        result = SyncResult()
        self.ensure_dir()

        if not pathlib.Path(self.path / ".git").is_dir():
            try:
                self.obtain()
            except exc.CommandError as e:
                self.log.exception("Failed to obtain repository")
                result.add_error("obtain", str(e), exception=e)
                return result
            return self.update_repo(set_remotes=set_remotes)

        if set_remotes:
            try:
                self.set_remotes(overwrite=True)
            except exc.CommandError as e:
                self.log.exception("Failed to set remotes")
                result.add_error("set-remotes", str(e), exception=e)
                return result

        # Get requested revision or tag
        url, git_tag = self.url, getattr(self, "rev", None)

        if git_tag:
            try:
                reject_option_like(str(git_tag), name="rev")
            except exc.LibVCSException as e:
                result.add_error("rev", str(e), exception=e)
                return result

        if not git_tag:
            self.log.debug("No git revision set, defaulting to origin/master")
            try:
                symref = self.cmd.symbolic_ref(
                    name="HEAD",
                    short=True,
                    check_returncode=True,
                )
                git_tag = symref.rstrip() if symref else "origin/master"
            except exc.CommandError as e:
                self.log.exception("Failed to determine current branch")
                result.add_error("symbolic-ref", str(e), exception=e)
                return result
        self.log.debug("git_tag: %s", git_tag)

        self.log.info("Updating to '%s'.", git_tag)

        # Get head sha
        try:
            head_sha = self.cmd.rev_list(
                commit="HEAD",
                max_count=1,
                check_returncode=True,
            ).strip()
        except exc.CommandError as e:
            self.log.exception("Failed to get the hash for HEAD")
            result.add_error("rev-list-head", str(e), exception=e)
            return result

        self.log.debug("head_sha: %s", head_sha)

        # If a remote ref is asked for, which can possibly move around,
        # we must always do a fetch and checkout.
        show_ref_output = self.cmd.show_ref(pattern=git_tag, check_returncode=False)
        self.log.debug("show_ref_output: %s", show_ref_output)
        is_remote_ref = "remotes" in show_ref_output
        self.log.debug("is_remote_ref: %s", is_remote_ref)

        # show-ref output is in the form "<sha> refs/remotes/<remote>/<tag>"
        # we must strip the remote from the tag.
        try:
            git_remote_name = self.get_current_remote_name()
        except (exc.CommandError, GitNoBranchFound, GitRemoteSetError) as e:
            self.log.exception("Failed to determine remote name")
            result.add_error("remote-name", str(e), exception=e)
            return result

        if f"refs/remotes/{git_tag}" in show_ref_output:
            m = re.match(
                r"^[0-9a-f]{40} refs/remotes/"
                r"(?P<git_remote_name>[^/]+)/"
                r"(?P<git_tag>.+)$",
                show_ref_output,
                re.MULTILINE,
            )
            if m is None:
                ref_err = GitRemoteRefNotFound(
                    git_tag=git_tag,
                    ref_output=show_ref_output,
                )
                self.log.error("Remote ref not found: '%s'", git_tag)
                result.add_error(
                    "remote-ref-not-found",
                    str(ref_err),
                    exception=ref_err,
                )
                return result
            git_remote_name = m.group("git_remote_name")
            git_tag = m.group("git_tag")
        self.log.debug("git_remote_name: %s", git_remote_name)
        self.log.debug("git_tag: %s", git_tag)

        # This will fail if the tag does not exist (it probably has not
        # been fetched yet).
        #
        # When the ref is local, use the fully-qualified refs/heads/ path
        # if available to avoid ambiguity with paths (e.g. a branch named
        # "notes" when a directory "notes/" also exists).
        if is_remote_ref:
            rev_list_commit = git_remote_name + "/" + git_tag
        elif f"refs/heads/{git_tag}" in show_ref_output:
            rev_list_commit = f"refs/heads/{git_tag}"
        else:
            rev_list_commit = git_tag
        try:
            error_code = 0
            tag_sha = self.cmd.rev_list(
                commit=rev_list_commit,
                max_count=1,
            ).strip()

        except exc.CommandError as e:
            # Intentionally not recorded in SyncResult: the ref may not be
            # fetched yet.  The error_code drives the fetch-then-checkout
            # logic below.  Ambiguity errors are prevented by the
            # refs/heads/ disambiguation above.
            error_code = e.returncode if e.returncode is not None else 0
            tag_sha = ""
        self.log.debug("tag_sha: %s", tag_sha)

        # Is the hash checkout out what we want?
        somethings_up = (error_code, is_remote_ref, tag_sha != head_sha)
        if all(not x for x in somethings_up):
            self.log.info("Already up-to-date.")
            return result

        try:
            process = self.cmd.fetch(
                config=(
                    {"http.sslVerify": False} if not self.options.tls_verify else None
                ),
                log_in_real_time=True,
                check_returncode=True,
            )
        except exc.CommandError as e:
            self.log.exception("Failed to fetch repository '%s'", url)
            result.add_error("fetch", str(e), exception=e)
            return result

        if is_remote_ref:
            # Check if stash is needed
            try:
                process = self.cmd.status(porcelain=True, untracked_files="no")
            except exc.CommandError as e:
                self.log.exception("Failed to get the status")
                result.add_error("status", str(e), exception=e)
                return result
            need_stash = len(process) > 0

            # If not in clean state, stash changes in order to be able
            # to be able to perform git pull --rebase
            if need_stash:
                # If Git < 1.7.6, uses --quiet --all
                git_stash_save_options = "--quiet"
                try:
                    process = self.cmd.stash.save(message=git_stash_save_options)
                except exc.CommandError as e:
                    self.log.exception("Failed to stash changes")
                    result.add_error("stash-save", str(e), exception=e)
                    return result

            # Checkout the remote branch
            try:
                process = self.cmd.checkout(
                    branch=git_tag,
                    check_returncode=True,
                )
            except exc.CommandError as e:
                self.log.exception("Failed to checkout tag: '%s'", git_tag)
                result.add_error("checkout", str(e), exception=e)
                return result

            # Rebase changes from the remote branch
            try:
                process = self.cmd.rebase(upstream=git_remote_name + "/" + git_tag)
            except exc.CommandError as e:
                if any(msg in str(e) for msg in ["invalid_upstream", "Aborting"]):
                    self.log.exception("Invalid upstream remote. Rebase aborted.")
                    result.add_error("rebase", str(e), exception=e)
                    return result
                else:
                    # Rebase failed: Restore previous state.
                    with contextlib.suppress(exc.CommandError):
                        self.cmd.rebase(abort=True)
                    if need_stash:
                        with contextlib.suppress(exc.CommandError):
                            self.cmd.stash.pop(index=True, quiet=True)

                    self.log.exception(
                        f"\nFailed to rebase in: '{self.path}'.\n"
                        "You will have to resolve the conflicts manually",
                    )
                    result.add_error("rebase", str(e), exception=e)
                    return result

            if need_stash:
                try:
                    process = self.cmd.stash.pop(index=True, quiet=True)
                except exc.CommandError:
                    # Stash pop --index failed: Try again dropping the index
                    with contextlib.suppress(exc.CommandError):
                        self.cmd.reset(hard=True, quiet=True)
                    try:
                        process = self.cmd.stash.pop(quiet=True)
                    except exc.CommandError as e:
                        # Stash pop failed: Restore previous state.
                        with contextlib.suppress(exc.CommandError):
                            self.cmd.reset(
                                pathspec=head_sha,
                                hard=True,
                                quiet=True,
                            )
                        with contextlib.suppress(exc.CommandError):
                            self.cmd.stash.pop(index=True, quiet=True)
                        self.log.exception(
                            f"\nFailed to rebase in: '{self.path}'.\n"
                            "You will have to resolve the "
                            "conflicts manually",
                        )
                        result.add_error("stash-pop", str(e), exception=e)
                        return result

        else:
            try:
                process = self.cmd.checkout(
                    branch=git_tag,
                    check_returncode=True,
                )
            except exc.CommandError as e:
                self.log.exception("Failed to checkout tag: '%s'", git_tag)
                result.add_error("checkout", str(e), exception=e)
                return result

        try:
            self.cmd.submodule.update(
                recursive=True,
                init=True,
                config=(
                    {"http.sslVerify": False} if not self.options.tls_verify else None
                ),
                log_in_real_time=True,
            )
        except exc.CommandError as e:
            self.log.exception("Failed to update submodules")
            result.add_error("submodule-update", str(e), exception=e)
        return result

    def get_position(self) -> WorkingCopyPosition:
        """Read HEAD without fetching; detached commits do not follow updates."""
        revision = self.cmd.run(["rev-parse", "--verify", "HEAD"]).strip()
        try:
            branch = self.cmd.run(
                ["symbolic-ref", "--quiet", "HEAD"],
                check_returncode=True,
            ).strip()
        except exc.CommandError as error:
            if error.returncode != 1:
                raise
        else:
            return WorkingCopyPosition(
                revision,
                branch.removeprefix("refs/heads/"),
                "branch",
                follows=True,
            )
        return WorkingCopyPosition(revision, revision, "commit", follows=False)

    def remotes(self) -> GitSyncRemoteDict:
        """Return remotes like git remote -v.

        Parameters
        ----------
        flat : bool
            Return a dict of ``tuple`` instead of ``dict``, default `False`.

        Returns
        -------
        dict of git upstream / remote URLs
        """
        remotes = {}

        ret = self.cmd.remotes.ls()

        for r in ret:
            # FIXME: Cast to the GitRemote that sync uses, for now
            remote = self.remote(r.remote_name)
            if remote is not None:
                remotes[r.remote_name] = remote
        return remotes

    def remote(self, name: str, **kwargs: t.Any) -> GitRemote | None:
        """Get the fetch and push URL for a specified remote name.

        Parameters
        ----------
        name : str
            The remote name used to define the fetch and push URL

        Returns
        -------
        Remote name and url in tuple form

        Notes
        -----
        Uses ``git remote -v`` via the remote manager rather than
        ``git remote show -n``. ``git remote show`` also enumerates every
        remote-tracking ref, which pipes thousands of lines through the
        subprocess progress callback for repositories with large branch
        counts (e.g. ``openai/codex`` at 2,400+ refs) and can appear to
        hang. ``git remote -v`` is O(remotes) and cannot block on ref
        enumeration. The remote manager is uncached -- each call shells
        out -- so repeated calls in a loop will still spawn one
        subprocess apiece.

        Subprocess failures from the underlying ``git remote -v`` are
        suppressed and returned as ``None`` to preserve the resilience
        contract callers relied on with the previous ``git remote show``
        path (which wrapped the same call in ``try / except
        LibVCSException``).
        """
        try:
            remote_cmd = self.cmd.remotes.get(remote_name=name, default=None)
        except exc.LibVCSException:
            return None
        if remote_cmd is None:
            return None

        fetch_url = (remote_cmd.fetch_url or "").strip()
        if not fetch_url:
            return None

        # When no explicit ``remote.<name>.pushurl`` is set, git itself falls
        # back to the fetch URL -- mirror that so callers always see a URL.
        push_url = (remote_cmd.push_url or fetch_url).strip()

        return GitRemote(
            name=name,
            fetch_url=fetch_url,
            push_url=push_url,
        )

    def set_remote(
        self,
        name: str,
        url: str,
        push: bool = False,
        overwrite: bool = False,
    ) -> GitRemote:
        """Set remote with name and URL like git remote add.

        Parameters
        ----------
        name : str
            Remote name.
        url : str
            Remote URL.
        push : bool, default: False
            Configure ``remote.<name>.pushurl`` instead of the fetch URL.
        overwrite : bool, default: False
            Update the fetch URL when ``name`` already exists.
        """
        url = self.chomp_protocol(url)
        remote_cmd = self.cmd.remotes.get(remote_name=name, default=None)

        if remote_cmd is not None and (overwrite or push):
            remote_cmd.set_url(url=url, push=push, check_returncode=True)
        else:
            self.cmd.remotes.add(name=name, url=url, check_returncode=True)

        remote = self.remote(name=name)
        if remote is None:
            raise GitRemoteSetError(remote_name=name)
        return remote

    @staticmethod
    def chomp_protocol(url: str) -> str:
        """Return clean VCS url from RFC-style url.

        Parameters
        ----------
        url : str
            PIP-style url

        Returns
        -------
        URL as VCS software would accept it
        """
        if "+" in url:
            url = url.split("+", 1)[1]
        scheme, netloc, path, query, _frag = urlparse.urlsplit(url)
        url = urlparse.urlunsplit((scheme, netloc, path, query, ""))
        if url.startswith("ssh://git@github.com/"):
            url = url.replace("ssh://", "git+ssh://")
        elif "://" not in url:
            assert "file:" not in url
            url = url.replace("git+", "git+ssh://")
            url = url.replace("ssh://", "")
        return url

    def get_git_version(self) -> str:
        """Return current version of git binary.

        Returns
        -------
        git version
        """
        VERSION_PFX = "git version "
        version = self.cmd.version()
        if version.startswith(VERSION_PFX):
            version = version[len(VERSION_PFX) :].split()[0]
        else:
            version = ""
        return ".".join(version.split(".")[:3])

    def status(self) -> GitStatus:
        """Retrieve status of project in dict format.

        Wraps ``git status --sb --porcelain=2``. Does not include changed files, yet.

        Returns
        -------
        Status of current checked out repository

        Examples
        --------
        >>> git_repo = GitSync(
        ...     url=f'file://{create_git_remote_repo()}',
        ...     path=tmp_path
        ... )
        >>> git_repo.obtain()
        >>> git_repo.status()
        GitStatus(\
branch_oid='...', branch_head='master', \
branch_upstream='origin/master', \
branch_ab='+0 -0', \
branch_ahead='0', \
branch_behind='0'\
)
        """
        return GitStatus.from_stdout(
            self.cmd.status(short=True, branch=True, porcelain="2"),
        )

    def get_current_remote_name(self) -> str:
        """Retrieve name of the remote / upstream of currently checked out branch.

        Returns
        -------
        If upstream the same, returns ``branch_name``.
        If upstream mismatches, returns ``remote_name/branch_name``.
        """
        match = self.status()

        if match.branch_upstream is None:  # no upstream set
            if match.branch_head is None:
                raise GitNoBranchFound
            return match.branch_head
        if match.branch_head is None:
            return match.branch_upstream

        return match.branch_upstream.replace("/" + match.branch_head, "")
