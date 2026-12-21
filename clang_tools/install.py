"""
``clang_tools.install``
-----------------------

The module that performs the installation of clang-tools.
"""

import filecmp
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import NamedTuple, cast

from . import (
    MAX_VERSION,
    MIN_VERSION,
    RESET_COLOR,
    YELLOW,
    binary_repo,
    binary_tag,
    index_url,
    install_arch,
    install_os,
    suffix,
)
from .util import (
    PyPIFallback,
    download_file,
    fetch_index,
    get_sha_checksum,
    major_version,
    verify_sha512,
    version_key,
    version_matches,
)

#: This pattern is designed to match only the major version number.
RE_PARSE_VERSION = re.compile(rb"version\s([\d\.]+)", re.MULTILINE)
#: A binary's file name: no path separators, and not ``.`` or ``..``.
RE_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
#: A file or directory name in an archive, such as ``__stddef_max_align_t.h``.
RE_ENTRY_NAME = re.compile(r"[A-Za-z0-9_.+-]+")


class Found(NamedTuple):
    """An installed tool, found by `is_installed()`."""

    #: The resolved path of the tool.
    path: Path
    #: The version that the tool prints, such as ``21.1.8``.
    version: str


def is_installed(
    tool_name: str, version: str, directory: str | None = None
) -> Found | None:
    """Detect if the specified tool is installed.

    :param tool_name: The name of the specified tool.
    :param version: The version to expect, such as ``21`` or ``21.1.8``.
    :param directory: The install directory, which is looked in before ``PATH``.

    :returns: The detected tool (if found), otherwise `None`.
    """
    exe_name = (
        f"{tool_name}"
        + (f"-{major_version(version)}" if install_os != "windows" else "")
        + suffix
    )
    installed = None
    if directory is not None:
        path = Path(directory, f"{tool_name}-{major_version(version)}{suffix}")
        installed = str(path) if path.is_file() else None
    try:
        result = subprocess.run(
            [installed or exe_name, "--version"],
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        # not installed, or it can't run: not allowed, or a broken file
        return None
    ver_num = RE_PARSE_VERSION.search(result.stdout)
    if ver_num is None:
        return None  # not a clang tool
    ver_match = cast(bytes, ver_num.groups(0)[0]).decode(encoding="utf-8")
    print(
        f"Found a installed version of {tool_name}:",
        ver_match,
        end=" ",
    )
    exe_path = installed or shutil.which(exe_name)  # find the installed binary
    if exe_path is None:
        print()  # print end-of-line
        return None  # failed to locate the binary
    path = Path(exe_path).resolve()
    print("at", str(path))
    if not version_matches(version, ver_match):
        return None  # not the desired version
    return Found(path, ver_match)


def platform_name() -> str:
    """The platform name used in the static binaries' file names."""
    os_name = "macos" if install_os == "macosx" else install_os
    return f"{os_name}-{install_arch}"


#: A release that holds one LLVM version, such as ``llvm-21.1.0-3``.
RE_VERSION_TAG = re.compile(r"llvm-(\d+)\.[\d.]+(-\d+)?")


def available_versions() -> list[int]:
    """The major versions that can be installed as static binaries."""
    if binary_tag:
        match = RE_VERSION_TAG.fullmatch(binary_tag)
        if match is not None:
            return [int(match[1])]
        return list(range(MIN_VERSION, MAX_VERSION + 1))
    return sorted(int(v) for v in fetch_index(index_url)["versions"])


#: The tools that parse C and C++ code. They need clang's builtin headers, such as
#: ``stddef.h``, which clang looks for in ``<bin>/../lib/clang/<version>/include``.
HEADER_TOOLS = frozenset(
    {"clang-tidy", "clang-query", "clang-include-cleaner", "clang-scan-deps"}
)


class Binary(NamedTuple):
    """Where to download a static binary from, and what it must match."""

    #: The download URL of the binary.
    url: str
    #: The SHA512 checksum of the binary.
    sha512: str
    #: The tag of the release that holds the binary.
    tag: str
    #: The LLVM version of the binary, such as ``21.1.8`` (only the major version
    #: for a release picked with ``CLANG_TOOLS_TAG``).
    version: str
    #: The download URL and SHA512 checksum of the release's clang resource headers,
    #: or `None` if the release has none.
    headers: tuple[str, str] | None


def find_binary(tool: str, version: str) -> Binary:
    """Find where to download a binary and the checksum it must match.

    :param tool: The name of the tool to download.
    :param version: The version of the tool to download.

    :returns: The binary's download URL, checksum and release.
    :raises PyPIFallback: If the binary is not available.
    """
    major = major_version(version)
    if binary_tag:
        if version != major:
            raise PyPIFallback(
                f"{version} can't be checked in a release picked with CLANG_TOOLS_TAG,"
                " which has one binary per major version."
            )
        url = clang_tools_binary_url(tool, major)
        base_url = url.rsplit("/", 1)[0]
        headers_url = f"{base_url}/clang-resource-headers-{major}.tar.gz"
        try:
            headers: tuple[str, str] | None = (
                headers_url,
                get_sha_checksum(headers_url),
            )
        except PyPIFallback:  # older releases have no headers
            headers = None
        return Binary(url, get_sha_checksum(url), binary_tag, major, headers)
    entry = fetch_index(index_url)["versions"].get(major)
    if entry is None:
        raise PyPIFallback(
            f"{major} is not available in static binary builds. "
            f"Available versions: {', '.join(map(str, available_versions()))}."
        )
    full_version = entry.get("version", major)
    if not version_matches(version, full_version):
        for older in entry.get("older_releases", []):  # newest first
            if version_matches(version, older["version"]):
                return find_older_binary(tool, major, older)
        raise PyPIFallback(
            f"The static binaries of LLVM {major} are version {full_version},"
            f" not {version}."
        )
    binary = entry["tools"].get(tool, {}).get(platform_name())
    if binary is None:
        raise PyPIFallback(
            f"{tool} {major} is not available in static binary builds"
            f" for {platform_name()}."
        )
    archive = entry.get("resource_headers")
    headers = None if archive is None else (archive["url"], archive["sha512"])
    return Binary(binary["url"], binary["sha512"], entry["tag"], full_version, headers)


def find_older_binary(tool: str, major: str, release: dict) -> Binary:
    """Find a binary in the release of an earlier patch version.

    The index lists these releases without their files: the files have the same
    names as in the newest release, and the release's ``SHA512SUMS`` has their
    checksums.

    :param tool: The name of the tool to download.
    :param major: The major version of the tool.
    :param release: The entry of ``older_releases`` in the index.

    :returns: The binary's download URL, checksum and release.
    :raises PyPIFallback: If the release has no such binary, or no clang resource
        headers for a tool in `HEADER_TOOLS` (the wheel of that version has them).
    """
    base_url = release["sha512sums_url"].rsplit("/", 1)[0]
    url = f"{base_url}/{tool}-{major}_{platform_name()}{suffix}"
    sha512 = get_sha_checksum(url)
    headers_url = f"{base_url}/clang-resource-headers-{major}.tar.gz"
    try:
        headers: tuple[str, str] | None = (
            headers_url,
            get_sha_checksum(headers_url),
        )
    except PyPIFallback:  # older releases have no headers
        if tool in HEADER_TOOLS:
            raise PyPIFallback(
                f"Release {release['tag']} has no clang resource headers for {tool}."
            ) from None
        headers = None
    return Binary(url, sha512, release["tag"], release["version"], headers)


def clang_tools_binary_url(tool: str, version: str) -> str:
    """The download URL of a binary.

    :param tool: The name of the tool to download.
    :param version: The version of the tool to download.

    :returns: The URL used to download the specified tool.
    """
    if not binary_tag:
        return find_binary(tool, version).url
    base_url = f"{binary_repo}/releases/download/{binary_tag}"
    download_url = f"{base_url}/{tool}-{version}_{platform_name()}{suffix}"
    return download_url.replace(" ", "")


def binary_file_name(tool_name: str, version: str) -> str:
    """The file name of an installed binary, such as ``clang-format-21``.

    :param tool_name: The name of the tool.
    :param version: The version of the tool.

    :returns: The file name, which never points outside the install directory.
    """
    file_name = f"{tool_name}-{version}{suffix}"
    if not RE_FILE_NAME.fullmatch(file_name):
        raise ValueError(f"Invalid tool name or version: {tool_name!r} {version!r}")
    return file_name


def data_dir() -> Path:
    """The directory that keeps the downloaded binaries and headers (resolved).

    Set ``CLANG_TOOLS_DATA_DIR`` to use another directory. Otherwise it is
    ``$XDG_DATA_HOME/clang-tools`` (``~/.local/share/clang-tools``) on Linux,
    ``~/Library/Application Support/clang-tools`` on macOS and
    ``%LOCALAPPDATA%\\clang-tools`` on Windows.
    """
    configured = os.getenv("CLANG_TOOLS_DATA_DIR")
    if configured:
        return Path(os.path.realpath(configured))
    if install_os == "windows":
        base = os.getenv("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
    elif install_os == "macosx":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.getenv("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(os.path.realpath(base), "clang-tools")


def make_dir(path: Path) -> None:
    """Create a directory in the data directory, and its parents."""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SystemExit(
            f"Can't create {path}: {exc.strerror or exc}."
            " Set CLANG_TOOLS_DATA_DIR to a writable directory."
        ) from exc


def download_verified(
    url: str, checksum: str, destination: Path, no_progress_bar: bool
) -> bool:
    """Download a file unless ``destination`` already holds it.

    The file is downloaded next to ``destination`` and only moved there once its
    checksum matches, so ``destination`` is never a partial or corrupted file.

    :param url: The URL to download from.
    :param checksum: The SHA512 checksum that the file must match.
    :param destination: Where to put the file.
    :param no_progress_bar: A flag used to disable the downloads' progress bar.

    :returns: `True` if the file had to be downloaded.
    :raises PyPIFallback: If the file could not be downloaded or is corrupted.
    """
    if (
        destination.is_file()
        and not destination.is_symlink()
        and verify_sha512(checksum, destination.read_bytes())
    ):
        return False
    make_dir(destination.parent)
    print("Downloading", url)
    with tempfile.TemporaryDirectory(dir=destination.parent) as download_dir:
        downloaded = Path(download_dir, destination.name)
        download_file(url, str(downloaded), no_progress_bar)
        if not verify_sha512(checksum, downloaded.read_bytes()):
            raise PyPIFallback(f"File was corrupted during download from {url}")
        downloaded.chmod(0o755)
        os.replace(downloaded, destination)
    return True


def has_headers(prefix: Path, major: str) -> bool:
    """Check if the clang resource headers of a version are in ``prefix``.

    LLVM 15 and older name the directory with the full version (``lib/clang/15.0.2``),
    later versions with the major version only (``lib/clang/16``).
    """
    clang_dir = prefix / "lib" / "clang"
    return clang_dir.is_dir() and any(
        d.name == major or d.name.startswith(f"{major}.") for d in clang_dir.iterdir()
    )


def extract_headers(archive: Path, destination: Path) -> PurePosixPath:
    """Extract the clang resource headers archive.

    Only directories and regular files under ``lib/clang/<version>/`` are accepted,
    so the archive can't write anywhere else.

    :param archive: The ``clang-resource-headers-<major>.tar.gz`` file.
    :param destination: The directory to extract into.

    :returns: The extracted ``lib/clang/<version>`` directory, relative to
        ``destination``.
    :raises PyPIFallback: If the archive has any other entry.
    """
    expected = ("lib", "clang")
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        versions = set()
        for member in members:
            parts = PurePosixPath(member.name).parts
            # plain names only: no "..", and no "\\" or ":" that Windows reads as
            # a separator or a drive
            inside = parts[:2] == expected[: len(parts)] and all(
                RE_ENTRY_NAME.fullmatch(part) and part != ".." for part in parts
            )
            if not inside or not (member.isdir() or len(parts) > 3 and member.isfile()):
                raise PyPIFallback(
                    f"Unexpected entry {member.name!r} in {archive.name}"
                )
            if len(parts) > 2:
                versions.add(parts[2])
        if len(versions) != 1:
            raise PyPIFallback(f"{archive.name} must hold the headers of one version")
        for member in members:
            target = destination.joinpath(*PurePosixPath(member.name).parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(
                    cast(io.BufferedReader, tar.extractfile(member)).read()
                )
    return PurePosixPath(*expected, versions.pop())


def install_headers(
    headers: tuple[str, str], prefix: Path, major: str, no_progress_bar: bool
) -> None:
    """Install the clang resource headers of a version in ``prefix``, once.

    :param headers: The download URL and SHA512 checksum of the headers archive.
    :param prefix: The directory that holds ``bin/`` with the binaries.
    :param major: The major version of the headers.
    :param no_progress_bar: A flag used to disable the downloads' progress bar.

    :raises PyPIFallback: If the headers could not be downloaded or extracted.
    """
    if has_headers(prefix, major):
        return
    url, checksum = headers
    make_dir(prefix)
    with tempfile.TemporaryDirectory(dir=prefix) as work_dir:
        archive = Path(work_dir, "headers.tar.gz")
        download_verified(url, checksum, archive, no_progress_bar)
        extracted = Path(work_dir, "extracted")
        version_dir = extract_headers(archive, extracted)
        final = prefix.joinpath(*version_dir.parts)
        final.parent.mkdir(parents=True, exist_ok=True)
        try:
            # one rename, so the directory is either complete or not there
            Path(extracted, *version_dir.parts).rename(final)
        except OSError:
            if not final.is_dir():
                raise  # pragma: no cover (not a parallel install of the same version)


def no_permission(destination: Path) -> SystemExit:
    """The error for an install directory that can't be written to."""
    return SystemExit(
        f"Don't have permission to install {destination.name} to"
        f" {destination.parent}. Try to run with the appropriate permissions."
    )


def uses_data_dir(directory: str) -> bool:
    """Check if the tools installed in ``directory`` link to `data_dir()`.

    They do when ``CLANG_TOOLS_DATA_DIR`` is set, or when ``directory`` is in the
    home directory. Elsewhere, such as ``/usr/local/bin`` or a Docker image's
    directory, other users may not be able to read the home directory, so the tools
    are copied there instead, with their resource headers in ``<directory>/../lib``.

    :param directory: The install directory (in resolved form).
    """
    if os.getenv("CLANG_TOOLS_DATA_DIR"):
        return True
    home = Path(os.path.realpath(os.path.expanduser("~")))
    return home != Path(home.anchor) and Path(directory).is_relative_to(home)


def link_binary(stored: Path, destination: Path, copy: bool = False) -> None:
    """Make ``destination`` run the binary ``stored``.

    ``destination`` becomes a symbolic link, or a copy where links can't be created
    (Windows without Developer Mode) or ``copy`` is set. clang looks for its
    resource headers in ``../lib/clang`` from the binary it runs. Through a link,
    that is next to ``stored`` on Linux and macOS, but next to the link on Windows
    (LLVM 12 to 17 at least). So for a copy, and on Windows, the headers are also
    copied to ``<destination>/../../lib``.
    """
    copied = False
    try:
        if destination.is_symlink():
            current = not copy and destination.resolve() == stored.resolve()
        else:
            copied = current = destination.is_file() and filecmp.cmp(
                destination, stored
            )
        if not current:
            print("Installing", destination.name, "to", str(destination.parent))
            # made next to `destination` and moved there in one step, which also
            # replaces an older link or copy
            with tempfile.TemporaryDirectory(dir=destination.parent) as work_dir:
                staged = Path(work_dir, destination.name)
                try:
                    if copy:
                        raise OSError("copy instead of linking")
                    staged.symlink_to(stored)
                except OSError:
                    shutil.copy2(stored, staged)
                    copied = True
                os.replace(staged, destination)
        if copied or install_os == "windows":
            copy_headers(
                stored.parent.parent / "lib", destination.parent.parent / "lib"
            )
    except PermissionError as exc:
        raise no_permission(destination) from exc


def copy_headers(source: Path, lib: Path) -> None:
    """Copy each version of the clang resource headers in ``source`` that ``lib``
    doesn't have yet.

    :param source: The ``lib`` directory next to a stored binary's ``bin``.
    :param lib: The ``lib`` directory next to the install directory.
    """
    if not (source / "clang").is_dir():
        return
    for version_dir in (source / "clang").iterdir():
        target = lib / "clang" / version_dir.name
        if target.is_dir():
            continue
        print("Copying the clang resource headers to", str(lib))
        target.parent.mkdir(parents=True, exist_ok=True)
        # copied next to `target` and renamed, so `target` is complete or not there
        with tempfile.TemporaryDirectory(dir=target.parent) as work_dir:
            staged = Path(work_dir, version_dir.name)
            shutil.copytree(version_dir, staged)
            try:
                staged.rename(target)
            except OSError:
                if not target.is_dir():
                    raise  # pragma: no cover (not a parallel install)


def install_tool(
    tool_name: str, version: str, directory: str, no_progress_bar: bool
) -> bool:
    """Install a static binary of a clang tool.

    The binary is kept in `data_dir()`, in a directory per release, next to the clang
    resource headers that tools in `HEADER_TOOLS` need. ``directory`` gets a link to
    it, named like ``clang-tidy-21``. Where `uses_data_dir()` is false, the binary is
    downloaded into ``directory`` instead, and the headers into ``<directory>/../lib``.

    :param tool_name: The name of the clang-tool to install.
    :param version: The version of the tool to install, such as ``21`` or ``21.1.8``.
        The binary must be that version, but it is named by the major version.
    :param directory: The installation directory.
    :param no_progress_bar: A flag used to disable the downloads' progress bar.

    :returns: `True` if the binary had to be downloaded, `False` if it was already
        in the data directory.
    :raises PyPIFallback: If the binary is not available or could not be downloaded.
    """
    major = major_version(version)
    try:
        file_name = binary_file_name(tool_name, major)
    except ValueError as exc:  # no static binary has such a name
        raise PyPIFallback(str(exc)) from exc
    binary = find_binary(tool_name, version)
    if not RE_FILE_NAME.fullmatch(binary.tag):
        raise PyPIFallback(f"Invalid release tag {binary.tag!r}")
    destination = Path(directory, file_name)
    if uses_data_dir(directory):
        prefix = data_dir() / binary.tag
        stored = prefix / "bin" / file_name
    else:  # a copy, with the headers where clang looks for them
        prefix, stored = destination.parent.parent, destination
    try:
        downloaded = download_verified(
            binary.url, binary.sha512, stored, no_progress_bar
        )
    except PermissionError as exc:
        raise no_permission(destination) from exc
    if tool_name in HEADER_TOOLS:
        if binary.headers is None:
            print(
                f"{YELLOW}Release {binary.tag} has no clang resource headers, so"
                f" {tool_name} may report errors like 'stddef.h' file not found."
                f"{RESET_COLOR}",
                file=sys.stderr,
            )
        else:
            try:
                install_headers(binary.headers, prefix, major, no_progress_bar)
            except PermissionError as exc:
                raise SystemExit(
                    "Don't have permission to install the clang resource headers to"
                    f" {prefix / 'lib'}. Try to run with the appropriate permissions."
                ) from exc
    if stored != destination:
        link_binary(stored, destination)
    print(f"Installed {tool_name} {binary.version} as {destination}")
    return downloaded


def default_install_dir() -> str:
    """The install directory used when none is given (in resolved form).

    :returns: ``~/.local/bin`` on Linux, otherwise the directory that holds the
        Python executable (the ``bin`` or ``Scripts`` directory of a virtual
        environment).
    """
    if install_os == "linux":
        return os.path.realpath(os.path.expanduser("~/.local/bin"))
    return os.path.realpath(os.path.dirname(sys.executable))


def install_dir_name(directory: str) -> str:
    """Automate directory choosing if not explicitly specified by user.

    :param directory: The directory that was manually specified in the CLI. If this was
        not specified, then default values are used depending on the operating system.
        If this path exists but is not a directory, a warning is shown and the default
        directory is used instead.

    :returns: The install directory name, with symbolic links resolved. Use only this
        resolved path afterwards, so the files are always changed where the messages
        say.
    """
    if directory:
        resolved = os.path.realpath(directory)
        if os.path.isdir(resolved) or not os.path.exists(resolved):
            return resolved
        print(
            f"{YELLOW}{resolved} is not a directory.",
            f"Using the default directory instead.{RESET_COLOR}",
            file=sys.stderr,
        )
    return default_install_dir()


def create_install_dir(install_dir: str) -> None:
    """Create the install directory if it does not exist yet.

    Missing parent directories (such as ``~/.local``) are only created for the
    default directory. Any other directory must be in an existing directory, so a
    mistyped ``--directory`` value fails instead of creating a tree of directories.

    :param install_dir: The install directory, as returned by `install_dir_name()`.
    """
    path = Path(install_dir)
    try:
        path.mkdir(parents=install_dir == default_install_dir(), exist_ok=True)
    except FileNotFoundError as exc:
        raise SystemExit(
            f"Can't create the install directory {install_dir}"
            f" because {path.parent} does not exist."
        ) from exc
    except OSError as exc:
        raise SystemExit(
            f"Can't create the install directory {install_dir}: {exc.strerror or exc}"
        ) from exc


def is_in_path(directory: str) -> bool:
    """Check if a directory is listed in the ``PATH`` environment variable.

    :param directory: The directory to look for (in resolved form).

    :returns: `True` if an entry of ``PATH`` resolves to ``directory``.
    """
    wanted = os.path.normcase(directory)
    return any(
        os.path.normcase(os.path.realpath(entry)) == wanted
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry
    )


def create_sym_link(
    tool_name: str,
    version: str,
    install_dir: str,
    overwrite: bool = False,
    target: Path | None = None,
) -> bool:
    """Create a symlink to the installed binary that
    doesn't have the version number appended.

    :param tool_name: The name of the clang-tool to symlink.
    :param version: The version of the clang-tool to symlink.
    :param install_dir: The installation directory to create the symlink in. It must
        exist.
    :param overwrite: A flag to indicate if an existing symlink should be overwritten.
    :param target: The target executable's path and name for which to create a symlink
        to. If this argument is not specified (or is `None`), then the target's path and
        name is constructed from the ``tool_name``, ``version``, and ``install_dir``
        parameters.

    :returns: A `bool` describing if the symlink was created.
    """
    link_root_path = Path(install_dir)
    link = link_root_path / (tool_name + suffix)
    if target is None:
        target = link_root_path / f"{tool_name}-{version}{suffix}"
    if os.path.lexists(link):  # also true for a link whose target is gone
        if not link.is_symlink():
            print(
                "File",
                str(link),
                "already exists and it is not a symbolic link. Leaving it as is.",
            )
            return False
        if not overwrite:
            print(
                "Symbolic link",
                str(link),
                "already exists. Use '-f' to overwrite. Leaving it as is.",
            )
            return False
        link.unlink()
        print("Overwriting symbolic link", str(link))
    assert target.exists()
    try:
        link.symlink_to(target)
        print("Symbolic link created", str(link))
        return True
    except OSError as exc:
        print(
            "Encountered an error when trying to create the symbolic link:",
            "; ".join([x for x in exc.args if isinstance(x, str)]),
            sep="\n    ",
        )
        if install_os == "windows":
            print("Enable developer mode to create symbolic links")
        return False


def uninstall_tool(tool_name: str, version: str, directory: str):
    """Remove a specified tool of a given version.

    :param tool_name: The name of the clang tool to uninstall.
    :param version: The version of the clang-tools to remove.
    :param directory: The directory from which to remove the
        installed clang-tools.
    """
    tool_path = Path(directory, binary_file_name(tool_name, major_version(version)))
    if os.path.lexists(tool_path):  # also a link whose target is gone
        print("Removing", tool_path.name, "from", str(tool_path.parent))
        tool_path.unlink()

    # check for a dead symlink
    symlink = Path(directory, f"{tool_name}{suffix}")
    if symlink.is_symlink() and not symlink.exists():
        print("Removing dead symbolic link", str(symlink))
        symlink.unlink()


def uninstall_clang_tools(tools: list[str], version: str, directory: str):
    """Uninstall a clang tool of a given version.

    :param tools: The list of tool names to uninstall.
    :param version: The version of the clang-tools to remove.
    :param directory: The directory from which to remove the
        installed clang-tools.
    """
    install_dir = install_dir_name(directory)
    print(f"Uninstalling version {version} from {install_dir!s}")
    for tool in tools:
        uninstall_tool(tool, version, install_dir)


def is_managed(path: Path, install_dir: str, file_name: str) -> bool:
    """Check if a binary found in ``PATH`` was installed by clang-tools.

    :param path: The resolved path of the binary.
    :param install_dir: The install directory (in resolved form).
    :param file_name: The name clang-tools gives the binary, such as
        ``clang-tidy-21``.

    :returns: `True` if the binary is in the data directory, or is a file named
        ``file_name`` in the install directory (as older versions of clang-tools
        installed them). Another file there, such as a ``clang-format`` that
        ``pip install --user`` put in ``~/.local/bin``, was installed some other way.
    """
    in_install_dir = path.parent == Path(install_dir) and path.name == file_name
    return in_install_dir or path.is_relative_to(data_dir())


def is_wheel(path: Path) -> bool:
    """Check if a binary was installed from a wheel, by `install_wheel()`."""
    data = data_dir()
    return path.is_relative_to(data) and path.relative_to(data).parts[0].startswith(
        "pypi-"
    )


def keep_or_update(
    tool_name: str, version: str, directory: str, no_progress_bar: bool, found: Found
) -> None:
    """Check a tool that clang-tools installed, and its headers, or update it.

    If the static binary can't be checked, such as when offline, the installed tool
    is kept, since it is the version asked for. So is a newer patch release than the
    static binary (a copy of a wheel, outside the home directory).
    """
    try:
        static = find_binary(tool_name, version).version
        if "." in static and version_key(found.version) > version_key(static):
            print(
                f"Keeping the installed {tool_name} {found.version} at {found.path},"
                f" which is newer than the static binary ({static})."
            )
            return
        print(
            f"Checking the {tool_name} that clang-tools installed at {found.path}"
            f" against the static binary ({static})."
        )
        install_tool(tool_name, version, directory, no_progress_bar)
    except PyPIFallback as exc:
        print(
            f"{YELLOW}Keeping the installed {tool_name} at {found.path}"
            f" ({str(exc).rstrip('.')}).{RESET_COLOR}",
            file=sys.stderr,
        )


def reinstall(
    tool_name: str, version: str, directory: str, no_progress_bar: bool, found: Found
) -> None:
    """Install again a tool that clang-tools installed.

    A static binary is checked with `keep_or_update()`, and a wheel is kept. A tool
    found in another directory in ``PATH`` is also linked (or copied) into
    ``directory``.
    """
    if not is_wheel(found.path):
        keep_or_update(tool_name, version, directory, no_progress_bar, found)
    exe = Path(directory, f"{tool_name}-{major_version(version)}{suffix}")
    if not exe.exists():  # found in another directory in PATH
        link_binary(found.path, exe, copy=not uses_data_dir(directory))


def install_clang_tools(
    version: str | None,
    tools: list[str],
    directory: str,
    overwrite: bool,
    no_progress_bar: bool,
) -> None:
    """Install clang tools, each as a static binary or else as a wheel from PyPI.

    :param version: The version of the tools to install, such as ``21`` or
        ``21.1.8``. `None` installs the newest version.
    :param tools: The specify tool(s) to install.
    :param directory: The installation directory.
    :param overwrite: A flag to indicate if the creation of a symlink has
        permission to overwrite an existing symlink.
    :param no_progress_bar: A flag used to disable the downloads' progress bar.
    """
    from .wheel_install import install_wheel

    install_dir = install_dir_name(directory)
    create_install_dir(install_dir)
    if not is_in_path(install_dir):
        print(
            f"{YELLOW}{install_dir}",
            f"directory is not in your environment variable PATH.{RESET_COLOR}",
        )
    for tool_name in tools:
        native_bin = None
        try:
            # the newest static binaries, when no version is given
            wanted = version or str(max(available_versions()))
            found = is_installed(tool_name, wanted, install_dir)
            if found is None:  # (not already installed)
                install_tool(tool_name, wanted, install_dir, no_progress_bar)
            elif is_managed(
                found.path,
                install_dir,
                f"{tool_name}-{major_version(wanted)}{suffix}",
            ):
                reinstall(tool_name, wanted, install_dir, no_progress_bar, found)
            else:  # installed some other way, such as by a package manager
                native_bin = found.path
        except PyPIFallback as exc:
            print(
                f"{YELLOW}No static binary of {tool_name} ({str(exc).rstrip('.')})."
                f" Installing the wheel from PyPI instead.{RESET_COLOR}",
                file=sys.stderr,
            )
            wanted = install_wheel(tool_name, version, install_dir, no_progress_bar)
        create_sym_link(
            tool_name, major_version(wanted), install_dir, overwrite, native_bin
        )
