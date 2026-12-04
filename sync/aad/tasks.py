"""Tasks for running synchronization."""
import logging
from typing import List

from sync.aad.graph import Graph
from sync.aad.operations import SyncOperation, DeleteUserOperation, DeleteGroupOperation
from sync.aad.sync import aad_sync_objects, aad_sync_members

logger = logging.getLogger(__name__)


def apply(operations: List[SyncOperation], graph: Graph, failures: List[Exception]) -> List[SyncOperation]:
    """Applies the operations, continuing with the next one when one fails.

    Args:
        operations: The operations to apply.
        graph: The Graph API instance.
        failures: Exceptions of failed operations are appended to this list.

    Returns:
        The operations that have been applied successfully.
    """
    applied = []
    for o in operations:
        try:
            o.apply(graph)
        except Exception as e:
            logger.exception("Azure AD sync operation %s failed", o)
            e.add_note("Operation: {}".format(o))
            failures.append(e)
        else:
            applied.append(o)
    return applied


def aad_sync(apply_deletions=True) -> List[SyncOperation]:
    """Runs full sync with Azure Active Directory.

    A failing operation does not prevent the remaining operations from being
    applied. When one or more operations failed, an ExceptionGroup is raised
    after all operations have been attempted.

    Args:
        apply_deletions: If True, delete operations will be applied as well.

    Returns:
        The operations that have been applied.
    """
    graph = Graph.from_settings()
    applied = []
    failures = []
    # Sync groups and users
    object_operations = aad_sync_objects(graph)
    # Split out delete operations
    delete_ops = []
    non_delete_ops = []
    for o in object_operations:
        if isinstance(o, DeleteUserOperation) or isinstance(o, DeleteGroupOperation):
            delete_ops.append(o)
        else:
            non_delete_ops.append(o)
    applied.extend(apply(non_delete_ops, graph, failures))
    if apply_deletions:
        applied.extend(apply(delete_ops, graph, failures))
    # Sync group memberships
    membership_operations = aad_sync_members(graph)
    applied.extend(apply(membership_operations, graph, failures))
    if failures:
        raise ExceptionGroup("{} Azure AD sync operation(s) failed, applied {} other(s)".format(
            len(failures), len(applied)), failures)
    return applied
