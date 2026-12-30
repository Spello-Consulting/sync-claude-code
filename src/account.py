"""Prepare session records for a different Claude account.

``pull`` normally copies records untouched. When the target belongs to another
account, some fields refer to things that exist only in the source account:
connectors, cloud environments and remote-control links. Their meaning is
inferred from their names and contents, because the app's schema isn't
documented, so they're reset rather than carried across.
"""

from index import Record

# Reset to an empty list, which is what records made by ``forge.py`` hold.
EMPTIED_FIELDS = ("remoteMcpServersConfig",)
REMOVED_FIELDS = ("enabledMcpTools", "envScopeId", "startedFromEnvironmentId", "bridgeSessionIds")


def reset_account_fields(record: Record) -> tuple[Record, list[str]]:
    """Copy a record without the fields that belong to its original account.

    Args:
        record: The source record (not modified).

    Returns:
        The new record, and the names of the fields that held something and were reset.
    """
    out = dict(record)
    reset: list[str] = []
    for key in EMPTIED_FIELDS:
        if out.get(key):
            reset.append(key)
        if key in out:
            out[key] = []
    for key in REMOVED_FIELDS:
        if out.pop(key, None):
            reset.append(key)
    return out, reset
