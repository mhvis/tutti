from abc import ABCMeta
import time
from typing import Dict
from uuid import UUID

from django.conf import settings
from requests import HTTPError

from sync.aad.graph import GraphUser, GraphGroup, Graph


EXTENSION_RETRY_DELAYS = (1, 2, 4, 8, 16, 32, 64, 128)


def retry_not_found(call):
    """Retries a Graph call after 404 errors while an object replicates."""
    for delay in EXTENSION_RETRY_DELAYS:
        try:
            return call()
        except HTTPError as error:
            if error.response is None or error.response.status_code != 404:
                raise
            time.sleep(delay)
    return call()


def add_extension_with_retry(graph: Graph, resource: str, extension: Dict):
    """Adds an extension, retrying 404 errors while Graph replicates the object."""
    retry_not_found(lambda: graph.add_extension(resource, extension))


def get_conflicting_user_id(error: HTTPError):
    """Returns the user ID in a Graph immutable-ID conflict response, if present."""
    if error.response is None:
        return None
    try:
        details = error.response.json()['error'].get('details', [])
    except (KeyError, ValueError):
        return None
    for detail in details:
        target = detail.get('target', '')
        if detail.get('code') != 'ConflictingObjects' or not target.startswith('User_'):
            continue
        user_id = target.removeprefix('User_')
        try:
            UUID(user_id)
        except ValueError:
            continue
        return user_id
    return None


class SyncOperation:
    """Operation to be applied in Azure Active Directory."""

    def __str__(self) -> str:
        return repr(self)

    def apply(self, graph: Graph):
        raise NotImplementedError


class CreateUserOperation(SyncOperation):
    """Create a new user.

    Also adds a license for the user.
    """

    def __init__(self, user: GraphUser):
        self.user = user

    def apply(self, graph: Graph):
        """Creates the user with extension data and assigns the license."""
        try:
            user_id = graph.create_user(self.user)
        except HTTPError as error:
            conflicting_user_id = get_conflicting_user_id(error)
            if conflicting_user_id is None:
                raise
            if graph.get_deleted_user_immutable_id(conflicting_user_id) != self.user.immutable_id:
                raise
            user_id = graph.restore_deleted_user(conflicting_user_id)
            existing_user = retry_not_found(lambda: graph.get_user(user_id))
            if existing_user.immutable_id != self.user.immutable_id:
                raise RuntimeError('Microsoft Graph user {} has a conflicting immutable ID'.format(
                    existing_user.user_principal_name))
            if existing_user.extension is None:
                add_extension_with_retry(graph, 'users/{}/extensions'.format(existing_user.directory_id),
                                         self.user.extension)
            elif existing_user.extension.get('tuttiId') != self.user.extension['tuttiId']:
                raise RuntimeError('Microsoft Graph user {} has a conflicting Tutti extension'.format(
                    existing_user.user_principal_name))
            user_id = existing_user.directory_id
        else:
            add_extension_with_retry(graph, 'users/{}/extensions'.format(user_id), self.user.extension)

        if settings.GRAPH_LICENSE_SKU_ID:
            # Assign Microsoft 365 license
            graph.assign_license(user_id=user_id, sku_id=settings.GRAPH_LICENSE_SKU_ID)

    def __repr__(self):
        return "CreateUser({})".format(repr(self.user))


class DeleteUserOperation(SyncOperation):
    def __init__(self, user: GraphUser):
        self.user = user

    def __repr__(self) -> str:
        return "DeleteUser({})".format(self.user.user_principal_name)

    def apply(self, graph: Graph):
        graph.delete_user(self.user.directory_id)


class UpdateUserOperation(SyncOperation):
    def __init__(self, user: GraphUser, changes: Dict):
        self.user = user
        self.changes = changes

    def __repr__(self) -> str:
        return "UpdateUser({}, {})".format(self.user.user_principal_name, repr(self.changes))

    def apply(self, graph: Graph):
        graph.update_user(self.user.directory_id, self.changes)


class CreateGroupOperation(SyncOperation):
    def __init__(self, group: GraphGroup):
        self.group = group

    def __repr__(self) -> str:
        return "CreateGroup({})".format(repr(self.group))

    def apply(self, graph: Graph):
        group_id = graph.create_group(self.group)
        add_extension_with_retry(graph, 'groups/{}/extensions'.format(group_id), self.group.extension)


class DeleteGroupOperation(SyncOperation):
    def __init__(self, group: GraphGroup) -> None:
        self.group = group

    def apply(self, graph: Graph):
        graph.delete_group(self.group.directory_id)

    def __repr__(self) -> str:
        return "DeleteGroup({})".format(self.group.display_name)


class UpdateGroupOperation(SyncOperation):
    def __init__(self, group: GraphGroup, changes: Dict) -> None:
        self.group = group
        self.changes = changes

    def apply(self, graph: Graph):
        graph.update_group(self.group.directory_id, self.changes)

    def __repr__(self) -> str:
        return "UpdateGroup({}, {})".format(self.group.display_name, self.changes)


class BaseGroupMemberOperation(SyncOperation, metaclass=ABCMeta):
    def __init__(self, group: GraphGroup, user: GraphUser):
        self.group = group
        self.user = user


class AddGroupMemberOperation(BaseGroupMemberOperation):
    def __repr__(self) -> str:
        return "AddGroupMember({}, {})".format(self.group.display_name, self.user.user_principal_name)

    def apply(self, graph: Graph):
        try:
            graph.add_group_member(self.group.directory_id, self.user.directory_id)
        except HTTPError as error:
            # Adding an existing reference is the desired final state. Graph
            # can return stale membership data shortly after a previous sync.
            if not is_existing_member_error(error):
                raise


class RemoveGroupMemberOperation(BaseGroupMemberOperation):
    def __repr__(self) -> str:
        return "RemoveGroupMember({}, {})".format(self.group.display_name, self.user.user_principal_name)

    def apply(self, graph: Graph):
        try:
            graph.remove_group_member(self.group.directory_id, self.user.directory_id)
        except HTTPError as error:
            # Deleting an absent reference is likewise already complete.
            if not is_missing_member_error(error):
                raise


def is_existing_member_error(error: HTTPError) -> bool:
    """Whether Graph rejected an add because the membership already exists."""
    if error.response is None or error.response.status_code != 400:
        return False
    try:
        graph_error = error.response.json()['error']
    except (KeyError, ValueError):
        return False
    return graph_error.get('code') == 'Request_BadRequest' and 'added object references already exist' in graph_error.get('message', '').lower()


def is_missing_member_error(error: HTTPError) -> bool:
    """Whether Graph rejected a delete because the membership is absent."""
    if error.response is None:
        return False
    if error.response.status_code == 404:
        return True
    if error.response.status_code != 400:
        return False
    try:
        graph_error = error.response.json()['error']
    except (KeyError, ValueError):
        return False
    code = graph_error.get('code')
    message = graph_error.get('message', '').lower()
    return code == 'Request_BadRequest' and 'removed object references do not exist' in message
