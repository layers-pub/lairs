"""Console entry point for lairs.

Exposes the ``lairs`` command for vendoring lexicons, regenerating models,
pulling and materializing corpora, publishing, and inspecting records. The
interface is built on the standard-library :mod:`argparse`, so it adds no
command-line dependency; each subcommand dispatches to the finished component
calls (codegen, the authoring publish/pull workflow, the store materializer, and
the corpus loader).

Subcommands
-----------
vendor
    Refresh the vendored ``pub/layers`` lexicon tree from a local Layers
    checkout and rewrite ``MANIFEST.toml`` provenance.
gen
    Regenerate the committed record models from the vendored lexicons; ``gen
    --check`` is the drift gate and exits non-zero when the committed modules are
    stale.
pull
    Ingest an account's Layers records from a PDS into a local Repository.
pull-dataset
    Pull every account a corpus depends on into one pinned local snapshot;
    resumable, and optionally including the annotation accounts.
verify-pin
    Check a pulled dataset against its pin offline, or against the PDS.
materialize
    Build the Arrow/Parquet views of a corpus loaded from a PDS.
publish
    Plan and (with explicit confirmation) apply the minimal write set that makes
    a PDS match a local Repository revision; a dry-run plan is the default.
inspect
    Print a per-record-type summary of a corpus loaded from a PDS.
datasets
    Resolve a handle or DID and list its datasets, one row per corpus.
collections
    Resolve a handle or DID and list its catalogue collections, one row each.
collection
    Load a catalogue collection from a PDS and print its children and produces.
rollup
    Query the appview for the totals and facets over a collection's subtree.
sessions
    Load acquisition sessions from a PDS and print their participant/media counts.
toc
    Resolve a handle or DID and print its repository collection inventory.
search
    Fan out over a seed of handles or DIDs and list matching datasets.
index
    Build, refresh, search, and diff a local dataset index.
login
    Authenticate to a PDS with an app password and save the session.
logout
    Forget the saved session.
whoami
    Print the saved session's identity.
"""

# ruff: noqa: T201  (a console entry point's job is to print to stdout)

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from lairs import data, discovery
from lairs._aturi import nsid_of as _nsid_of
from lairs._codegen import pipeline
from lairs._codegen.manifest import Manifest, load_manifest
from lairs.atproto import auth
from lairs.atproto.identity import IdentityError
from lairs.atproto.pds import PdsClient
from lairs.author import publish as publish_ops
from lairs.data import snapshot
from lairs.discovery import accelerator
from lairs.store.repository import Repository
from lairs.tui import run_tui

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from lairs._types import JsonValue
    from lairs.author.publish import PublishPlan
    from lairs.data.acquisition import Acquisition
    from lairs.data.collection import Collection
    from lairs.data.judgment import JudgmentStudy
    from lairs.discovery import (
        CardDiff,
        CollectionHit,
        CrawlReport,
        Rollup,
        SearchHit,
        SearchQuery,
    )
    from lairs.discovery.models import (
        CollectionFilter,
        CollectionSummary,
        DatasetFilter,
        DatasetSummary,
        RepoTableOfContents,
    )

__all__ = ["main"]

# the per-request timeout of a dataset pull, which outlasts a loaded PDS.
_PULL_TIMEOUT_SECONDS = 60.0

# the most AT-URIs printed per mismatch kind by ``verify-pin``.
_MAX_LISTED_URIS = 20

# the package-relative location of the vendored lexicons and generated models.
_PACKAGE_ROOT = Path(__file__).resolve().parent
_LEXICON_ROOT = _PACKAGE_ROOT / "lexicons"
_GENERATED_ROOT = _PACKAGE_ROOT / "records" / "_generated"
_MANIFEST_NAME = "MANIFEST.toml"


def main(argv: Sequence[str] | None = None) -> int:
    """Run the lairs command-line interface.

    Parameters
    ----------
    argv : collections.abc.Sequence of str or None, optional
        The argument vector, excluding the program name; defaults to the
        process arguments.

    Returns
    -------
    int
        The process exit code: ``0`` on success, non-zero on failure or on a
        drift-gate mismatch.
    """
    parser = _build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    return handler(args)


def _add_sources(subparsers: _Subparsers) -> None:
    """Register the ``sources`` subcommand group."""
    sources = subparsers.add_parser(
        "sources",
        help="list the configured dataset sources",
        description=(
            "List the PDS and relay sources lairs crawls for datasets, merging "
            "the built-in defaults with the user's sources.toml."
        ),
    )
    sources_sub = sources.add_subparsers(
        dest="sources_command",
        metavar="sources_command",
    )
    list_cmd = sources_sub.add_parser("list", help="list configured sources")
    list_cmd.add_argument("--json", action="store_true", help="emit JSON")
    list_cmd.set_defaults(handler=_run_sources_list)


def _run_sources_list(args: argparse.Namespace) -> int:
    """Handle ``lairs sources list``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` always.
    """
    sources = discovery.load_sources()
    if args.json:
        payload = [json.loads(source.model_dump_json()) for source in sources]
        print(json.dumps(payload, indent=2))
        return 0
    for source in sources:
        origin = "default" if source.builtin else "user"
        state = "" if source.enabled else " (disabled)"
        print(f"{source.name}\t{source.endpoint}\t[{source.kind}, {origin}]{state}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser with every subcommand.

    Returns
    -------
    argparse.ArgumentParser
        The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog="lairs",
        description="Vendor lexicons, generate models, and work with Layers corpora.",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="command")
    _add_vendor(subparsers)
    _add_gen(subparsers)
    _add_pull(subparsers)
    _add_pull_dataset(subparsers)
    _add_verify_pin(subparsers)
    _add_materialize(subparsers)
    _add_publish(subparsers)
    _add_inspect(subparsers)
    _add_judgments(subparsers)
    _add_datasets(subparsers)
    _add_collections(subparsers)
    _add_collection(subparsers)
    _add_rollup(subparsers)
    _add_sessions(subparsers)
    _add_toc(subparsers)
    _add_search(subparsers)
    _add_index(subparsers)
    _add_sources(subparsers)
    _add_tui(subparsers)
    _add_login(subparsers)
    _add_logout(subparsers)
    _add_whoami(subparsers)
    return parser


# argparse's subparsers action is typed only loosely upstream; the helper alias
# keeps the per-command builders readable without naming a private argparse type.
type _Subparsers = argparse._SubParsersAction[argparse.ArgumentParser]  # noqa: SLF001


def _add_vendor(subparsers: _Subparsers) -> None:
    """Register the ``vendor`` subcommand."""
    sub = subparsers.add_parser(
        "vendor",
        help="refresh the vendored lexicon tree from a Layers checkout",
        description=(
            "Copy a 'lexicons/pub/layers' tree from a local Layers checkout into "
            "lairs/lexicons and rewrite MANIFEST.toml. Fetching by a git ref or "
            "tag is a thin wrapper over this same copy-and-manifest step: check "
            "out the ref first, then point --from at its lexicons/pub/layers."
        ),
    )
    sub.add_argument(
        "--from",
        dest="source",
        required=True,
        type=Path,
        help="path to a Layers 'lexicons/pub/layers' tree to vendor from",
    )
    sub.add_argument(
        "--layers-version",
        default=None,
        help="upstream Layers release version to record (default: keep existing)",
    )
    sub.add_argument(
        "--layers-git-sha",
        default=None,
        help="upstream Layers git revision to record (default: keep existing)",
    )
    sub.add_argument(
        "--vendored-at",
        default=None,
        help="ISO date to record as vendored_at (default: keep existing)",
    )
    sub.set_defaults(handler=_run_vendor)


def _add_gen(subparsers: _Subparsers) -> None:
    """Register the ``gen`` subcommand."""
    sub = subparsers.add_parser(
        "gen",
        help="regenerate record models from the vendored lexicons",
        description=(
            "Generate the committed record models from the vendored lexicons. "
            "With --check, compare the committed modules against a fresh "
            "generation and exit non-zero when they are stale (the CI drift gate)."
        ),
    )
    sub.add_argument(
        "--check",
        action="store_true",
        help="check committed modules for drift instead of writing them",
    )
    sub.set_defaults(handler=_run_gen)


def _add_pull(subparsers: _Subparsers) -> None:
    """Register the ``pull`` subcommand."""
    sub = subparsers.add_parser(
        "pull",
        help="ingest an account's Layers records into a local Repository",
        description=(
            "Read every Layers collection of an account from its PDS and stage "
            "the records into a local Repository for a git-like round trip."
        ),
    )
    sub.add_argument("did", help="the account DID to pull from")
    sub.add_argument(
        "--endpoint",
        required=True,
        help="the base URL of the account's PDS",
    )
    sub.add_argument(
        "--into",
        required=True,
        type=Path,
        help="the local Repository directory to populate",
    )
    sub.add_argument(
        "--message",
        default="pull layers records",
        help="commit message for the pulled snapshot",
    )
    sub.set_defaults(handler=_run_pull)


def _add_pull_dataset(subparsers: _Subparsers) -> None:
    """Register the ``pull-dataset`` subcommand."""
    sub = subparsers.add_parser(
        "pull-dataset",
        help="pull and pin every account a corpus depends on",
        description=(
            "Resolve the accounts a corpus depends on, pull each into one local "
            "Repository as a resumable operation, and write a pin (the corpus "
            "URI, every record CID, each account's signed commit, and a content "
            "hash) that `lairs verify-pin` checks offline. Run the same command "
            "again to resume an interrupted pull or to pick up upstream changes."
        ),
    )
    sub.add_argument("uri", help="the corpus AT-URI to pull")
    sub.add_argument(
        "--into",
        required=True,
        type=Path,
        help="the local Repository directory to create or extend",
    )
    sub.add_argument(
        "--endpoint",
        default=None,
        help="the base URL of the PDS (default: the default configured source)",
    )
    sub.add_argument(
        "--with-annotations",
        dest="with_annotations",
        action="store_true",
        help=(
            "also pull the dataset's other record-type accounts "
            "(segmentation, annotation, alignment, and the rest)"
        ),
    )
    sub.add_argument(
        "--with-references",
        dest="with_references",
        action="store_true",
        help="also pull every account a pulled record cites (ontologies, eprints)",
    )
    sub.add_argument(
        "--refresh",
        action="store_true",
        help="re-fetch accounts even when their pinned commit is still current",
    )
    sub.add_argument(
        "--tag",
        default=None,
        help="tag the completed snapshot with this name",
    )
    sub.set_defaults(handler=_run_pull_dataset)


def _add_verify_pin(subparsers: _Subparsers) -> None:
    """Register the ``verify-pin`` subcommand."""
    sub = subparsers.add_parser(
        "verify-pin",
        help="check a pulled dataset against its pin",
        description=(
            "Recompute the CID of every record in a pulled dataset from its "
            "stored value and compare the result with the pin. This needs no "
            "network access. With --remote, also report which pinned accounts "
            "have moved on the PDS since the pull."
        ),
    )
    sub.add_argument(
        "path",
        type=Path,
        help="the pulled dataset directory",
    )
    sub.add_argument(
        "--pin",
        type=Path,
        default=None,
        help="a pin manifest to check against (default: the one in the directory)",
    )
    sub.add_argument(
        "--remote",
        action="store_true",
        help="also compare each pinned account with its current upstream commit",
    )
    sub.add_argument(
        "--endpoint",
        default=None,
        help="the PDS base URL for --remote (default: the one the pin records)",
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of text",
    )
    sub.set_defaults(handler=_run_verify_pin)


def _add_materialize(subparsers: _Subparsers) -> None:
    """Register the ``materialize`` subcommand."""
    sub = subparsers.add_parser(
        "materialize",
        help="build Arrow/Parquet views of a corpus",
        description=(
            "Load a corpus from a PDS and write its normalized Arrow/Parquet "
            "views (expressions, annotations) to an output directory."
        ),
    )
    sub.add_argument("uri", help="the corpus AT-URI to materialize")
    sub.add_argument(
        "--endpoint",
        required=True,
        help="the base URL of the PDS to load from",
    )
    sub.add_argument(
        "--out",
        required=True,
        type=Path,
        help="the output directory for the Parquet views",
    )
    sub.add_argument(
        "--follow-refs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "follow AT-URI references across accounts to pull in the corpus's "
            "component records (default: enabled; --no-follow-refs reads only "
            "the corpus's own account)"
        ),
    )
    sub.set_defaults(handler=_run_materialize)


def _add_publish(subparsers: _Subparsers) -> None:
    """Register the ``publish`` subcommand."""
    sub = subparsers.add_parser(
        "publish",
        help="plan or apply writes to make a PDS match a local revision",
        description=(
            "Diff a local Repository revision against a PDS and emit the minimal "
            "applyWrites plan. Publishing is a dry run by default; pass --yes to "
            "actually write to the PDS."
        ),
    )
    sub.add_argument(
        "--repo",
        required=True,
        type=Path,
        help="the local Repository directory holding the revision",
    )
    sub.add_argument(
        "--revision",
        default="HEAD",
        help="the revision (commit or tag) to publish (default: HEAD)",
    )
    sub.add_argument(
        "--to",
        default=None,
        help="the target repository DID (defaults to the logged-in account)",
    )
    sub.add_argument(
        "--endpoint",
        default=None,
        help="the base URL of the target PDS (defaults to the logged-in PDS)",
    )
    sub.add_argument(
        "--yes",
        action="store_true",
        help="actually apply the writes instead of only showing the plan",
    )
    sub.set_defaults(handler=_run_publish)


def _add_inspect(subparsers: _Subparsers) -> None:
    """Register the ``inspect`` subcommand."""
    sub = subparsers.add_parser(
        "inspect",
        help="summarize a corpus loaded from a PDS",
        description=(
            "Load a corpus from a PDS and print a per-record-type count summary."
        ),
    )
    sub.add_argument("uri", help="the corpus AT-URI to inspect")
    sub.add_argument(
        "--endpoint",
        required=True,
        help="the base URL of the PDS to load from",
    )
    sub.add_argument(
        "--follow-refs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "follow AT-URI references across accounts (default: enabled; "
            "--no-follow-refs reads only the corpus's own account)"
        ),
    )
    sub.set_defaults(handler=_run_inspect)


def _add_judgments(subparsers: _Subparsers) -> None:
    """Register the ``judgments`` subcommand."""
    sub = subparsers.add_parser(
        "judgments",
        help="explore a judgment study loaded from a PDS",
        description=(
            "Load a judgment study from a PDS and show its response scale, its "
            "items with their response distributions, and its participants."
        ),
    )
    sub.add_argument("uri", help="the experiment-definition or study AT-URI")
    sub.add_argument(
        "--endpoint",
        required=True,
        help="the base URL of the PDS to load from",
    )
    sub.add_argument(
        "--out",
        type=Path,
        default=None,
        help=(
            "materialize the study to Parquet views (judgments, items, "
            "participants) in this directory instead of printing"
        ),
    )
    sub.add_argument(
        "--limit",
        type=int,
        default=None,
        help="show at most this many items and participants",
    )
    sub.add_argument(
        "--follow-refs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "follow AT-URI references across accounts (default: enabled; "
            "--no-follow-refs reads only the study's own account and leaves item "
            "text unresolved)"
        ),
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of tables",
    )
    sub.set_defaults(handler=_run_judgments)


def _run_vendor(args: argparse.Namespace) -> int:
    """Handle ``lairs vendor``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` when the source tree is missing.
    """
    source: Path = args.source
    if not source.is_dir():
        print(f"error: source tree not found: {source}", file=sys.stderr)
        return 1
    manifest = _vendor_tree(
        source,
        layers_version=args.layers_version,
        layers_git_sha=args.layers_git_sha,
        vendored_at=args.vendored_at,
    )
    print(f"vendored {manifest.lexicon_files} lexicon files into {_LEXICON_ROOT}")
    print(f"lexicon_tree_hash = {manifest.lexicon_tree_hash}")
    print("run 'lairs gen' to regenerate the record models from the vendored tree")
    return 0


def _vendor_tree(
    source: Path,
    *,
    layers_version: str | None,
    layers_git_sha: str | None,
    vendored_at: str | None,
) -> Manifest:
    """Copy a Layers lexicon tree into the package and rewrite the manifest.

    The copied tree replaces ``lairs/lexicons/pub/layers``. The manifest hash is
    recomputed from the new tree content; when that content is byte-identical to
    the tree already vendored, the existing hash and vendoring date are kept so a
    no-op re-vendor does not invalidate the committed generated models.

    Parameters
    ----------
    source : pathlib.Path
        The ``lexicons/pub/layers`` tree to vendor from.
    layers_version : str or None
        The Layers release version to record, or ``None`` to keep the existing.
    layers_git_sha : str or None
        The Layers git revision to record, or ``None`` to keep the existing.
    vendored_at : str or None
        The ISO date to record, or ``None`` to keep the existing.

    Returns
    -------
    lairs._codegen.manifest.Manifest
        The rewritten manifest model.
    """
    existing = _load_existing_manifest()
    target = _LEXICON_ROOT / "pub" / "layers"
    before = _tree_hash(target) if target.exists() else ""
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    after = _tree_hash(target)
    unchanged = after == before
    manifest = Manifest(
        layers_git_sha=layers_git_sha
        if layers_git_sha is not None
        else existing.layers_git_sha,
        layers_version=layers_version
        if layers_version is not None
        else existing.layers_version,
        vendored_at=vendored_at if vendored_at is not None else existing.vendored_at,
        lexicon_tree_hash=existing.lexicon_tree_hash if unchanged else after,
        lexicon_files=_count_lexicon_files(),
        record_types=_count_record_types(),
    )
    _write_manifest(manifest)
    return manifest


def _load_existing_manifest() -> Manifest:
    """Return the current manifest, or an empty default when absent.

    Returns
    -------
    lairs._codegen.manifest.Manifest
        The existing manifest model, or one with empty provenance.
    """
    path = _LEXICON_ROOT / _MANIFEST_NAME
    if path.exists():
        return load_manifest(path)
    return Manifest(
        layers_git_sha="",
        layers_version="",
        vendored_at="",
        lexicon_tree_hash="",
    )


def _tree_hash(root: Path) -> str:
    """Return a deterministic content hash of a lexicon tree.

    The hash is the SHA-256 over the sorted ``"<posix-relpath>:<file-sha256>"``
    lines of every ``*.json`` file under the tree, so it depends only on file
    paths and contents and is stable across machines.

    Parameters
    ----------
    root : pathlib.Path
        The tree root to hash (the directory holding the lexicon JSON files).

    Returns
    -------
    str
        The hex SHA-256 of the tree.
    """
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.json"), key=str):
        relative = path.relative_to(root).as_posix()
        file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"{relative}:{file_digest}\n".encode())
    return digest.hexdigest()


def _count_lexicon_files() -> int:
    """Return the number of vendored lexicon JSON files.

    Returns
    -------
    int
        The count of ``*.json`` files under the vendored ``pub`` tree.
    """
    pub = _LEXICON_ROOT / "pub"
    if not pub.exists():
        return 0
    return sum(1 for _ in pub.rglob("*.json"))


def _count_record_types() -> int:
    """Return the number of record definitions across the vendored tree.

    A lexicon document defines a record when one of its ``defs`` entries has the
    ``record`` type; the count mirrors the manifest's ``record_types`` field.

    Returns
    -------
    int
        The number of record-typed definitions across the vendored lexicons.
    """
    pub = _LEXICON_ROOT / "pub"
    if not pub.exists():
        return 0
    count = 0
    for path in pub.rglob("*.json"):
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            continue
        defs = loaded.get("defs")
        if not isinstance(defs, dict):
            continue
        for definition in defs.values():
            if isinstance(definition, dict) and definition.get("type") == "record":
                count += 1
    return count


def _write_manifest(manifest: Manifest) -> None:
    """Serialise a manifest model back to the vendoring TOML form.

    Parameters
    ----------
    manifest : lairs._codegen.manifest.Manifest
        The manifest to write.
    """
    lines = [
        "# Vendoring manifest for the Layers lexicon tree.",
        "#",
        "# This file records the provenance of the vendored `pub/layers/**` "
        "lexicon JSON",
        "# so a regeneration is reproducible and auditable. It is rewritten by",
        "# `lairs vendor --from <path>`.",
        "#",
        "# The runtime representation of this manifest is a didactic model; this TOML",
        "# file is its serialised, reviewable form.",
        "",
        "[provenance]",
        f'layers_git_sha = "{manifest.layers_git_sha}"',
        f'layers_version = "{manifest.layers_version}"',
        f'vendored_at = "{manifest.vendored_at}"',
        f'lexicon_tree_hash = "{manifest.lexicon_tree_hash}"',
        "",
        "[counts]",
        f"lexicon_files = {manifest.lexicon_files}",
        f"record_types = {manifest.record_types}",
        "",
    ]
    (_LEXICON_ROOT / _MANIFEST_NAME).write_text("\n".join(lines), encoding="utf-8")


def _run_gen(args: argparse.Namespace) -> int:
    """Handle ``lairs gen`` and ``lairs gen --check``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success or a clean drift check; ``1`` when ``--check`` finds
        stale committed modules.
    """
    if args.check:
        if pipeline.check(_LEXICON_ROOT, _GENERATED_ROOT):
            print("generated record models are up to date")
            return 0
        print(
            "generated record models are stale; run 'lairs gen' to regenerate",
            file=sys.stderr,
        )
        return 1
    written = pipeline.generate(_LEXICON_ROOT, _GENERATED_ROOT)
    print(f"generated {len(written)} module(s) into {_GENERATED_ROOT}")
    return 0


def _run_pull(args: argparse.Namespace) -> int:
    """Handle ``lairs pull``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success.
    """
    into: Path = args.into
    repo = Repository.init(into)
    publish_ops.pull(args.did, endpoint=args.endpoint, into=repo)
    uris = repo.staged_uris()
    print(f"pulled {len(uris)} record(s) from {args.did} into {into}")
    if not uris:
        print("nothing to commit: no records were pulled")
        return 0
    revision = repo.commit(args.message)
    print(f"committed snapshot {revision}")
    return 0


def _default_endpoint() -> str | None:
    """Return the endpoint of the default configured source, if any."""
    source = discovery.default_source()
    return None if source is None else source.endpoint


def _run_pull_dataset(args: argparse.Namespace) -> int:
    """Handle ``lairs pull-dataset``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution, transport, or pin failure. A
        failed pull keeps the accounts it finished, so it can be resumed.
    """
    endpoint = args.endpoint or _default_endpoint()
    if endpoint is None:
        print("error: no PDS endpoint; pass --endpoint", file=sys.stderr)
        return 1
    into: Path = args.into
    try:
        with (
            httpx.Client(timeout=_PULL_TIMEOUT_SECONDS) as http,
            PdsClient(endpoint, http) as client,
        ):
            pin = snapshot.pull_dataset(
                args.uri,
                into=into,
                client=client,
                endpoint=endpoint,
                with_annotations=args.with_annotations,
                with_references=args.with_references,
                refresh=args.refresh,
                progress=print,
            )
    except (httpx.HTTPError, snapshot.PinError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        print(f"rerun the same command to resume into {into}", file=sys.stderr)
        return 1
    print(
        f"pinned {pin.record_count} record(s) from {len(pin.accounts)} account(s) "
        f"into {into}",
    )
    print(f"  revision        {pin.revision}")
    print(f"  content sha256  {pin.content_sha256}")
    print(f"  pin             {into / snapshot.PIN_FILE}")
    if pin.external_refs:
        hint = (
            ""
            if args.with_references
            else " (pass --with-references to include the Layers ones)"
        )
        print(f"  {len(pin.external_refs)} cited account(s) not pulled{hint}")
    if args.tag is not None and pin.revision is not None:
        Repository.open(into).tag(args.tag, revision=pin.revision)
        print(f"  tagged          {args.tag}")
    return 0


def _run_verify_pin(args: argparse.Namespace) -> int:
    """Handle ``lairs verify-pin``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` when the snapshot matches its pin (and, with ``--remote``, no
        pinned account has moved), ``1`` otherwise.
    """
    path: Path = args.path
    try:
        pin = snapshot.read_pin(args.pin if args.pin is not None else path)
        if pin is None:
            print(f"error: no {snapshot.PIN_FILE} for {path}", file=sys.stderr)
            return 1
        result = snapshot.verify_pin(path, pin=pin)
        drift: tuple[snapshot.AccountDrift, ...] = ()
        if args.remote:
            with PdsClient(args.endpoint or pin.endpoint) as client:
                drift = snapshot.check_remote(pin, client)
    except (httpx.HTTPError, snapshot.PinError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    moved = [entry for entry in drift if entry.moved]
    if args.json:
        payload: dict[str, JsonValue] = {
            "verification": json.loads(result.model_dump_json()),
            "remote": [json.loads(entry.model_dump_json()) for entry in drift],
        }
        print(json.dumps(payload, indent=2))
    else:
        _print_verification(pin, result, drift)
    return 0 if result.ok and not moved else 1


def _print_verification(
    pin: snapshot.DatasetPin,
    result: snapshot.PinVerification,
    drift: Sequence[snapshot.AccountDrift],
) -> None:
    """Print a pin verification, and any remote drift, as text.

    Parameters
    ----------
    pin : lairs.data.snapshot.DatasetPin
        The pin that was checked.
    result : lairs.data.snapshot.PinVerification
        The offline verification outcome.
    drift : collections.abc.Sequence of lairs.data.snapshot.AccountDrift
        The per-account remote comparison; empty when it was not requested.
    """
    verdict = "ok" if result.ok else "MISMATCH"
    print(
        f"{verdict}: {result.record_count} record(s) checked against {pin.corpus_uri}"
    )
    print(f"  content sha256  {pin.content_sha256}")
    for label, uris in (
        ("missing", result.missing),
        ("unexpected", result.unexpected),
        ("changed", result.changed),
    ):
        if uris:
            print(f"  {label}: {len(uris)}")
            for uri in uris[:_MAX_LISTED_URIS]:
                print(f"    {uri}")
    for problem in result.problems:
        print(f"  {problem}")
    for entry in drift:
        state = "moved upstream" if entry.moved else "current"
        print(f"  {entry.handle or entry.did}: {state}")


def _run_materialize(args: argparse.Namespace) -> int:
    """Handle ``lairs materialize``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution, transport, or validation
        failure.
    """
    out: Path = args.out
    try:
        with PdsClient(args.endpoint) as client:
            corpus = data.load_corpus(
                args.uri,
                source="pds",
                pds_client=client,
                follow_refs=args.follow_refs,
            )
        written = corpus.materialize(out)
    except (httpx.HTTPError, IdentityError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"materialized {len(written)} view(s) into {out}")
    for path in written:
        print(f"  {path}")
    return 0


def _run_publish(args: argparse.Namespace) -> int:
    """Handle ``lairs publish`` (dry-run by default).

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success; ``1`` when a live publish is requested without an
        endpoint.
    """
    store = auth.SessionStore()
    session = store.load()
    target = args.to or (session.did if session is not None else None)
    endpoint = args.endpoint or (session.pds_endpoint if session is not None else None)
    if target is None:
        print("error: --to is required (or run 'lairs login')", file=sys.stderr)
        return 1
    if args.yes and endpoint is None:
        print(
            "error: --yes requires --endpoint or a logged-in session",
            file=sys.stderr,
        )
        return 1
    if args.yes and session is None:
        print(
            "error: --yes requires a logged-in session (run 'lairs login')",
            file=sys.stderr,
        )
        return 1
    repo = Repository.open(args.repo)
    dry_run = not args.yes
    client = None
    if args.yes and session is not None:
        client = auth.authed_client(session, store=store)
    try:
        plan = publish_ops.publish(
            repo,
            args.revision,
            to=target,
            endpoint=endpoint,
            client=client,
            dry_run=dry_run,
        )
    finally:
        if client is not None:
            client.close()
    _print_plan(plan, dry_run=dry_run)
    return 0


def _print_plan(plan: PublishPlan, *, dry_run: bool) -> None:
    """Print a publish plan summary.

    Parameters
    ----------
    plan : lairs.author.publish.PublishPlan
        The plan to summarize.
    dry_run : bool
        Whether the plan was a dry run (planned) or applied.
    """
    creates = len(plan.creates)
    updates = len(plan.updates)
    deletes = len(plan.deletes)
    verb = "planned" if dry_run else "applied"
    print(f"publish plan ({verb}) for {plan.repo} at {plan.revision}:")
    print(f"  creates: {creates}")
    print(f"  updates: {updates}")
    print(f"  deletes: {deletes}")
    if dry_run and not plan.is_empty():
        print("dry run: pass --yes --endpoint <pds> to apply these writes")


def _run_inspect(args: argparse.Namespace) -> int:
    """Handle ``lairs inspect``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution, transport, or validation
        failure.
    """
    try:
        with PdsClient(args.endpoint) as client:
            corpus = data.load_corpus(
                args.uri,
                source="pds",
                pds_client=client,
                follow_refs=args.follow_refs,
            )
    except (httpx.HTTPError, IdentityError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    counts: dict[str, int] = {}
    for uri in corpus.pool.uris():
        nsid = _nsid_of(uri)
        counts[nsid] = counts.get(nsid, 0) + 1
    total = sum(counts.values())
    print(f"corpus {args.uri}: {total} record(s)")
    for nsid in sorted(counts):
        print(f"  {nsid}: {counts[nsid]}")
    return 0


def _run_judgments(args: argparse.Namespace) -> int:
    """Handle ``lairs judgments``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution, transport, or validation
        failure.
    """
    try:
        with PdsClient(args.endpoint) as client:
            study = data.load_judgment_study(
                args.uri,
                source="pds",
                pds_client=client,
                follow_refs=args.follow_refs,
            )
    except (httpx.HTTPError, IdentityError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.out is not None:
        written = study.materialize(args.out)
        print(f"wrote {len(written)} view(s) to {args.out}")
        for path in written:
            print(f"  {path.name}")
        return 0
    _print_judgment_study(study, args.uri, limit=args.limit, as_json=args.json)
    return 0


def _truncate(text: str, width: int) -> str:
    """Return ``text`` clipped to ``width`` with an ellipsis when it is longer."""
    if len(text) <= width:
        return text
    return text[: width - 1] + "…"


def _print_judgment_study(
    study: JudgmentStudy,
    uri: str,
    *,
    limit: int | None,
    as_json: bool,
) -> None:
    """Print a judgment study's scale, item distributions, and participants."""
    experiment = study.experiment
    name = experiment.name if experiment is not None else "(unknown)"
    task = experiment.taskType if experiment is not None else None
    scale_min, scale_max = study.scale
    items = list(study.item_distributions())
    participants = list(study.participant_summaries())
    shown_items = items[:limit] if limit is not None else items
    shown_participants = participants[:limit] if limit is not None else participants
    if as_json:
        payload: JsonValue = {
            "uri": uri,
            "name": name,
            "taskType": task,
            "scale": {"min": scale_min, "max": scale_max},
            "items": [
                {
                    "itemRef": item.item_ref,
                    "itemText": item.item_text,
                    "count": item.count,
                    "mean": item.mean,
                    "min": item.minimum,
                    "max": item.maximum,
                    "continuousMean": str(item.continuous_mean)
                    if item.continuous_mean is not None
                    else None,
                    "continuousMin": str(item.continuous_minimum)
                    if item.continuous_minimum is not None
                    else None,
                    "continuousMax": str(item.continuous_maximum)
                    if item.continuous_maximum is not None
                    else None,
                    "labelCounts": {lc.label: lc.count for lc in item.label_counts},
                }
                for item in shown_items
            ],
            "participants": [
                {
                    "id": summary.participant_id,
                    "name": summary.name,
                    "judgmentCount": summary.judgment_count,
                }
                for summary in shown_participants
            ],
        }
        print(json.dumps(payload, indent=2))
        return
    judgment_total = sum(item.count for item in items)
    print(f"judgment study {uri}")
    print(f"  name: {name}")
    if task:
        print(f"  task: {task}")
    if scale_min is not None or scale_max is not None:
        print(f"  scale: {scale_min}..{scale_max}")
    print(
        f"  items: {len(items)}  participants: {len(participants)}  "
        f"judgments: {judgment_total}",
    )
    print("\nitems (response distribution):")
    for item in shown_items:
        label = _truncate(item.item_text or item.item_ref, 60)
        summaries: list[str] = []
        if item.mean is not None:
            summaries.append(
                f"mean={item.mean:5.2f} [{item.minimum}..{item.maximum}]",
            )
        if item.continuous_mean is not None:
            summaries.append(
                f"continuous mean={item.continuous_mean} "
                f"[{item.continuous_minimum}..{item.continuous_maximum}]",
            )
        if item.label_counts:
            counts = ", ".join(f"{lc.label}:{lc.count}" for lc in item.label_counts)
            summaries.append(counts)
        summary = " ".join(summaries)
        print(f"  n={item.count:<4d} {summary}  {label}")
    print("\nparticipants:")
    for summary in shown_participants:
        who = summary.name or summary.participant_id
        print(
            f"  {summary.judgment_count:<5d} judgments  {summary.participant_id}  {who}"
        )


def _add_filter_args(sub: argparse.ArgumentParser) -> None:
    """Add the shared dataset facet flags to a subparser."""
    sub.add_argument("--language", default=None, help="filter by language tag")
    sub.add_argument("--domain", default=None, help="filter by domain slug")
    sub.add_argument(
        "--license",
        default=None,
        help="filter by license facet (SPDX slug or expression)",
    )
    sub.add_argument(
        "--min-expressions",
        type=int,
        default=None,
        dest="min_expressions",
        help="keep corpora with at least this many expressions",
    )
    sub.add_argument(
        "--max-expressions",
        type=int,
        default=None,
        dest="max_expressions",
        help="keep corpora with at most this many expressions",
    )
    sub.add_argument(
        "--text",
        default=None,
        help="case-insensitive substring over name and description",
    )
    sub.add_argument(
        "--has-adjudication",
        action=argparse.BooleanOptionalAction,
        default=None,
        dest="has_adjudication",
        help="require corpora to declare (or not) an adjudication step",
    )


def _dataset_filter(args: argparse.Namespace) -> DatasetFilter:
    """Build a ``DatasetFilter`` from the parsed facet flags."""
    return discovery.DatasetFilter(
        language=args.language,
        domain=args.domain,
        license=args.license,
        min_expression_count=args.min_expressions,
        max_expression_count=args.max_expressions,
        text=args.text,
        has_adjudication=args.has_adjudication,
    )


def _print_datasets(rows: Sequence[DatasetSummary], *, as_json: bool) -> None:
    """Print dataset summaries as a readable table or JSON array."""
    if as_json:
        payload = [json.loads(row.model_dump_json()) for row in rows]
        print(json.dumps(payload, indent=2))
        return
    if not rows:
        print("no datasets found")
        return
    for row in rows:
        who = row.handle or row.did
        domain = row.domain or "-"
        language = row.language or "-"
        count = row.expression_count if row.expression_count is not None else "-"
        license_id = row.license or "-"
        print(f"{row.name}  [{domain}/{language}]  {count} expr  {license_id}")
        print(f"  {who}  {row.uri}")


def _print_toc(toc: RepoTableOfContents, *, as_json: bool) -> None:
    """Print a repository table of contents as a readable list or JSON object."""
    if as_json:
        print(json.dumps(json.loads(toc.model_dump_json()), indent=2))
        return
    label = f"{toc.did} ({toc.handle})" if toc.handle else toc.did
    print(f"repo {label}")
    for collection in toc.collections:
        marker = "*" if collection.is_dataset_like else " "
        if collection.count is None:
            count = ""
        else:
            suffix = "+" if collection.capped else ""
            count = f"  {collection.count}{suffix}"
        print(f"  [{marker}] {collection.nsid}{count}")


def _add_datasets(subparsers: _Subparsers) -> None:
    """Register the ``datasets`` subcommand."""
    sub = subparsers.add_parser(
        "datasets",
        help="list an actor's datasets",
        description=(
            "Resolve a handle or DID and list its datasets, one row per corpus."
        ),
    )
    sub.add_argument("actor", help="the handle or DID to list datasets for")
    sub.add_argument(
        "--source-type",
        dest="source_type",
        choices=("auto", "pds", "appview"),
        default="auto",
        help="discovery mechanism (default: auto)",
    )
    sub.add_argument("--appview", default=None, help="appview base URL")
    sub.add_argument("--endpoint", default=None, help="PDS base URL override")
    _add_filter_args(sub)
    sub.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of rows to print",
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )
    sub.set_defaults(handler=_run_datasets)


def _run_datasets(args: argparse.Namespace) -> int:
    """Handle ``lairs datasets``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution or transport failure.
    """
    pds_client = PdsClient(args.endpoint) if args.endpoint else None
    try:
        rows = discovery.list_datasets(
            args.actor,
            source=args.source_type,
            appview=args.appview,
            filters=_dataset_filter(args),
            pds_client=pds_client,
        )
    except (httpx.HTTPError, IdentityError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if pds_client is not None:
            pds_client.close()
    if args.limit is not None:
        rows = rows[: args.limit]
    _print_datasets(rows, as_json=args.json)
    return 0


def _collection_filter(args: argparse.Namespace) -> CollectionFilter:
    """Build a ``CollectionFilter`` from the parsed collection facet flags."""
    return discovery.CollectionFilter(
        kind=tuple(args.kind) if args.kind else (),
        languages=tuple(args.language) if args.language else (),
        parent_ref=args.parent_ref,
        root_ref=args.root_ref,
        depth=args.depth,
        citable_only=args.citable_only,
        text=args.text,
    )


def _print_collections(
    rows: Sequence[CollectionSummary],
    *,
    as_json: bool,
) -> None:
    """Print collection summaries as a readable table or JSON array."""
    if as_json:
        payload = [json.loads(row.model_dump_json()) for row in rows]
        print(json.dumps(payload, indent=2))
        return
    if not rows:
        print("no collections found")
        return
    for row in rows:
        who = row.handle or row.did
        language = ",".join(row.languages) if row.languages else "-"
        license_id = row.license or "-"
        cite = " *cite" if row.citable else ""
        print(f"{row.name}  [{row.kind}/{language}]  {license_id}{cite}")
        print(f"  {who}  {row.uri}")


def _add_collections(subparsers: _Subparsers) -> None:
    """Register the ``collections`` subcommand."""
    sub = subparsers.add_parser(
        "collections",
        help="list an actor's catalogue collections",
        description=(
            "Resolve a handle or DID and list its catalogue collections, one row "
            "per collection: the citable, browsable artifact for a dataset."
        ),
    )
    sub.add_argument("actor", help="the handle or DID to list collections for")
    sub.add_argument(
        "--source-type",
        dest="source_type",
        choices=("auto", "pds", "appview"),
        default="auto",
        help="discovery mechanism (default: auto)",
    )
    sub.add_argument("--appview", default=None, help="appview base URL")
    sub.add_argument("--endpoint", default=None, help="PDS base URL override")
    sub.add_argument(
        "--kind",
        action="append",
        default=None,
        help="filter by collection-kind slug (repeatable)",
    )
    sub.add_argument(
        "--language",
        action="append",
        default=None,
        help="filter by canonical BCP-47 tag (repeatable)",
    )
    sub.add_argument(
        "--parent-ref",
        dest="parent_ref",
        default=None,
        help="keep only direct children of this collection",
    )
    sub.add_argument(
        "--root-ref",
        dest="root_ref",
        default=None,
        help="keep the whole subtree rooted at this collection",
    )
    sub.add_argument(
        "--depth",
        type=int,
        default=None,
        help="keep collections at exactly this depth from their root",
    )
    sub.add_argument(
        "--citable-only",
        dest="citable_only",
        action="store_true",
        help="keep only collections that declare themselves citable",
    )
    sub.add_argument(
        "--text",
        default=None,
        help="case-insensitive substring over name and description",
    )
    sub.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of rows to print",
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )
    sub.set_defaults(handler=_run_collections)


def _run_collections(args: argparse.Namespace) -> int:
    """Handle ``lairs collections``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution or transport failure.
    """
    pds_client = PdsClient(args.endpoint) if args.endpoint else None
    try:
        rows = discovery.list_collections(
            args.actor,
            source=args.source_type,
            appview=args.appview,
            filters=_collection_filter(args),
            pds_client=pds_client,
        )
    except (httpx.HTTPError, IdentityError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if pds_client is not None:
            pds_client.close()
    if args.limit is not None:
        rows = rows[: args.limit]
    _print_collections(rows, as_json=args.json)
    return 0


def _print_collection(collection: Collection, uri: str, *, as_json: bool) -> None:
    """Print a loaded collection's identity, children, produces, and contents."""
    record = collection.collection_record
    if as_json:
        payload = {
            "uri": uri,
            "record": json.loads(record.model_dump_json()) if record else None,
            "children": [child.name for child in collection.children()],
            "produces": [edge.member.memberType for edge in collection.produces()],
        }
        print(json.dumps(payload, indent=2))
        return
    if record is None:
        print(f"collection {uri}: not found (no collection record loaded)")
        return
    version = f" {record.version}" if record.version else ""
    print(f"{record.name}{version}  [{record.kind}]  {uri}")
    if record.depth is not None:
        print(f"  depth: {record.depth}")
    children = list(collection.children())
    if children:
        print(f"  children ({len(children)}):")
        for child in children:
            print(f"    {child.name}  [{child.kind}]")
    produces = list(collection.produces())
    if produces:
        print(f"  produces ({len(produces)}):")
        for edge in produces:
            print(f"    {edge.member.memberType}  {edge.member.ref.recordRef}")
    for bucket in collection.contents():
        count = bucket.count if bucket.count is not None else "?"
        unit = f" {bucket.unit}" if bucket.unit else ""
        print(
            f"  content: {bucket.produceCollection}  {count}{unit} "
            f"({bucket.countSource})",
        )


def _add_collection(subparsers: _Subparsers) -> None:
    """Register the ``collection`` subcommand."""
    sub = subparsers.add_parser(
        "collection",
        help="summarize a catalogue collection loaded from a PDS",
        description=(
            "Load a catalogue collection from a PDS and print its identity, "
            "children, produce edges, and declared content summary."
        ),
    )
    sub.add_argument("uri", help="the collection AT-URI to summarize")
    sub.add_argument(
        "--endpoint",
        required=True,
        help="the base URL of the PDS to load from",
    )
    sub.add_argument(
        "--follow-refs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "follow AT-URI references across accounts (default: enabled; "
            "--no-follow-refs reads only the collection's own account)"
        ),
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )
    sub.set_defaults(handler=_run_collection)


def _run_collection(args: argparse.Namespace) -> int:
    """Handle ``lairs collection``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution, transport, or validation failure.
    """
    try:
        with PdsClient(args.endpoint) as client:
            collection = data.load_collection(
                args.uri,
                source="pds",
                pds_client=client,
                follow_refs=args.follow_refs,
            )
    except (httpx.HTTPError, IdentityError, ValueError, NotImplementedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_collection(collection, args.uri, as_json=args.json)
    return 0


def _print_rollup(rollup: Rollup, *, as_json: bool) -> None:
    """Print a collection rollup's totals, facets, and warnings."""
    if as_json:
        print(json.dumps(json.loads(rollup.model_dump_json()), indent=2))
        return
    print(f"rollup {rollup.collection}  (computed {rollup.computed_at})")
    if rollup.descendant_collection_count is not None:
        print(f"  descendant collections: {rollup.descendant_collection_count}")
    for total in rollup.totals:
        count = total.count if total.count is not None else "?"
        print(
            f"  {total.produceCollection}: {count} ({total.countSource})",
        )
    for facet in rollup.facets:
        buckets = ", ".join(f"{v.value}={v.count}" for v in facet.values)
        print(f"  facet {facet.dimension}: {buckets}")
    for warning in rollup.warnings:
        print(f"  warning {warning.code}: {warning.detail or ''}")


def _add_rollup(subparsers: _Subparsers) -> None:
    """Register the ``rollup`` subcommand."""
    sub = subparsers.add_parser(
        "rollup",
        help="roll up totals and facets over a collection's subtree",
        description=(
            "Query the appview for the computed totals and facets over a "
            "collection's containment subtree. Sums walk the spine; facets union "
            "the relation graph."
        ),
    )
    sub.add_argument("uri", help="the collection AT-URI to roll up")
    sub.add_argument(
        "--appview",
        required=True,
        help="the appview base URL to query",
    )
    sub.add_argument(
        "--max-depth",
        type=int,
        default=None,
        dest="max_depth",
        help="limit the subtree walk to this many levels below the collection",
    )
    sub.add_argument(
        "--no-facets",
        action="store_true",
        dest="no_facets",
        help="omit the facet buckets (sums alone are cheaper)",
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )
    sub.set_defaults(handler=_run_rollup)


def _run_rollup(args: argparse.Namespace) -> int:
    """Handle ``lairs rollup``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a transport failure.
    """
    try:
        rollup = discovery.rollup_of_collection(
            args.uri,
            appview=args.appview,
            max_depth=args.max_depth,
            include_facets=not args.no_facets,
        )
    except (httpx.HTTPError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_rollup(rollup, as_json=args.json)
    return 0


def _print_acquisition(acquisition: Acquisition, uri: str, *, as_json: bool) -> None:
    """Print an acquisition's sessions with participant and media counts."""
    with_participants = {
        row.uri: row for row in acquisition.sessions_with_participants()
    }
    with_media = {row.uri: row for row in acquisition.sessions_with_media()}
    sessions = list(acquisition.sessions())
    if as_json:
        payload = {
            "uri": uri,
            "sessions": len(sessions),
            "participants": len(acquisition.participants()),
            "media": len(acquisition.media()),
        }
        print(json.dumps(payload, indent=2))
        return
    print(
        f"acquisition {uri}: {len(sessions)} session(s), "
        f"{len(acquisition.participants())} participant(s), "
        f"{len(acquisition.media())} media",
    )
    for row_uri, row in with_participants.items():
        media = with_media.get(row_uri)
        media_count = len(media.media) if media is not None else 0
        print(
            f"  {row.session.sessionId}: {len(row.participants)} participant(s), "
            f"{media_count} media  {row_uri}",
        )


def _add_sessions(subparsers: _Subparsers) -> None:
    """Register the ``sessions`` subcommand."""
    sub = subparsers.add_parser(
        "sessions",
        help="summarize an acquisition's sessions loaded from a PDS",
        description=(
            "Load acquisition sessions from a PDS and print each session with its "
            "participant and media counts. Pass a session AT-URI or the "
            "acquisition account's AT-URI."
        ),
    )
    sub.add_argument("uri", help="the session or acquisition-account AT-URI")
    sub.add_argument(
        "--endpoint",
        required=True,
        help="the base URL of the PDS to load from",
    )
    sub.add_argument(
        "--follow-refs",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "follow AT-URI references across accounts (default: enabled; "
            "--no-follow-refs reads only the session's own account)"
        ),
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )
    sub.set_defaults(handler=_run_sessions)


def _run_sessions(args: argparse.Namespace) -> int:
    """Handle ``lairs sessions``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution, transport, or validation failure.
    """
    try:
        with PdsClient(args.endpoint) as client:
            acquisition = data.load_acquisition(
                args.uri,
                source="pds",
                pds_client=client,
                follow_refs=args.follow_refs,
            )
    except (httpx.HTTPError, IdentityError, ValueError, NotImplementedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_acquisition(acquisition, args.uri, as_json=args.json)
    return 0


def _print_report(report: CrawlReport) -> None:
    """Print a crawl or firehose pass summary."""
    print(
        f"repos seen: {report.repos_seen}, with corpora: {report.repos_with_corpora}",
    )
    print(f"cards built: {report.cards_built}, unchanged: {report.cards_unchanged}")
    if report.repos_unchanged:
        print(f"repos unchanged since last crawl: {report.repos_unchanged}")
    for reason in report.skipped:
        print(f"  skipped {reason}")
    if report.revision is not None:
        print(f"committed {report.revision}")


def _print_hits(
    hits: list[SearchHit],
    collection_hits: list[CollectionHit],
) -> None:
    """Print ranked search hits across dataset and collection cards."""
    rows: list[tuple[float, str, str, str, str]] = []
    for hit in hits:
        summary = hit.card.summary
        rows.append(
            (
                hit.score,
                summary.name,
                summary.domain or "-",
                summary.language or "-",
                summary.uri,
            ),
        )
    for collection_hit in collection_hits:
        collection_summary = collection_hit.card.summary
        language = (
            collection_summary.languages[0] if collection_summary.languages else "-"
        )
        rows.append(
            (
                collection_hit.score,
                collection_summary.name,
                collection_summary.kind,
                language,
                collection_summary.uri,
            ),
        )
    if not rows:
        print("no datasets found")
        return
    rows.sort(key=lambda row: (-row[0], row[1]))
    for score, name, domain, language, uri in rows:
        print(f"{score:.1f}  {name}  [{domain}/{language}]  {uri}")


def _print_card_diff(diff: CardDiff) -> None:
    """Print an index diff between two revisions."""
    print(
        f"added: {len(diff.added)}  "
        f"changed: {len(diff.changed)}  "
        f"removed: {len(diff.removed)}",
    )
    for uri in diff.added:
        print(f"  + {uri}")
    for uri in diff.changed:
        print(f"  ~ {uri}")
    for uri in diff.removed:
        print(f"  - {uri}")


def _add_index(subparsers: _Subparsers) -> None:
    """Register the ``index`` subcommand group."""
    index = subparsers.add_parser(
        "index",
        help="build, refresh, search, and diff a local dataset index",
        description=(
            "Maintain a local, searchable dataset index in a panproto "
            "Repository, built from a crawl and kept fresh from the firehose."
        ),
    )
    index_sub = index.add_subparsers(dest="index_command", metavar="index_command")

    build = index_sub.add_parser("build", help="crawl repositories into the index")
    build.add_argument("--into", required=True, type=Path, help="index directory")
    build_target = build.add_mutually_exclusive_group()
    build_target.add_argument(
        "--endpoint",
        help="the relay or PDS to crawl",
    )
    build_target.add_argument(
        "--source",
        help=(
            "a configured source name to crawl (see `lairs sources list`); "
            "defaults to the first enabled source"
        ),
    )
    build.add_argument(
        "--seed-did",
        action="append",
        default=None,
        dest="seed_did",
        help="crawl only this DID (repeatable); default crawls every repo",
    )
    build.add_argument(
        "--max-repos",
        type=int,
        default=None,
        dest="max_repos",
        help="bound on repositories visited",
    )
    build.add_argument(
        "--message",
        default="backfill crawl",
        help="commit message for the crawl snapshot",
    )
    build.set_defaults(handler=_run_index_build)

    update = index_sub.add_parser("update", help="tail the firehose into the index")
    update.add_argument("--index", required=True, type=Path, help="index directory")
    update.add_argument("--relay", required=True, help="the firehose endpoint")
    update.add_argument(
        "--limit",
        type=int,
        default=None,
        help="stop after this many events",
    )
    update.set_defaults(handler=_run_index_update)

    search = index_sub.add_parser("search", help="search the local index")
    search.add_argument("--index", required=True, type=Path, help="index directory")
    search.add_argument("query", nargs="?", default=None, help="free-text query")
    search.add_argument("--domain", default=None, help="filter by domain slug")
    search.add_argument("--language", default=None, help="filter by language tag")
    search.add_argument(
        "--license",
        default=None,
        help="filter by license facet (SPDX slug or expression)",
    )
    search.add_argument(
        "--min-expressions",
        type=int,
        default=None,
        dest="min_expressions",
        help="minimum expression count",
    )
    search.add_argument(
        "--max-expressions",
        type=int,
        default=None,
        dest="max_expressions",
        help="maximum expression count",
    )
    search.add_argument("--metric", default=None, help="required quality metric slug")
    search.add_argument(
        "--min-rounds",
        type=int,
        default=None,
        dest="min_rounds",
        help="minimum annotation rounds",
    )
    search.add_argument(
        "--duckdb",
        action="store_true",
        help="pre-filter through the DuckDB accelerator",
    )
    search.set_defaults(handler=_run_index_search)

    diff = index_sub.add_parser("diff", help="diff the index between two revisions")
    diff.add_argument("--index", required=True, type=Path, help="index directory")
    diff.add_argument("base", help="the base revision")
    diff.add_argument("head", help="the head revision")
    diff.set_defaults(handler=_run_index_diff)


def _run_index_build(args: argparse.Namespace) -> int:
    """Handle ``lairs index build``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a transport failure.
    """
    endpoint = args.endpoint
    if args.source is not None:
        try:
            endpoint = discovery.resolve_source(args.source).endpoint
        except discovery.UnknownSourceError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    elif endpoint is None:
        # neither flag given: fall back to the default source, which is the
        # built-in Layers PDS unless the user re-points or disables it.
        source = discovery.default_source()
        if source is None:
            print(
                "error: no enabled source to crawl; pass --endpoint or --source, "
                "or enable a source in sources.toml",
                file=sys.stderr,
            )
            return 1
        endpoint = source.endpoint
    index = discovery.DiscoveryIndex.init(args.into)
    with PdsClient(endpoint) as client:
        try:
            # enumerating the service ourselves also yields each repo's
            # revision, which lets a re-crawl skip the repos that have not
            # moved. an explicit --seed-did list carries no revisions, so those
            # are always described. this enumeration is a network call, so it
            # belongs inside the handler below.
            dids: Iterable[str]
            revs: dict[str, str] | None = None
            if args.seed_did:
                dids = args.seed_did
            else:
                listings = list(client.list_repo_listings())
                dids = [listing.did for listing in listings]
                revs = {
                    listing.did: listing.rev
                    for listing in listings
                    if listing.rev is not None
                }
            report = discovery.build_index(
                index,
                dids,
                describe=client,
                list_corpora=client,
                endpoint=endpoint,
                max_repos=args.max_repos,
                message=args.message,
                revs=revs,
            )
        except httpx.HTTPError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    _print_report(report)
    return 0


def _run_index_update(args: argparse.Namespace) -> int:
    """Handle ``lairs index update``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a transport failure.
    """
    index = discovery.DiscoveryIndex.open(args.index)
    try:
        report = discovery.update_index(index, args.relay, limit=args.limit)
    except (httpx.HTTPError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_report(report)
    return 0


def _run_index_search(args: argparse.Namespace) -> int:
    """Handle ``lairs index search``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success.
    """
    index = discovery.DiscoveryIndex.open(args.index)
    query: SearchQuery = discovery.SearchQuery(
        text=args.query,
        domain=args.domain,
        language=args.language,
        license=args.license,
        min_expressions=args.min_expressions,
        max_expressions=args.max_expressions,
        annotation_metric=args.metric,
        min_annotation_rounds=args.min_rounds,
    )
    if args.duckdb:
        hits = accelerator.search_accelerated(
            index, query, out_dir=args.index / ".accel"
        )
    else:
        hits = discovery.search(index.cards(), query)
    collection_hits = discovery.search_collections(index.collection_cards(), query)
    _print_hits(hits, collection_hits)
    return 0


def _run_index_diff(args: argparse.Namespace) -> int:
    """Handle ``lairs index diff``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success.
    """
    index = discovery.DiscoveryIndex.open(args.index)
    _print_card_diff(index.diff_cards(args.base, args.head))
    return 0


def _add_toc(subparsers: _Subparsers) -> None:
    """Register the ``toc`` subcommand."""
    sub = subparsers.add_parser(
        "toc",
        help="show a repository's collection inventory",
        description=(
            "Resolve a handle or DID and print the collections in its repository, "
            "starring the dataset-shaped ones, without dumping records."
        ),
    )
    sub.add_argument("actor", help="the handle or DID to inventory")
    sub.add_argument(
        "--source-type",
        dest="source_type",
        choices=("auto", "pds", "appview"),
        default="auto",
        help="discovery mechanism (default: auto)",
    )
    sub.add_argument("--endpoint", default=None, help="PDS base URL override")
    sub.add_argument(
        "--counts",
        action="store_true",
        help="count records per collection (one getRepo pass, exact)",
    )
    sub.add_argument(
        "--max-count",
        dest="max_count",
        type=int,
        default=None,
        metavar="N",
        help=(
            "cap each collection's count at N and stop early, so a very large "
            "repository is not transferred in full (implies --counts; capped "
            "collections print N+)"
        ),
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )
    sub.set_defaults(handler=_run_toc)


def _run_toc(args: argparse.Namespace) -> int:
    """Handle ``lairs toc``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution or transport failure.
    """
    pds_client = PdsClient(args.endpoint) if args.endpoint else None
    # --max-count implies counting; a cap only means anything when counts run.
    counts = args.counts or args.max_count is not None
    try:
        toc = discovery.table_of_contents(
            args.actor,
            source=args.source_type,
            counts=counts,
            count_cap=args.max_count,
            pds_client=pds_client,
        )
    except (httpx.HTTPError, IdentityError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if pds_client is not None:
            pds_client.close()
    _print_toc(toc, as_json=args.json)
    return 0


def _add_search(subparsers: _Subparsers) -> None:
    """Register the ``search`` subcommand."""
    sub = subparsers.add_parser(
        "search",
        help="search datasets across a seed of actors",
        description=(
            "Fan out over a seed of handles or DIDs and list the matching "
            "datasets, deduplicated by corpus."
        ),
    )
    sub.add_argument("actors", nargs="+", help="handles or DIDs to search across")
    sub.add_argument(
        "--source-type",
        dest="source_type",
        choices=("auto", "pds", "appview"),
        default="auto",
        help="discovery mechanism (default: auto)",
    )
    sub.add_argument("--appview", default=None, help="appview base URL")
    _add_filter_args(sub)
    sub.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of rows to print",
    )
    sub.add_argument(
        "--json",
        action="store_true",
        help="print JSON instead of a table",
    )
    sub.set_defaults(handler=_run_search)


def _run_search(args: argparse.Namespace) -> int:
    """Handle ``lairs search``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a resolution or transport failure.
    """
    try:
        rows = discovery.discover_datasets(
            args.actors,
            source=args.source_type,
            appview=args.appview,
            filters=_dataset_filter(args),
        )
    except (httpx.HTTPError, IdentityError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.limit is not None:
        rows = rows[: args.limit]
    _print_datasets(rows, as_json=args.json)
    return 0


def _add_login(subparsers: _Subparsers) -> None:
    """Register the ``login`` subcommand."""
    sub = subparsers.add_parser(
        "login",
        help="authenticate to a PDS with an app password",
        description=(
            "Resolve a handle or DID to its PDS, exchange an app password for a "
            "session, and save it so later commands authenticate automatically. "
            "Prefer the LAIRS_APP_PASSWORD environment variable over "
            "--app-password so the secret does not appear in the process list."
        ),
    )
    sub.add_argument("identifier", help="the account handle or DID")
    sub.add_argument(
        "--app-password",
        default=None,
        dest="app_password",
        help="an app password (default: read LAIRS_APP_PASSWORD)",
    )
    sub.add_argument(
        "--pds",
        default=None,
        help="the PDS base URL (skips handle resolution)",
    )
    sub.set_defaults(handler=_run_login)


def _run_login(args: argparse.Namespace) -> int:
    """Handle ``lairs login``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` on success, ``1`` on a missing password or auth failure.
    """
    password = args.app_password or os.environ.get("LAIRS_APP_PASSWORD")
    if not password:
        print(
            "error: provide --app-password or set LAIRS_APP_PASSWORD",
            file=sys.stderr,
        )
        return 1
    try:
        session = auth.login(args.identifier, password, pds=args.pds)
    except (httpx.HTTPError, IdentityError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    store = auth.SessionStore()
    store.save(session)
    print(f"logged in as {session.handle or session.did} ({session.did})")
    print(f"session saved to {store.path}")
    return 0


def _add_logout(subparsers: _Subparsers) -> None:
    """Register the ``logout`` subcommand."""
    sub = subparsers.add_parser(
        "logout",
        help="forget the saved session",
        description="Delete the saved authentication session, if any.",
    )
    sub.set_defaults(handler=_run_logout)


def _run_logout(args: argparse.Namespace) -> int:
    """Handle ``lairs logout``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` always.
    """
    _ = args
    store = auth.SessionStore()
    if store.delete():
        print(f"logged out ({store.path})")
    else:
        print("not logged in")
    return 0


def _add_whoami(subparsers: _Subparsers) -> None:
    """Register the ``whoami`` subcommand."""
    sub = subparsers.add_parser(
        "whoami",
        help="print the saved session's identity",
        description="Print the identity of the saved authentication session.",
    )
    sub.set_defaults(handler=_run_whoami)


def _run_whoami(args: argparse.Namespace) -> int:
    """Handle ``lairs whoami``.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments.

    Returns
    -------
    int
        ``0`` when a session is saved, ``1`` when not logged in.
    """
    _ = args
    session = auth.SessionStore().load()
    if session is None:
        print("not logged in")
        return 1
    print(session.handle or session.did)
    print(f"  did: {session.did}")
    print(f"  pds: {session.pds_endpoint}")
    return 0


def _add_tui(subparsers: _Subparsers) -> None:
    """Register the ``tui`` subcommand."""
    sub = subparsers.add_parser(
        "tui",
        help="launch the interactive data explorer",
        description=(
            "Open the Layers explorer: a colorful terminal UI with an Explore tab "
            "that browses and filters the discovery index, a Browse tab that "
            "explores every record type in a local repository (corpora, "
            "ontologies, experiments, resource collections, relation graphs, "
            "media, and more) through type-aware views, and a Query tab that "
            "runs DuckDB SQL, KWIC concordance, and CQL token-pattern searches "
            "over materialized data."
        ),
    )
    sub.add_argument(
        "--index",
        default=None,
        help="discovery index directory to open on the Explore tab",
    )
    sub.add_argument(
        "--repo",
        default=None,
        help=(
            "local repository directory to open on the Browse tab "
            "(also feeds the Query tab unless --data is given)"
        ),
    )
    sub.add_argument(
        "--data",
        default=None,
        help="materialized Parquet directory to open on the Query tab",
    )
    sub.add_argument(
        "--no-auto-index",
        dest="auto_index",
        action="store_false",
        default=True,
        help=(
            "do not crawl the enabled sources and index new datasets on launch "
            "(auto-indexing is on by default)"
        ),
    )
    sub.set_defaults(handler=_run_tui)


def _run_tui(args: argparse.Namespace) -> int:
    """Handle ``lairs tui``: launch the interactive explorer.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed arguments, carrying optional ``index``, ``repo``, and ``data``
        paths and the ``auto_index`` toggle.

    Returns
    -------
    int
        ``0`` after the UI exits.
    """
    index_path = args.index or str(discovery.default_index_path())
    run_tui(
        index_path=index_path,
        data_path=args.data,
        repo_path=args.repo,
        auto_index=args.auto_index,
    )
    return 0
