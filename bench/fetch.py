"""`bench fetch`: download a suite's pinned tasks and convert them (DESIGN §3.3).

A manifest (`tasks/<suite>.yaml`) names every file by dataset revision, size and SHA-256, and every
image by digest. The bench downloads over HTTPS from the dataset hosts only, uses nothing whose
hash differs, and converts what it got with bench/importers/. Everything downloaded is data: a
compressed archive is unpacked by the Docker engine and copied out of a container that never
starts, so nothing from a dataset runs.

A task that is already in local/tasks/ is left alone. Its source files are kept in local/sources/,
so converting again needs no download.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import secrets
import shutil
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from bench import sandbox
from bench.arm import ID_RE
from bench.data import Fields, load_yaml_mapping
from bench.errors import BenchError, FormatError
from bench.importers import nl2repo_pro, roadmapbench, terminal_bench
from bench.paths import REPO_ROOT, check_relative, safe_join
from bench.task import IMAGE_RE, Task, load_task

HOSTS = {
    "huggingface": "https://huggingface.co/datasets/{repo}/resolve/{revision}/{path}",
    "github": "https://raw.githubusercontent.com/{repo}/{revision}/{path}",
}
# Where a download may go, redirects included: Hugging Face serves large files from hf.co.
DOWNLOAD_DOMAINS = ("huggingface.co", "hf.co", "raw.githubusercontent.com")
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
REVISION_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
ASK_ABOVE = 10**9  # ask before downloading more than this many bytes
MAX_BYTES = 50 * 10**9
PULL_TIMEOUT_S = 2 * 3600


@dataclass(frozen=True)
class Pin:
    """One file of a dataset. `path` is relative to the task's directory, or for an archive or an
    image, to the dataset."""

    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Entry:
    """One task of a manifest."""

    suite: str
    id: str
    dataset: str
    url: str  # the dataset's file address, with {path} left to fill in
    licence: str
    directory: str
    tier: str
    split: str
    convert: dict
    files: tuple[Pin, ...]
    archive: Pin | None
    images: tuple[str, ...]  # the references the task needs, pinned by digest
    image_file: Pin | None  # loaded with `docker load`; without one, the image is pulled
    image_size: int

    @property
    def ref(self) -> str:
        return f"{self.suite}/{self.id}"

    @property
    def name(self) -> str:
        return self.directory.rsplit("/", 1)[-1]


# --- The manifest -------------------------------------------------------------------------------


def _match(where: str, rx: re.Pattern, value: str) -> str:
    if not rx.fullmatch(value):
        raise FormatError(f"{where}: bad value {value[:120]!r}")
    return value


def _size(f: Fields) -> int:
    n = f.int("bytes")
    if not 0 <= n <= MAX_BYTES:
        raise FormatError(f"{f.where}.bytes: out of range")
    return n


def _pin(f: Fields) -> Pin:
    path = check_relative(f.str("path"))
    pin = Pin(path, _size(f), _match(f"{f.where}.sha256", SHA256_RE, f.str("sha256")))
    f.done()
    return pin


def _image_ref(where: str, ref: str) -> str:
    if ref == "base" or not IMAGE_RE.fullmatch(ref):
        raise FormatError(f"{where}: an image must be pinned by digest")
    return ref


def _convert_args(f: Fields, dataset: str) -> dict:
    """The converter's settings for a task, as its keyword arguments."""
    args: dict = {
        "grade_timeout_s": f.int("grade_timeout_s"),
        "wall_minutes": f.int("wall_minutes"),
    }
    if dataset == "roadmapbench":
        args["file_timeout_s"] = f.int("file_timeout_s")
        args["package"] = f.str("package", required=False)
    elif dataset == "nl2repo-pro":
        args["plugins"] = f.str_list("plugins")
        args["site_packages"] = check_relative(f.str("site_packages"))
        args["exclude"] = tuple(f.str_list("exclude", required=False))
        args["exclude_reason"] = f.str("exclude_reason", required=False, default="")
        args["usd_equiv"] = f.int("usd_equiv", required=False)
    f.done()
    return args


CONVERTERS: dict[str, Callable[..., Path]] = {
    "terminal-bench": terminal_bench.convert,
    "roadmapbench": roadmapbench.convert,
    "nl2repo-pro": nl2repo_pro.convert,
}


def _list(f: Fields, key: str) -> list[Fields]:
    items = f._get(key, True)
    if not isinstance(items, list) or not items:
        raise FormatError(f"{f.where}.{key}: expected a list")
    return [Fields(f"{f.where}.{key}[{i}]", x) for i, x in enumerate(items)]


def _entry(f: Fields, datasets: dict[str, tuple[str, str]]) -> Entry:
    suite, _, task_id = f.str("task").partition("/")
    for part in (suite, task_id):
        _match(f"{f.where}.task", ID_RE, part)
    dataset = f.str("dataset")
    if dataset not in datasets:
        raise FormatError(f"{f.where}: unknown dataset {dataset!r}")
    url, licence = datasets[dataset]
    archive = _pin(f.sub("archive")) if "archive" in f.doc else None
    files = tuple(_pin(x) for x in _list(f, "files")) if archive is None else ()
    images, image_file, image_size = (), None, 0
    if (img := f.sub("image", required=False)) is not None:
        if "load" in img.doc:
            image_file = _pin(img.sub("load"))
            image_size = image_file.size
            images = tuple(_image_ref(img.where, r) for r in img.str_list("provides"))
        else:
            images = (_image_ref(img.where, img.str("pull")),)
            image_size = _size(img)
        img.done()
    entry = Entry(
        suite, task_id, dataset, url, licence, check_relative(f.str("directory")), f.str("tier"),
        f.str("split"), _convert_args(f.sub("convert"), dataset), files, archive, images,
        image_file, image_size,
    )  # fmt: skip
    f.done()
    return entry


def load_manifest(path: Path) -> list[Entry]:
    f = Fields(str(path), load_yaml_mapping(path))
    datasets = {}
    listed = f.sub("datasets")
    for name in listed.doc:
        if name not in CONVERTERS:
            raise FormatError(f"{path}: no converter for dataset {name!r}")
        d = listed.sub(name)
        host = d.str("host")
        if host not in HOSTS:
            raise FormatError(f"{d.where}.host: must be one of {', '.join(HOSTS)}")
        repo = _match(f"{d.where}.repo", REPO_RE, d.str("repo"))
        revision = _match(f"{d.where}.revision", REVISION_RE, d.str("revision"))
        url = HOSTS[host].format(repo=repo, revision=revision, path="{path}")
        datasets[name] = (url, d.str("licence"))
        d.done()
    entries = [_entry(t, datasets) for t in _list(f, "tasks")]
    f.done()
    if len({e.ref for e in entries}) != len(entries):
        raise FormatError(f"{path}: a task is listed twice")
    return entries


def find_manifest(suite: str) -> Path:
    path = REPO_ROOT / "tasks" / f"{suite}.yaml"
    if not ID_RE.fullmatch(suite) or not path.is_file():
        raise BenchError(f"no suite {suite!r}: there is no manifest tasks/{suite}.yaml")
    return path


# --- Downloading --------------------------------------------------------------------------------


def _check_url(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    if (
        u.scheme != "https"
        or u.netloc != host  # no user name, no port
        or not any(host == d or host.endswith(f".{d}") for d in DOWNLOAD_DOMAINS)
    ):
        raise BenchError(f"refusing to download from {u.scheme}://{u.netloc}")
    return url


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str):
    req = urllib.request.Request(_check_url(url), headers={"User-Agent": "bench-fetch"})  # noqa: S310 - https only
    return urllib.request.build_opener(_Redirects).open(req, timeout=60)


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _have(path: Path, pin: Pin) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and path.stat().st_size == pin.size
        and _sha256(path) == pin.sha256
    )


def download(url: str, pin: Pin, dest: Path) -> None:
    """Put a pinned file at dest. Nothing appears there unless its size and hash match."""
    if _have(dest, pin):
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(f".{dest.name}.{secrets.token_hex(4)}.part")
    h, size = hashlib.sha256(), 0
    try:
        with _open(url) as r, part.open("xb") as f:
            while size <= pin.size and (chunk := r.read(1 << 20)):
                h.update(chunk)
                size += len(chunk)
                f.write(chunk)
        if size != pin.size or h.hexdigest() != pin.sha256:
            raise BenchError(f"{url} doesn't match its pinned size and SHA-256: not used")
        os.replace(part, dest)
    except (
        OSError,
        ValueError,
        http.client.HTTPException,
    ) as e:  # ValueError: a malformed redirect
        raise BenchError(f"cannot download {url}: {e}") from None
    finally:
        part.unlink(missing_ok=True)


def _url(entry: Entry, path: str) -> str:
    return entry.url.replace("{path}", urllib.parse.quote(path))


# --- One task -----------------------------------------------------------------------------------


def _unpack(archive: Path, name: str, dest: Path) -> None:
    """The archive's top directory `name`, as regular files. `docker import` decompresses it (the
    standard library can't read zstd before Python 3.14) into an image that is never run."""
    tag = f"bench-fetch:{secrets.token_hex(8)}"
    sandbox.docker("import", str(archive), tag, timeout=600)
    try:
        roadmapbench._base_tree(tag, dest, name)
    finally:
        sandbox.docker("image", "rm", tag, check=False)


def _sources(entry: Entry, staging: Path) -> Path:
    """The task's source directory in staging, holding the pinned files and nothing else."""
    cache = REPO_ROOT / "local" / "sources" / entry.suite
    src = staging / entry.name
    src.mkdir()
    if entry.archive is not None:
        kept = safe_join(cache, entry.archive.path.rsplit("/", 1)[-1])
        download(_url(entry, entry.archive.path), entry.archive, kept)
        _unpack(kept, entry.name, src)
        return src
    for pin in entry.files:
        kept = safe_join(cache, f"{entry.name}/{pin.path}")
        download(_url(entry, f"{entry.directory}/{pin.path}"), pin, kept)
        target = safe_join(src, pin.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kept, target)
    return src


def _missing_images(entry: Entry) -> list[str]:
    return [r for r in entry.images if sandbox.image_id(r) is None]


def _get_images(entry: Entry, staging: Path) -> None:
    if not _missing_images(entry):
        return
    print(f"  image, {_size_text(entry.image_size)} …", flush=True)
    if entry.image_file is None:
        for ref in entry.images:
            sandbox.docker("pull", "--quiet", ref, timeout=PULL_TIMEOUT_S)
    else:
        archive = staging / "image.tar"
        download(_url(entry, entry.image_file.path), entry.image_file, archive)
        sandbox.docker("load", "--quiet", "--input", str(archive), timeout=1800)
        archive.unlink()
    if missing := _missing_images(entry):
        raise BenchError(f"Docker has no image {missing[0]} after getting it")


def _task_dir(entry: Entry) -> Path:
    return safe_join(REPO_ROOT / "local" / "tasks", entry.ref)


def fetch(entry: Entry) -> Task:
    """Download, convert and check one task, then move it into local/tasks/."""
    dest = _task_dir(entry)
    local = REPO_ROOT / "local"
    local.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fetch-", dir=local) as td:
        staging = Path(td)
        src = _sources(entry, staging)
        _get_images(entry, staging)
        args = dict(entry.convert)
        if entry.dataset == "roadmapbench":
            args["image"] = entry.images[0]
        out = CONVERTERS[entry.dataset](src, suite=entry.suite, dest_root=staging / "tasks", **args)
        task = load_task(out)
        used = {task.image, task.grade.image or task.image} - {"base"}
        got = (task.ref, task.tier, task.split)
        if got != (entry.ref, entry.tier, entry.split) or not used <= set(entry.images):
            raise BenchError(f"{entry.ref}: the converted task isn't the one the manifest lists")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(out, dest)  # refuses a directory that has something in it
        except OSError:
            if dest.exists():
                raise BenchError(f"{entry.ref} was added by something else meanwhile") from None
            raise
    return load_task(dest)


# --- The command --------------------------------------------------------------------------------


def _size_text(n: int) -> str:
    return f"{n / 1e9:.2f} GB" if n >= 10**8 else f"{n / 1e6:.2f} MB"


def _download_size(entry: Entry) -> int:
    """What is still to download for a task. Files already in local/sources/ count too: they are
    small, and only a download would tell whether they are the pinned ones."""
    size = sum(p.size for p in entry.files) + (entry.archive.size if entry.archive else 0)
    return size + (entry.image_size if entry.images and _missing_images(entry) else 0)


def _confirmed(total: int, yes: bool) -> bool:
    if yes or total <= ASK_ABOVE:
        return True
    try:
        return input(f"Download {_size_text(total)}? [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, RuntimeError):  # no input, or no stdin at all
        return False


def run(suite: str, *, only: Sequence[str] = (), yes: bool = False) -> int:
    try:
        return _run(suite, only, yes)
    except KeyboardInterrupt:
        print("\nstopped: the tasks reported ready are complete, and nothing half-done was kept")
        return 130


def _run(suite: str, only: Sequence[str], yes: bool) -> int:
    entries = load_manifest(find_manifest(suite))
    if unknown := sorted(set(only) - {e.ref for e in entries}):
        raise BenchError(
            f"{unknown[0]} is not in {suite}, which has: {', '.join(e.ref for e in entries)}"
        )
    wanted = [e for e in entries if not only or e.ref in only]
    todo = []
    for e in wanted:
        if _task_dir(e).exists():
            print(f"{e.ref}: already in local/tasks/ (delete it there to convert it again)")
        else:
            todo.append(e)
    if not todo:
        return 0
    if any(e.images or e.archive for e in todo):
        sandbox.require_engine()
    loads = [e.ref for e in todo if e.image_file and _missing_images(e)]
    if loads and not sandbox.keeps_loaded_digests():
        raise BenchError(
            f"{' and '.join(loads)} need Docker's containerd image store, which this engine "
            "doesn't use: turn it on in Docker's settings, or choose other tasks with --task"
        )
    total = 0
    for e in todo:
        size = _download_size(e)
        total += size
        print(f"{e.ref}: tier {e.tier}, {_size_text(size)}, from {e.dataset}, licence {e.licence}")
    print(f"to download: {_size_text(total)} (images take several times their size once unpacked)")
    if not _confirmed(total, yes):
        print("nothing downloaded (--yes skips the question)")
        return 1
    failed = 0
    for e in todo:
        print(f"{e.ref} …", flush=True)
        try:
            task = fetch(e)
        except (BenchError, OSError) as err:
            print(f"  failed: {err}")
            failed += 1
            continue
        print(f"  ready: {len(task.grade.fail_to_pass)} graded tests")
    print(f"{len(todo) - failed} of {len(todo)} task(s) fetched")
    return 1 if failed else 0
