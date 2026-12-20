from collections.abc import Sequence
from typing import Protocol

from app.domain.session.models import SessionEntry
from app.domain.session.repository import SessionRepository


class SnapshotStore(Protocol):
    async def remove_for_entries(self, session_id: str, entry_ids: set[str]) -> None: ...
    async def remove_for_session(self, session_id: str) -> None: ...
def subtree_ids(entries: Sequence[SessionEntry], root_id: str, *, include_root: bool) -> set[str]:
    children: dict[str | None, list[str]] = {}
    for e in entries:
        children.setdefault(e.parent_id, []).append(e.id)
    ids, stack = set(), list(children.get(root_id, [])) + ([root_id] if include_root else [])
    while stack:
        node = stack.pop()
        if node not in ids:
            ids.add(node)
            stack.extend(children.get(node, []))
    return ids
class ContentRemoval:
    def __init__(self, repository: SessionRepository) -> None:
        self._repository, self._snapshots = repository, None
    def attach_snapshots(self, snapshots: SnapshotStore) -> None:
        self._snapshots = snapshots
    async def remove_content(self, session_id: str, target_id: str, entries: list[SessionEntry], *, include_target: bool) -> None:
        if not (deleted_ids := subtree_ids(entries, target_id, include_root=include_target)):
            return
        await self._repository.defer_foreign_keys()
        if self._snapshots is not None:
            await self._snapshots.remove_for_entries(session_id, deleted_ids)
        runs = await self._repository.list_runs(session_id)
        by_run: dict[str, list[SessionEntry]] = {}
        for e in entries:
            if e.run_id is not None:
                by_run.setdefault(e.run_id, []).append(e)
        runs_to_del, runs_to_fix = [], []
        for run in runs:
            if run.request_entry_id not in deleted_ids and run.last_entry_id not in deleted_ids:
                continue
            if not (retained := [e for e in by_run.get(run.id, []) if e.id not in deleted_ids]):
                runs_to_del.append(run)
                continue
            parents = {e.parent_id for e in retained}
            deepest = max((e for e in retained if e.id not in parents), key=lambda i: (i.created_at, i.id))
            runs_to_fix.append((run, deepest.id))
        del_run_ids = {r.id for r in runs_to_del}
        del_steering = {s.id for r in runs for s in await self._repository.list_steering(session_id, r.id) if s.run_id in del_run_ids or s.entry_id in deleted_ids}
        ops_to_del = [op for op in await self._repository.list_operations(session_id) if op.run_id in del_run_ids or (op.steering_id is not None and op.steering_id in del_steering)]
        if ops_to_del:
            await self._repository.delete_operations([op.operation_id for op in ops_to_del])
            for op in ops_to_del:
                await self._repository.insert_operation_invalidation(op.operation_id, session_id)
        if del_steering:
            await self._repository.delete_steering(session_id, sorted(del_steering))
        for run, new_last in runs_to_fix:
            await self._repository.update_run(run.model_copy(update={"last_entry_id": new_last}))
        if del_run_ids:
            await self._repository.delete_runs(session_id, sorted(del_run_ids))
        await self._repository.delete_entries(session_id, sorted(deleted_ids))
