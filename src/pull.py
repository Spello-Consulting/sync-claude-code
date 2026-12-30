"""``pull``: load the staged source index, merge it, and write the result."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sidebar
from account import reset_account_fields
from apply import apply_plan, backup, write_epitaxy_prefs
from export import MANIFEST_NAME, SESSIONS_SUBDIR, SIDEBAR_NAME, load_epitaxy_prefs
from forge import forge_orphans
from index import (
    IndexContents,
    Record,
    cli_ids,
    read_archived,
    read_index_dir,
    read_record,
)
from merge import MergePlan, merge
from paths import (
    ARCHIVE_IDX_NAME,
    AppPaths,
    IndexDir,
    find_index_dirs,
    match_index_dir,
    remap_home,
    transcript_ids,
)


class PullError(RuntimeError):
    """Raised when there is nothing usable to pull."""


class NotStagedError(PullError):
    """Raised when the wanted source isn't in the staging folder."""


@dataclass
class PullOptions:
    """Switches for ``pull``.

    Attributes:
        dry_run: Report only; write nothing.
        mirror: Delete target-only sessions.
        sync_sidebar: Merge sidebar sections, pins and stars.
        forge_orphans: Invent records for transcripts that have none.
        from_account: Staged ``<accountId>/<orgId>`` to copy to another account.
        to_account: This machine's ``<accountId>/<orgId>`` to copy it into. Set
            together with ``from_account``, or not at all.
        only: Session IDs to limit a cross-account pull to; empty means all.
    """

    dry_run: bool = False
    mirror: bool = False
    sync_sidebar: bool = True
    forge_orphans: bool = False
    from_account: str | None = None
    to_account: str | None = None
    only: frozenset[str] = frozenset()

    @property
    def cross_account(self) -> bool:
        """Whether this pull copies sessions to a different account."""
        return self.from_account is not None or self.to_account is not None

    def problem(self) -> str | None:
        """Find a combination of switches that isn't allowed.

        Returns:
            What's wrong, or None if the switches are consistent.
        """
        if not self.cross_account:
            return "--only needs --from-account and --to-account" if self.only else None
        if self.from_account is None or self.to_account is None:
            return "--from-account and --to-account must be given together"
        if self.from_account == self.to_account:
            return "--from-account and --to-account are the same"
        if self.mirror:
            return "--mirror can't be used with --from-account and --to-account"
        if self.forge_orphans:
            return "--forge-orphans can't be used with --from-account and --to-account"
        return None


@dataclass
class Staged:
    """One staged source index folder.

    Attributes:
        manifest: The parsed manifest.
        contents: The staged records and archive list (only those the manifest lists).
        sidebar: The staged sidebar settings, if any.
    """

    manifest: dict[str, Any]
    contents: IndexContents
    sidebar: dict[str, Any] | None

    @property
    def key(self) -> str:
        """The source's ``<accountId>/<orgId>``."""
        return f"{self.manifest.get('accountId')}/{self.manifest.get('orgId')}"


@dataclass
class IndexResult:
    """What happened to one target index folder.

    Attributes:
        target: The target folder.
        staged: The source it was merged from.
        plan: The merge plan.
        forged: IDs of forged records.
        missing_cwds: Written sessions whose working directory doesn't exist here.
        reset_fields: For a cross-account pull, the account-bound fields reset in
            each written session that had any.
        source_account_cwds: For a cross-account pull, written sessions whose working
            directory is inside a folder named after the source account.
    """

    target: IndexDir
    staged: Staged
    plan: MergePlan
    forged: list[str] = field(default_factory=list)
    missing_cwds: list[str] = field(default_factory=list)
    reset_fields: dict[str, list[str]] = field(default_factory=dict)
    source_account_cwds: list[str] = field(default_factory=list)


@dataclass
class PullReport:
    """The outcome of a pull.

    Attributes:
        results: One entry per merged index folder.
        sidebar_changed: Whether sidebar settings change.
        backup_path: The zip backup written, if any.
        warnings: Problems that didn't stop the pull.
    """

    results: list[IndexResult] = field(default_factory=list)
    sidebar_changed: bool = False
    backup_path: Path | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        """Whether anything would be or was written."""
        return self.sidebar_changed or any(r.plan.has_changes for r in self.results)


def load_staged(staging_dir: Path) -> tuple[list[Staged], list[str]]:
    """Read every staged index folder, trusting only what manifests list.

    claude-sync never deletes local files on pull, so stale records from older
    pushes may linger in the staging folder; they are ignored.

    Args:
        staging_dir: The staging folder.

    Returns:
        The staged folders and any warnings.
    """
    staged: list[Staged] = []
    warnings: list[str] = []
    for manifest_path in sorted(staging_dir.glob(f"*/*/{MANIFEST_NAME}")):
        folder = manifest_path.parent
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            warnings.append(f"Skipping {folder}: unreadable manifest ({e})")
            continue
        if not isinstance(manifest, dict) or not isinstance(manifest.get("sessions"), list):
            warnings.append(f"Skipping {folder}: invalid manifest")
            continue
        contents = IndexContents()
        for sid in manifest["sessions"]:
            path = folder / SESSIONS_SUBDIR / f"{sid}.json"
            try:
                rec = read_record(path)
            except ValueError as e:
                warnings.append(f"{folder.parent.name}/{folder.name}: {e}")
                continue
            contents.records[rec["sessionId"]] = rec
        try:
            contents.archived = read_archived(folder / ARCHIVE_IDX_NAME)
        except ValueError as e:
            warnings.append(str(e))
        side: dict[str, Any] | None = None
        if manifest.get("hasSidebar") and (folder / SIDEBAR_NAME).exists():
            try:
                loaded = json.loads((folder / SIDEBAR_NAME).read_text(encoding="utf-8"))
                side = loaded if isinstance(loaded, dict) else None
            except (OSError, json.JSONDecodeError) as e:
                warnings.append(f"Ignoring unreadable {SIDEBAR_NAME}: {e}")
        staged.append(Staged(manifest=manifest, contents=contents, sidebar=side))
    return staged, warnings


def _remap(staged: Staged, home: str) -> None:
    """Rewrite the source's home directory to this machine's, in place.

    claude-sync already does this for JSON under ``projects/``; this is a fallback.

    Args:
        staged: The staged folder.
        home: This machine's home directory.
    """
    src_home = staged.manifest.get("sourceHome")
    if not isinstance(src_home, str) or not src_home or src_home == home:
        return
    staged.contents.records = {sid: remap_home(rec, src_home, home) for sid, rec in staged.contents.records.items()}
    if staged.sidebar is not None:
        staged.sidebar = remap_home(staged.sidebar, src_home, home)


def _add_forged(paths: AppPaths, plan: MergePlan, target: dict[str, Record]) -> list[str]:
    """Add forged records for orphaned transcripts to a plan.

    Args:
        paths: Resolved locations.
        plan: The merge plan, extended in place.
        target: The target's records before the merge.

    Returns:
        The IDs of the forged records added.
    """
    final = plan.final_ids(target)
    covered: set[str] = set()
    for sid in final:
        covered |= cli_ids(plan.writes.get(sid) or target[sid])
    added: list[str] = []
    for sid, rec in forge_orphans(paths.projects_dir, covered, paths.staging_dir).records.items():
        if sid not in final:
            plan.writes[sid] = rec
            plan.added.append(sid)
            added.append(sid)
    return added


def _select_accounts(options: PullOptions, staged_list: list[Staged], targets: list[IndexDir]) -> tuple[Staged, IndexDir]:
    """Find the exact source and target named for a cross-account pull.

    Args:
        options: Pull switches, with both accounts set.
        staged_list: The staged index folders.
        targets: The index folders on this machine.

    Returns:
        The staged source and the target folder.

    Raises:
        NotStagedError: If the source isn't staged.
        PullError: If the target doesn't exist here.
    """
    staged = next((s for s in staged_list if s.key == options.from_account), None)
    if staged is None:
        msg = f"{options.from_account} isn't staged. Staged: {', '.join(s.key for s in staged_list)}"
        raise NotStagedError(msg)
    target = next((t for t in targets if t.key == options.to_account), None)
    if target is None:
        msg = (
            f"No index folder on this machine for {options.to_account}. Sign in to that account in Claude.app and start a Code session "
            f"to create it. Found: {', '.join(t.key for t in targets) or 'none'}"
        )
        raise PullError(msg)
    return staged, target


def _keep_only(staged: Staged, only: frozenset[str]) -> None:
    """Drop every staged session that wasn't asked for, in place.

    Args:
        staged: The staged folder.
        only: The session IDs to keep.

    Raises:
        PullError: If any of them isn't staged.
    """
    unknown = sorted(only - set(staged.contents.records))
    if unknown:
        msg = f"Not staged for {staged.key}: {', '.join(unknown)}"
        raise PullError(msg)
    staged.contents.records = {sid: rec for sid, rec in staged.contents.records.items() if sid in only}
    staged.contents.archived = [sid for sid in staged.contents.archived if sid in only]


def _reset_accounts(staged: Staged) -> dict[str, list[str]]:
    """Reset the account-bound fields of every staged record, in place.

    Args:
        staged: The staged folder.

    Returns:
        The names of the fields reset, for each session that had any.
    """
    reset: dict[str, list[str]] = {}
    for sid, rec in staged.contents.records.items():
        staged.contents.records[sid], fields = reset_account_fields(rec)
        if fields:
            reset[sid] = fields
    return reset


def _other_account_sessions(target: IndexDir, targets: list[IndexDir]) -> set[str]:
    """Collect the sessions of every other account on this machine.

    Pins and stars are stored in one list for all accounts, so these have to be
    kept when a cross-account pull merges the sidebar.

    Args:
        target: The folder being written.
        targets: Every index folder on this machine.

    Returns:
        The session IDs in the other folders.
    """
    return {f.stem for t in targets if t.key != target.key for f in t.path.glob("local_*.json")}


def _pair_accounts(options: PullOptions, staged_list: list[Staged], targets: list[IndexDir]) -> list[tuple[Staged, IndexDir | None]]:
    """Decide which staged folder goes into which folder on this machine.

    Args:
        options: Pull switches.
        staged_list: The staged index folders.
        targets: The index folders on this machine.

    Returns:
        Each source to process with its target, or None where nothing matches.
    """
    if not options.cross_account:
        return [(s, match_index_dir(str(s.manifest.get("accountId")), str(s.manifest.get("orgId")), targets)) for s in staged_list]
    staged, target = _select_accounts(options, staged_list, targets)
    if options.only:
        _keep_only(staged, options.only)
    return [(staged, target)]


def _plan_index(paths: AppPaths, options: PullOptions, staged: Staged, target: IndexDir, transcripts: set[str]) -> tuple[IndexResult, list[str]]:
    """Work out the changes to one index folder.

    Args:
        paths: Resolved locations.
        options: Pull switches.
        staged: The source, with home paths already remapped.
        target: The folder to merge into.
        transcripts: IDs of transcripts present on this machine.

    Returns:
        The result for the folder, and any warnings.
    """
    reset = _reset_accounts(staged) if options.cross_account else {}
    current = read_index_dir(target.path)
    plan = merge(
        staged.contents.records,
        staged.contents.archived,
        current.records,
        current.archived,
        transcripts,
        mirror=options.mirror,
    )
    result = IndexResult(target=target, staged=staged, plan=plan)
    if options.forge_orphans:
        result.forged = _add_forged(paths, plan, current.records)
    result.missing_cwds = sorted(
        sid for sid, rec in plan.writes.items() if isinstance(rec.get("cwd"), str) and not Path(rec["cwd"]).exists()
    )
    if options.cross_account:
        result.reset_fields = {sid: fields for sid, fields in reset.items() if sid in plan.writes}
        source_id = str(staged.manifest.get("accountId"))
        result.source_account_cwds = sorted(sid for sid, rec in plan.writes.items() if source_id in Path(str(rec.get("cwd"))).parts)
    return result, [f"{target.key}: {w}" for w in current.warnings]


def plan_pull(paths: AppPaths, options: PullOptions, home: str | None = None) -> tuple[PullReport, dict[str, Any] | None]:
    """Work out everything ``pull`` would change, without writing.

    Args:
        paths: Resolved locations.
        options: Pull switches.
        home: This machine's home directory (defaults to ``Path.home()``).

    Returns:
        The report, and the new ``epitaxyPrefs`` if the sidebar changes.

    Raises:
        NotStagedError: If nothing is staged, or not the account asked for.
        PullError: If the options conflict, or a named account or session isn't found.
    """
    problem = options.problem()
    if problem is not None:
        raise PullError(problem)
    report = PullReport()
    staged_list, warnings = load_staged(paths.staging_dir)
    report.warnings.extend(warnings)
    if not staged_list:
        msg = f"Nothing staged in {paths.staging_dir}. Run 'push' on the source machine first, then make sure claude-sync has pulled."
        raise NotStagedError(msg)

    targets = find_index_dirs(paths.sessions_root)
    transcripts = transcript_ids(paths.projects_dir, paths.staging_dir)
    # A few chosen sessions shouldn't bring the whole sidebar layout with them.
    sync_sidebar = options.sync_sidebar and not options.only
    prefs = load_epitaxy_prefs(paths.desktop_config) if sync_sidebar else None
    new_prefs = prefs
    my_home = home or str(Path.home())

    for staged, target in _pair_accounts(options, staged_list, targets):
        if target is None:
            report.warnings.append(
                f"No index folder on this machine matches {staged.key}; "
                "open Claude.app once while signed in to the same account, then retry."
            )
            continue
        _remap(staged, my_home)
        result, warnings = _plan_index(paths, options, staged, target, transcripts)
        report.warnings.extend(warnings)
        report.results.append(result)

        if new_prefs is not None and staged.sidebar is not None:
            keep_ids = set(result.plan.kept_target_only) | set(result.forged)
            if options.cross_account:
                keep_ids |= _other_account_sessions(target, targets)
            new_prefs = sidebar.merge(staged.sidebar, new_prefs, target.key, keep_ids)

    if sync_sidebar and prefs is None:
        report.warnings.append(f"Couldn't read {paths.desktop_config}; sidebar sections and pins not merged")
    report.sidebar_changed = new_prefs is not None and new_prefs != prefs
    return report, (new_prefs if report.sidebar_changed else None)


def run_pull(paths: AppPaths, options: PullOptions, home: str | None = None) -> PullReport:
    """Plan the pull and, unless it's a dry run, back up and write it.

    Args:
        paths: Resolved locations.
        options: Pull switches.
        home: This machine's home directory (defaults to ``Path.home()``).

    Returns:
        The report.
    """
    report, new_prefs = plan_pull(paths, options, home)
    if options.dry_run or not report.has_changes:
        return report
    targets = [r.target for r in report.results]
    report.backup_path = backup(targets, paths.desktop_config, paths.backup_dir)
    for result in report.results:
        apply_plan(result.target.path, result.plan)
    if new_prefs is not None:
        write_epitaxy_prefs(paths.desktop_config, new_prefs)
    return report
