"""End-to-end tests for ``pull --from-account --to-account``."""

import json
import shutil

import pytest
from helpers import (
    make_paths,
    read_json,
    rec,
    sid,
    write_desktop_config,
    write_index,
    write_transcripts,
)

import main
from export import stage
from paths import find_index_dirs
from pull import NotStagedError, PullError, PullOptions, run_pull

OLD = "old/org1"
NEW = "new/org2"
SECTIONS = {"sections": [{"id": "work", "kind": "custom", "name": "Work"}]}
OTHER_SECTIONS = {"sections": [{"id": "x", "kind": "custom", "name": "Mine"}]}


def options(**extra):
    return PullOptions(from_account=OLD, to_account=NEW, **extra)


def snapshot(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def mac(tmp_path):
    """One Mac holding the old account's sessions, staged, and an almost empty new account.

    Both accounts are on the same machine so that tests can check the old one is
    never touched.

    Returns:
        The machine's paths.
    """
    paths = make_paths(tmp_path / "m")
    records = [
        rec(1, title="Renamed", titleSource="user", prior=[7], remoteMcpServersConfig=[{"uuid": "u"}], envScopeId="e"),
        rec(2),
        rec(3, cwd="/scratch/old/org1/s"),
    ]
    write_index(paths, records, archived=[sid(2)], acct="old", org="org1")
    write_index(paths, [rec(50)], acct="new", org="org2")
    write_transcripts(paths, [1, 2, 3, 7, 50])
    prefs = {"dframe-code-sections": {OLD: SECTIONS, "other/org": OTHER_SECTIONS}, "dframe-local-slice": {"pinnedOrder": [sid(1)]}}
    write_desktop_config(paths, prefs)
    old = [i for i in find_index_dirs(paths.sessions_root) if i.key == OLD]
    stage(old, paths.staging_dir, paths.claude_dir, paths.desktop_config, "1")
    return paths


def test_copies_to_new_account_and_leaves_old_untouched(mac):
    old_before = snapshot(mac.sessions_root / "old")
    transcripts_before = snapshot(mac.projects_dir)

    report = run_pull(mac, options())

    new = mac.sessions_root / "new" / "org2"
    assert {p.stem for p in new.glob("local_*.json")} == {sid(1), sid(2), sid(3), sid(50)}
    moved = read_json(new / f"{sid(1)}.json")
    assert moved["title"] == "Renamed"
    assert moved["priorCliSessionIds"]
    assert moved["remoteMcpServersConfig"] == []
    assert "envScopeId" not in moved
    assert read_json(new / "archived-sessions.idx")["archived"] == [sid(2)]
    assert snapshot(mac.sessions_root / "old") == old_before
    assert snapshot(mac.projects_dir) == transcripts_before

    result = report.results[0]
    assert set(result.reset_fields) == {sid(1)}
    assert result.source_account_cwds == [sid(3)]
    # The path is reported, not rewritten: the transcript's folder name depends on it.
    assert read_json(new / f"{sid(3)}.json")["cwd"] == "/scratch/old/org1/s"


def test_sections_land_under_new_account_only(mac):
    run_pull(mac, options())
    sections = read_json(mac.desktop_config)["preferences"]["epitaxyPrefs"]["dframe-code-sections"]
    assert sections == {OLD: SECTIONS, NEW: SECTIONS, "other/org": OTHER_SECTIONS}


def test_pins_of_other_accounts_are_kept(mac):
    write_index(mac, [rec(70)], acct="third", org="org3")
    data = read_json(mac.desktop_config)
    data["preferences"]["epitaxyPrefs"]["dframe-local-slice"]["pinnedOrder"] = [sid(70), sid(50)]
    mac.desktop_config.write_text(json.dumps(data), encoding="utf-8")

    run_pull(mac, options())

    pinned = read_json(mac.desktop_config)["preferences"]["epitaxyPrefs"]["dframe-local-slice"]["pinnedOrder"]
    assert pinned == [sid(1), sid(70), sid(50)]


def test_second_run_changes_nothing(mac):
    run_pull(mac, options())
    assert not run_pull(mac, options()).has_changes


def test_session_continued_in_new_account_is_not_overwritten(mac):
    run_pull(mac, options())
    path = mac.sessions_root / "new" / "org2" / f"{sid(1)}.json"
    continued = {**read_json(path), "title": "Continued", "lastActivityAt": 9000}
    path.write_text(json.dumps(continued), encoding="utf-8")

    report = run_pull(mac, options())

    assert report.results[0].plan.kept_target_newer == [sid(1)]
    assert read_json(path)["title"] == "Continued"


def test_only_copies_named_sessions_and_skips_sidebar(mac):
    config_before = mac.desktop_config.read_bytes()
    report = run_pull(mac, options(only=frozenset({sid(2)})))
    new = mac.sessions_root / "new" / "org2"
    assert {p.stem for p in new.glob("local_*.json")} == {sid(2), sid(50)}
    assert read_json(new / "archived-sessions.idx")["archived"] == [sid(2)]
    assert mac.desktop_config.read_bytes() == config_before
    assert report.sidebar_changed is False


def test_only_then_everything(mac):
    run_pull(mac, options(only=frozenset({sid(2)})))
    report = run_pull(mac, options())
    assert report.results[0].plan.added == [sid(1), sid(3)]
    assert report.results[0].plan.unchanged == [sid(2)]


def test_only_with_unknown_session_is_an_error(mac):
    before = snapshot(mac.sessions_root)
    with pytest.raises(PullError, match=sid(99)):
        run_pull(mac, options(only=frozenset({sid(1), sid(99)})))
    assert snapshot(mac.sessions_root) == before


def test_other_staged_accounts_are_ignored(mac):
    write_index(mac, [rec(80)], acct="third", org="org3")
    write_transcripts(mac, [80])
    stage([i for i in find_index_dirs(mac.sessions_root) if i.key != NEW], mac.staging_dir, mac.claude_dir, mac.desktop_config, "1")
    report = run_pull(mac, options())
    assert [r.staged.key for r in report.results] == [OLD]
    assert not (mac.sessions_root / "new" / "org2" / f"{sid(80)}.json").exists()


def test_source_not_staged(mac):
    with pytest.raises(NotStagedError, match="nope/org isn't staged"):
        run_pull(mac, PullOptions(from_account="nope/org", to_account=NEW))


@pytest.mark.parametrize("to_account", ["missing/org", "other/org2"])
def test_target_must_match_exactly_and_is_never_created(mac, to_account):
    # "other/org2" shares its org ID with the new account; an ordinary pull would accept that.
    before = snapshot(mac.sessions_root)
    with pytest.raises(PullError, match="No index folder on this machine"):
        run_pull(mac, PullOptions(from_account=OLD, to_account=to_account))
    assert snapshot(mac.sessions_root) == before
    assert not (mac.sessions_root / to_account).exists()


@pytest.mark.parametrize(
    ("switches", "message"),
    [
        ({"from_account": OLD}, "given together"),
        ({"to_account": NEW}, "given together"),
        ({"from_account": OLD, "to_account": OLD}, "the same"),
        ({"from_account": OLD, "to_account": NEW, "mirror": True}, "--mirror"),
        ({"from_account": OLD, "to_account": NEW, "forge_orphans": True}, "--forge-orphans"),
        ({"only": frozenset({sid(1)})}, "--only needs"),
    ],
)
def test_conflicting_options_are_refused(mac, switches, message):
    before = snapshot(mac.sessions_root)
    with pytest.raises(PullError, match=message):
        run_pull(mac, PullOptions(**switches))
    assert snapshot(mac.sessions_root) == before


# Command line


@pytest.fixture
def cli(mac, tmp_path, mocker):
    """The CLI pointed at the simulated Mac, with Claude.app closed and claude-sync mocked.

    Returns:
        A function that runs ``pull`` with extra arguments, and the claude-sync mock.
    """
    mocker.patch("main.app_paths", return_value=mac)
    mocker.patch("main.claude_app_running", return_value=False)
    sync = mocker.patch("main.ClaudeSync")
    cfg = tmp_path / "config.yaml"
    shutil.copy(main.Path(main.__file__).parent.parent / "configs" / "development.yaml", cfg)
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("logs/logfile.log", str(tmp_path / "log.txt")), encoding="utf-8")

    def run(*args):
        return main.main(["pull", *args, "--config", str(cfg)])

    run.config = cfg
    return run, sync


def test_cli_dry_run_lists_session_ids(cli, mac, capsys):
    run, sync = cli
    before = snapshot(mac.sessions_root)
    assert run("--from-account", OLD, "--to-account", NEW, "--dry-run") == 0
    out = capsys.readouterr().out
    assert sid(1) in out
    assert "renamed" in out
    assert "several transcripts" in out
    assert snapshot(mac.sessions_root) == before
    sync.assert_not_called()


def test_cli_copies_only_named_sessions(cli, mac):
    run, _ = cli
    assert run("--from-account", OLD, "--to-account", NEW, "--only", sid(1), "--only", sid(3), "--no-sync") == 0
    assert {p.stem for p in (mac.sessions_root / "new" / "org2").glob("local_*.json")} == {sid(1), sid(3), sid(50)}


def test_cli_refuses_bad_combination_before_running_claude_sync(cli):
    run, sync = cli
    assert run("--from-account", OLD) == 1
    assert run("--from-account", OLD, "--to-account", NEW, "--mirror") == 1
    sync.assert_not_called()


@pytest.mark.parametrize("args", [("--from-account", "old"), ("--to-account", "../x/y"), ("--only", "../etc")])
def test_cli_rejects_malformed_values(cli, args):
    run, _ = cli
    with pytest.raises(SystemExit):
        run(*args)


def test_cli_ignores_configured_mirror_default(cli, mac):
    run, _ = cli
    run.config.write_text(run.config.read_text(encoding="utf-8").replace("Mirror: false", "Mirror: true"), encoding="utf-8")
    assert run("--from-account", OLD, "--to-account", NEW, "--no-sync") == 0
    assert (mac.sessions_root / "new" / "org2" / f"{sid(50)}.json").exists()


def test_cli_ordinary_pull_with_no_matching_account_fails(cli, mac, capsys):
    run, _ = cli
    shutil.rmtree(mac.sessions_root / "old")
    before = snapshot(mac.sessions_root)
    assert run("--no-sync") == 1
    assert "Already in sync" not in capsys.readouterr().out
    assert snapshot(mac.sessions_root) == before
