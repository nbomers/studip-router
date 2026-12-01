"""Steps after downloading: extracting ZIP archives, unlocking and merging PDFs."""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from .fsutil import (
    ReplaceRefused,
    atomic_writer,
    fsync_dir,
    is_ignored,
    local_stat,
    nfc,
    rename_no_replace,
    sanitize_filename,
    sha256_file,
    split_ext,
)

MAX_UNZIPPED_BYTES = 1024**3  # 1 GiB extracted per archive
MAX_MEMBERS = 20_000
MAX_RATIO = 200  # extracted/compressed per member; zip bombs reach 1000:1 and more
MAX_DEPTH = 32  # folder levels inside an archive; course material needs a handful


class PostprocessError(Exception):
    pass


# -- unzip ------------------------------------------------------------------------


def unzip_target(zip_path: Path) -> Path:
    return zip_path.with_name(split_ext(zip_path.name)[0])


def extracted_instead(zip_path: Path) -> bool:
    """True if an archive was extracted and then removed: its folder stands in for it."""
    return (
        zip_path.suffix.lower() == ".zip"
        and not zip_path.exists()
        and unzip_target(zip_path).is_dir()
    )


def extract_zip(zip_path: Path) -> Path | None:
    """Extract next to the archive into a folder named like it.

    Returns the folder, or None if it already exists (never merges into or
    overwrites existing content). Extraction happens in a temporary folder that
    is renamed at the end, so an interrupted run leaves nothing half-extracted.
    """
    target = unzip_target(zip_path)
    if target.exists():
        return None
    # A fresh, uniquely named folder: nothing that already exists is ever removed.
    tmp = Path(tempfile.mkdtemp(prefix=f".{target.name[:40]}.", suffix=".unzip", dir=target.parent))
    try:
        with zipfile.ZipFile(zip_path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_MEMBERS:  # folders count too: they cost a mkdir each
                raise PostprocessError(f"{zip_path.name}: too many entries ({len(entries)})")
            if any(member_name(e).replace("\\", "/").count("/") > MAX_DEPTH for e in entries):
                raise PostprocessError(f"{zip_path.name}: folders nested too deeply")
            for entry in entries:
                _safe_member_path(member_name(entry))
            members = [m for m in entries if not m.is_dir() and not member_name(m).endswith("\\")]
            if sum(m.file_size for m in members) > MAX_UNZIPPED_BYTES:
                raise PostprocessError(f"{zip_path.name}: archive too large when extracted")
            for member in members:
                if member.file_size > 1 << 20 and member.file_size > MAX_RATIO * max(
                    member.compress_size, 1
                ):
                    raise PostprocessError(
                        f"{zip_path.name}: suspicious compression ratio (zip bomb?)"
                    )
            written: set[str] = set()
            for member in members:
                rel = _safe_member_path(member_name(member))
                if rel is None:
                    continue
                dest = tmp.joinpath(*rel.parts)
                key = nfc(str(dest)).casefold()
                if key in written:  # "A.txt" and "a.txt": keep both
                    stem, ext = split_ext(dest.name)
                    n = 2
                    while (k := nfc(str(dest.with_name(f"{stem}_{n}{ext}"))).casefold()) in written:
                        n += 1
                    dest, key = dest.with_name(f"{stem}_{n}{ext}"), k
                written.add(key)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
        if target.exists():  # appeared meanwhile: never merge into it
            raise PostprocessError(f"{target.name} appeared while extracting")
        rename_no_replace(tmp, target)
        fsync_dir(target.parent)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return target


def member_name(info: zipfile.ZipInfo) -> str:
    """Archive member name; repairs UTF-8 names stored without the UTF-8 flag.

    Python decodes unflagged names as cp437, which garbles UTF-8 names written
    by some tools ("Übung" becomes "├£bung").
    """
    name = info.filename
    if not info.flag_bits & 0x800:
        try:
            return name.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name


def _safe_member_path(name: str) -> PurePosixPath | None:
    """Reject absolute paths, drive letters and '..' (zip slip); drop macOS metadata.

    Every path component is made a safe file name (control characters, ":" ...).
    """
    path = PurePosixPath(nfc(name.replace("\\", "/")))
    if (
        path.is_absolute()
        or ".." in path.parts
        or not path.parts
        or re.match(r"^[A-Za-z]:", path.parts[0])
    ):
        raise PostprocessError(f"unsafe path in archive: {name!r}")
    if path.parts[0] == "__MACOSX" or is_ignored(path.name):
        return None
    parts = [p for p in path.parts if p not in ("", ".")]
    if not parts:
        return None
    return PurePosixPath(*(sanitize_filename(p) for p in parts))


# -- unlock PDFs ------------------------------------------------------------------


class Unlock(StrEnum):
    DECRYPTED = "decrypted"
    NOT_PDF = "not a PDF"
    NOT_ENCRYPTED = "not encrypted"
    OPENS_WITHOUT_PASSWORD = "opens without a password"  # only print/copy restrictions
    WRONG_PASSWORD = "the course PDF password does not fit"


def is_pdf(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"%PDF-" in fh.read(1024)
    except OSError:
        return False


def unlock_pdf(path: Path, password: str) -> Unlock:
    """Remove the open password from ``path`` in place, if ``password`` fits.

    Everything else is left untouched byte for byte: other files, PDFs without
    encryption, PDFs that open without a password (permission flags only) and
    PDFs that need a different password.
    """
    if not is_pdf(path):
        return Unlock.NOT_PDF
    from pypdf import PasswordType, PdfReader, PdfWriter  # lazily: only for this feature
    from pypdf.errors import DependencyError, PyPdfError

    try:
        data = path.read_bytes()
        original = hashlib.sha256(data).hexdigest()
        reader = PdfReader(io.BytesIO(data))
        if not reader.is_encrypted:
            return Unlock.NOT_ENCRYPTED
        if reader.decrypt("") != PasswordType.NOT_DECRYPTED:
            return Unlock.OPENS_WITHOUT_PASSWORD
        if reader.decrypt(password) == PasswordType.NOT_DECRYPTED:
            return Unlock.WRONG_PASSWORD
        buffer = io.BytesIO()  # pypdf needs a seekable stream
        PdfWriter(clone_from=reader).write(buffer)

        def still_original(p: Path) -> bool:
            st = local_stat(p)
            return bool(st and not st.dataless and sha256_file(p) == original)

        with atomic_writer(path, may_replace=still_original) as (fh, _):
            fh.write(buffer.getvalue())
    except ReplaceRefused as exc:
        raise PostprocessError(f"{path.name}: changed while unlocking, kept as it is") from exc
    except (PyPdfError, DependencyError, ValueError, KeyError) as exc:  # broken PDF, no AES
        raise PostprocessError(f"{path.name}: could not unlock: {exc}") from exc
    except (
        MemoryError,
        RecursionError,
        ArithmeticError,
        LookupError,
        TypeError,
        AttributeError,
        AssertionError,
        OSError,
    ) as exc:  # malformed PDFs hit pypdf bugs
        raise PostprocessError(
            f"{path.name}: could not unlock ({type(exc).__name__}), kept as downloaded"
        ) from exc
    return Unlock.DECRYPTED


# -- merge slides ------------------------------------------------------------------

_VERSION = re.compile(r"_v(\d+)$")


@dataclass(frozen=True)
class MergeResult:
    output: Path
    inputs: list[Path]
    written: bool
    reason: str = ""


def _natural_key(name: str) -> list[object]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", nfc(name).casefold())]


def merge_inputs(source: Path, output_name: str) -> list[Path]:
    """PDFs in ``source``, natural order, only the newest ``_vN`` of each."""
    newest: dict[str, tuple[int, Path]] = {}
    entries = (
        sorted(source.iterdir(), key=lambda p: nfc(p.name).casefold()) if source.is_dir() else []
    )
    for raw in entries:
        name = raw.name
        if name.startswith(".") and name.endswith(".icloud") and len(name) > 8:
            entry = source / name[1:-7]
        else:
            if not raw.is_file() or is_ignored(name):
                continue
            entry = raw
        if entry.suffix.lower() != ".pdf":
            continue
        if nfc(entry.name).casefold() == nfc(output_name).casefold():
            continue
        stem = split_ext(entry.name)[0]
        m = _VERSION.search(stem)
        base, version = (stem[: m.start()], int(m.group(1))) if m else (stem, 1)
        key = nfc(base).casefold()
        if key not in newest or newest[key][0] < version:
            newest[key] = (version, entry)
    return sorted((p for _, p in newest.values()), key=lambda p: _natural_key(p.name))


def inputs_fingerprint(inputs: list[Path]) -> str:
    digest = hashlib.sha256()
    for p in inputs:
        try:
            st = p.stat()
            size, mtime = st.st_size, int(st.st_mtime)
        except OSError:
            placeholder = p.parent / f".{p.name}.icloud"
            try:
                pst = placeholder.stat()
                size, mtime = -1, int(pst.st_mtime)
            except OSError:
                size, mtime = -1, 0
        digest.update(f"{nfc(p.name)}\0{size}\0{mtime}\n".encode())
    return digest.hexdigest()


def merge_pdfs(
    source: Path,
    output: Path,
    *,
    previous_sha: str | None,
    previous_fingerprint: str | None,
    allow_icloud_download: bool = False,
) -> tuple[MergeResult, str | None, str | None]:
    """Merge PDFs; returns (result, new output sha, new inputs fingerprint).

    Never overwrites an output file that was changed by someone else (its hash
    differs from what we wrote last time) or a file we did not create.
    """
    from pypdf import PdfWriter  # imported lazily: only needed for this feature

    inputs = merge_inputs(source, output.name)
    if not inputs:
        return MergeResult(output, [], False, "no PDFs found"), previous_sha, previous_fingerprint
    fingerprint = inputs_fingerprint(inputs)
    if fingerprint == previous_fingerprint and output.exists():
        return MergeResult(output, inputs, False, "up to date"), previous_sha, fingerprint
    output_stat = local_stat(output)
    existed = output_stat is not None
    if output_stat is not None:
        if output_stat.dataless:
            return (
                MergeResult(output, inputs, False, "output only in iCloud; not overwriting"),
                previous_sha,
                previous_fingerprint,
            )
        if previous_sha is None:
            return (
                MergeResult(
                    output, inputs, False, "output exists but was not created by studip-router"
                ),
                previous_sha,
                previous_fingerprint,
            )
        if sha256_file(output) != previous_sha:
            return (
                MergeResult(output, inputs, False, "output was modified, not overwriting"),
                previous_sha,
                previous_fingerprint,
            )
    evicted = [p for p in inputs if (st := local_stat(p)) and st.dataless]
    if evicted and not allow_icloud_download:
        return (
            MergeResult(
                output,
                inputs,
                False,
                f"{len(evicted)} PDF(s) only in iCloud; use --force to download",
            ),
            previous_sha,
            previous_fingerprint,
        )

    writer = PdfWriter()
    for pdf in inputs:
        writer.append(str(pdf), outline_item=split_ext(pdf.name)[0])
    buffer = io.BytesIO()
    writer.write(buffer)

    def still_ours(path: Path) -> bool:
        # Merging takes a while: the output may have been edited or saved meanwhile.
        st = local_stat(path)
        return bool(st and not st.dataless and sha256_file(path) == previous_sha)

    def commit(_sha: str) -> bool:
        if not existed and local_stat(output) is not None:
            raise ReplaceRefused(f"{output.name} appeared while merging; not overwriting")
        return True

    try:
        with atomic_writer(output, commit, may_replace=still_ours if existed else None) as (
            fh,
            digest,
        ):
            fh.write(buffer.getvalue())
    except FileExistsError:  # also ReplaceRefused: changed, or a new output appeared
        reason = "output changed while merging, not overwriting"
        return MergeResult(output, inputs, False, reason), previous_sha, previous_fingerprint
    return MergeResult(output, inputs, True), digest(), fingerprint
