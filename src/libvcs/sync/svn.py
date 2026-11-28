"""Tool to manage a local SVN (Subversion) working copy from a repository.

.. todo::

    The follow are from saltstack/salt (Apache license):

    - :meth:`~libvcs.sync.svn.SvnSync.get_revision_file`

    The following are pypa/pip (MIT license):

    - :meth:`~libvcs.sync.svn.SvnSync.get_revision`
"""

from __future__ import annotations

import dataclasses
import logging
import os
import pathlib
import re
import typing as t
import xml.etree.ElementTree

from libvcs import exc
from libvcs._internal.run import ProgressCallbackProtocol
from libvcs._internal.types import StrPath
from libvcs.cmd.svn import DepthLiteral, Svn

from .base import BaseSync, SyncResult, WorkingCopyPosition

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True, slots=True)
class SvnOptions:
    """Backend-specific options for Subversion synchronization.

    Attributes
    ----------
    username : str | None
        Authentication username passed as ``--username``, or ``None``.
    password : str | None
        Authentication password passed as ``--password`` and omitted from
        ``repr()``, or ``None``.
    depth : {"empty", "files", "immediates", "infinity"} | None
        Ambient working-copy depth passed to ``svn checkout``, or ``None``.
    trust_server_cert : bool
        Pass ``--trust-server-cert`` during non-interactive HTTPS operations
        when ``True``.
    ignore_externals : bool
        Omit externals definitions during ``svn checkout`` when ``True``.
    """

    username: str | None = None
    password: str | None = dataclasses.field(default=None, repr=False)
    depth: DepthLiteral = None
    trust_server_cert: bool = False
    ignore_externals: bool = False

    def __post_init__(self) -> None:
        """Validate Subversion option types without running Subversion."""
        for name in ("username", "password"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                msg = f"{name} must be a string or None"
                raise TypeError(msg)
            if value is not None and "\0" in value:
                msg = f"{name} must not contain NUL"
                raise ValueError(msg)
        if self.depth not in (None, "empty", "files", "immediates", "infinity"):
            msg = "depth must be empty, files, immediates, infinity, or None"
            raise ValueError(msg)
        for name in ("trust_server_cert", "ignore_externals"):
            if not isinstance(getattr(self, name), bool):
                msg = f"{name} must be a boolean"
                raise TypeError(msg)


class SvnUrlRevFormattingError(ValueError):
    """Raised when SVN Revision output is not in the expected format."""

    def __init__(self, data: str, *args: object) -> None:
        super().__init__(f"Badly formatted data: {data!r}")


class SvnSync(BaseSync):
    """Tool to manage a local SVN (Subversion) working copy from a SVN repository."""

    bin_name = "svn"
    schemes = ("svn", "svn+ssh", "svn+http", "svn+https", "svn+svn")
    cmd: Svn
    options_type: t.ClassVar[type[SvnOptions]] = SvnOptions

    def __init__(
        self,
        *,
        url: str,
        path: StrPath,
        options: SvnOptions | None = None,
        progress_callback: ProgressCallbackProtocol | None = None,
        rev: str | None = None,
    ) -> None:
        """Working copy of a SVN repository.

        Parameters
        ----------
        url : str
            URL in subversion repository

        options : SvnOptions, optional
            Subversion-specific checkout and transport configuration.
        """
        if options is None:
            options = SvnOptions()
        elif not isinstance(options, SvnOptions):
            msg = "options must be an SvnOptions instance"
            raise TypeError(msg)
        self.options = options
        super().__init__(
            url=url,
            path=path,
            progress_callback=progress_callback,
            rev=rev,
        )

        self.cmd = Svn(path=path, progress_callback=self.progress_callback)

    def obtain(self, quiet: bool | None = None, *args: t.Any, **kwargs: t.Any) -> None:
        """Check out a working copy from a SVN repository."""
        url, rev = self.url, self.rev

        self.cmd.checkout(
            url=url,
            revision=rev,
            username=self.options.username,
            password=self.options.password,
            depth=self.options.depth,
            trust_server_cert=self.options.trust_server_cert,
            ignore_externals=self.options.ignore_externals,
            non_interactive=True,
            quiet=True,
            check_returncode=True,
            **kwargs,
        )

    def get_position(self) -> WorkingCopyPosition:
        """Read base revisions and switched subtrees without contacting the server."""
        info = xml.etree.ElementTree.fromstring(
            self.cmd.run(["info", "--xml", "--", "."]),
        )
        entries = info.findall("entry")
        if not entries or entries[0].findtext("url") is None:
            message = "missing working-copy entry"
            raise SvnUrlRevFormattingError(message)
        root = entries[0]
        status = xml.etree.ElementTree.fromstring(
            self.cmd.run(
                ["status", "--verbose", "--xml", "--ignore-externals", "--", "."],
            ),
        )
        revisions = {
            item.attrib["revision"]
            for item in status.iter("wc-status")
            if item.attrib.get("revision", "").isdecimal()
        }
        return WorkingCopyPosition(
            revision=root.attrib["revision"],
            ref_name=t.cast("str", root.findtext("url")),
            ref_kind="url",
            follows=self.rev in (None, "HEAD"),
            mixed=len(revisions) > 1,
            switched=any(
                item.get("switched") == "true" for item in status.iter("wc-status")
            ),
        )

    def get_revision_file(self, location: str) -> int:
        """Return revision for a file."""
        current_rev = self.cmd.info(location)

        INI_RE = re.compile(r"^([^:]+):\s+(\S.*)$", re.MULTILINE)

        info_list = INI_RE.findall(current_rev)
        return int(dict(info_list)["Revision"])

    def get_revision(self, location: str | None = None) -> int:
        """Return maximum revision for all files under a given location."""
        if not location:
            location = self.url

        if pathlib.Path(location).exists() and not pathlib.Path(location).is_dir():
            return self.get_revision_file(location)

        # Note: taken from setuptools.command.egg_info
        revision = 0

        for base, dirs, _files in os.walk(location):
            if ".svn" not in dirs:
                dirs[:] = []
                continue  # no sense walking uncontrolled subdirs
            dirs.remove(".svn")
            entries_fn = pathlib.Path(base) / ".svn" / "entries"
            if not entries_fn.exists():
                # FIXME: should we warn?
                continue

            dirurl, localrev = SvnSync._get_svn_url_rev(base)

            if base == location:
                assert dirurl is not None
                base = dirurl + "/"  # save the root url
            elif not dirurl or not dirurl.startswith(base):
                dirs[:] = []
                continue  # not part of the same svn tree, skip it
            revision = max(revision, localrev)
        return revision

    def update_repo(
        self,
        dest: str | None = None,
        *args: t.Any,
        **kwargs: t.Any,
    ) -> SyncResult:
        """Fetch changes from SVN repository to local working copy.

        Parameters
        ----------
        dest : str or None, optional
            Destination path override for the working copy.

        Returns
        -------
        SyncResult
            Result of the sync operation, with any errors recorded.
        """
        result = SyncResult()
        self.ensure_dir()
        if pathlib.Path(self.path / ".svn").exists():
            try:
                self.cmd.checkout(
                    url=self.url,
                    revision=self.rev,
                    username=self.options.username,
                    password=self.options.password,
                    trust_server_cert=self.options.trust_server_cert,
                    ignore_externals=self.options.ignore_externals,
                    non_interactive=True,
                    quiet=True,
                    check_returncode=True,
                    **kwargs,
                )
            except exc.CommandError as e:
                result.add_error("checkout", str(e), exception=e)
        else:
            try:
                self.obtain()
            except exc.CommandError as e:
                self.log.exception("Failed to obtain repository")
                result.add_error("obtain", str(e), exception=e)
                return result
            return self.update_repo()
        return result

    @classmethod
    def _get_svn_url_rev(cls, location: str) -> tuple[str | None, int]:
        svn_xml_url_re = re.compile(r'url="([^"]+)"')
        svn_rev_re = re.compile(r'committed-rev="(\d+)"')
        svn_info_xml_rev_re = re.compile(r'\s*revision="(\d+)"')
        svn_info_xml_url_re = re.compile(r"<url>(.*)</url>")

        entries_path = pathlib.Path(location) / ".svn" / "entries"
        if entries_path.exists():
            with entries_path.open() as f:
                data = f.read()
        else:  # subversion >= 1.7 does not have the 'entries' file
            data = ""

        url = None
        if data.startswith(("8", "9", "10")):
            entries = list(map(str.splitlines, data.split("\n\x0c\n")))
            del entries[0][0]  # get rid of the '8'
            url = entries[0][3]
            revs = [int(d[9]) for d in entries if len(d) > 9 and d[9]] + [0]
        elif data.startswith("<?xml"):
            match = svn_xml_url_re.search(data)
            if not match:
                raise SvnUrlRevFormattingError(data=data)
            url = match.group(1)  # get repository URL
            revs = [int(m.group(1)) for m in svn_rev_re.finditer(data)] + [0]
        else:
            try:
                # Note that using get_remote_call_options is not necessary here
                # because `svn info` is being run against a local directory.
                # We don't need to worry about making sure interactive mode
                # is being used to prompt for passwords, because passwords
                # are only potentially needed for remote server requests.
                xml = Svn(path=pathlib.Path(location).parent).info(
                    target=pathlib.Path(location),
                    xml=True,
                )
                match = svn_info_xml_url_re.search(xml)
                assert match is not None
                url = match.group(1)
                revs = [int(m.group(1)) for m in svn_info_xml_rev_re.finditer(xml)]
            except Exception:
                url, revs = None, []

        rev = max(revs) if revs else 0

        return url, rev
