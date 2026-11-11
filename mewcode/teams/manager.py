from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any
from mewcode.locking import DEFAULT_LOCK_TIMEOUT, SidecarLock, state_ownership_lock

from mewcode.path_security import ensure_no_link_components, ensure_secure_directory
from mewcode.teams.backend_detect import detect_backend
from mewcode.teams.mailbox import Mailbox, create_message, consume_messages
from mewcode.teams.models import (
    AgentTeam,
    BackendType,
    TeammateInfo,
    TeammateState,
    resolve_team_dir,
    unique_team_name,
)
from mewcode.teams.progress import TeammateProgress
from mewcode.teams.registry import AgentNameRegistry
from mewcode.teams.shared_task import SharedTaskStore
from mewcode.teams.spawn_inprocess import InProcessTeammateHandle

log = logging.getLogger(__name__)


class TeamError(Exception):
    pass


class TeamManager:
    def __init__(self, worktree_manager: Any = None, trace_manager: Any = None) -> None:
        self._teams: dict[str, AgentTeam] = {}
        self._task_stores: dict[str, SharedTaskStore] = {}
        self._mailboxes: dict[str, Mailbox] = {}
        self._inprocess_handles: dict[str, InProcessTeammateHandle] = {}
        self._pane_ids: dict[str, str] = {}  # agent_id -> pane_id (tmux/iterm2)
        self._detected_backend: BackendType | None = None
        self._worktree_manager = worktree_manager
        self._trace_manager = trace_manager
        self._teammate_team_map: dict[str, str] = {}  # agent_id -> team_name
        self._ownerships: dict[str, SidecarLock] = {}

    def has_live_panes(self) -> bool:
        return any(
            member.is_reachable and member.backend_type != BackendType.IN_PROCESS.value
            for team in self._teams.values() for member in team.members
        )

    def detect_backend(
        self,
        teammate_mode: str = "",
        is_interactive: bool = True,
    ) -> BackendType:
        if self._detected_backend is None:
            self._detected_backend = detect_backend(teammate_mode, is_interactive)
        return self._detected_backend

    def create_team(
        self,
        name: str,
        lead_agent_id: str,
        description: str = "",
        teammate_mode: str = "",
        is_interactive: bool = True,
    ) -> AgentTeam:
        backend = self.detect_backend(teammate_mode, is_interactive)
        while True:
            slug = unique_team_name(name)
            team_dir = resolve_team_dir(slug)
            try:
                ownership = state_ownership_lock(team_dir / "config.json", timeout=0).acquire()
            except TimeoutError:
                # Reserve the next name without touching another owner's team.
                name = slug + "-2"
                continue
            if team_dir.exists():
                ownership.close()
                continue
            break
        try:
            return self._create_owned(slug, team_dir, ownership, lead_agent_id, description, backend)
        except BaseException:
            ownership.close()
            raise

    def _create_owned(
        self, slug: str, team_dir: Path, ownership: SidecarLock,
        lead_agent_id: str, description: str, backend: BackendType,
    ) -> AgentTeam:
        ensure_secure_directory(team_dir, root=Path.home())

        config_path = str(team_dir / "config.json")
        team = AgentTeam(
            name=slug,
            lead_agent_id=lead_agent_id,
            config_path=config_path,
            description=description,
            _ownership=ownership,
        )
        team.save()

        task_store = SharedTaskStore(team_dir / "tasks.json")
        task_store.init_empty()

        mailbox_dir = team_dir / "mailbox"
        ensure_secure_directory(mailbox_dir, root=Path.home())
        mailbox = Mailbox(mailbox_dir)

        self._teams[slug] = team
        self._task_stores[slug] = task_store
        self._mailboxes[slug] = mailbox
        self._ownerships[slug] = ownership

        log.info("Created team '%s' at %s (backend=%s)", slug, team_dir, backend.value)
        return team

    def get_team(
        self, name: str, *, recover_orphans: bool = True
    ) -> AgentTeam | None:
        if name in self._teams:
            return self._teams[name]
        team_dir = resolve_team_dir(name)
        config_path = team_dir / "config.json"
        if config_path.exists():
            ownership = None
            if recover_orphans:
                try:
                    ownership = state_ownership_lock(config_path, timeout=DEFAULT_LOCK_TIMEOUT).acquire()
                except TimeoutError as error:
                    raise TeamError(f"Team '{name}' is owned by another manager") from error
            try:
                team = AgentTeam.load(str(config_path), ownership=ownership)
            except BaseException:
                if ownership is not None:
                    ownership.close()
                raise
            changed = False
            for member in team.members:
                self._teammate_team_map[member.agent_id] = name
                AgentNameRegistry.instance().register(member.name, member.agent_id)
                if recover_orphans and member.is_reachable:
                    member.set_state(TeammateState.ORPHANED)
                    changed = True
                if member.backend_handle:
                    self._pane_ids[member.agent_id] = member.backend_handle
            if changed:
                try:
                    team.save()
                except BaseException:
                    if ownership is not None:
                        ownership.close()
                    raise
            self._teams[name] = team
            if ownership is not None:
                self._ownerships[name] = ownership
            return team
        return None

    @staticmethod
    def _require_owner(team: AgentTeam) -> None:
        if team._read_only:
            raise TeamError("Read-only team manager cannot modify or delete the team")
        if team._ownership is not None:
            team._ownership.assert_owned()

    def get_task_store(self, team_name: str) -> SharedTaskStore | None:
        if team_name in self._task_stores:
            return self._task_stores[team_name]
        team_dir = resolve_team_dir(team_name)
        tasks_path = team_dir / "tasks.json"
        if tasks_path.exists():
            store = SharedTaskStore(tasks_path)
            self._task_stores[team_name] = store
            return store
        return None

    def get_mailbox(self, team_name: str) -> Mailbox | None:
        if team_name in self._mailboxes:
            return self._mailboxes[team_name]
        team_dir = resolve_team_dir(team_name)
        mailbox_dir = team_dir / "mailbox"
        if mailbox_dir.exists():
            mailbox = Mailbox(mailbox_dir)
            self._mailboxes[team_name] = mailbox
            return mailbox
        return None

    def resolve_recipient(self, team_name: str, name_or_id: str) -> str | None:
        """Resolve a recipient without consulting identities from other teams."""
        team = self.get_team(team_name)
        if team is None:
            return None
        if name_or_id in {"lead", team.lead_agent_id}:
            return team.lead_agent_id
        member = team.get_member(name_or_id)
        return member.agent_id if member is not None else None

    def register_member(
        self,
        team_name: str,
        member: TeammateInfo,
    ) -> None:
        team = self.get_team(team_name)
        if team is None:
            raise TeamError(f"Team '{team_name}' not found")
        self._require_owner(team)
        team.add_member(member)
        team.save()

        AgentNameRegistry.instance().register(member.name, member.agent_id)
        self._teammate_team_map[member.agent_id] = team_name
        log.info(
            "Registered member '%s' (agent=%s) in team '%s'",
            member.name,
            member.agent_id,
            team_name,
        )

    def set_member_idle(self, team_name: str, member_name: str) -> None:
        team = self.get_team(team_name)
        if team is None:
            return
        self._require_owner(team)
        if team.set_member_state(member_name, TeammateState.IDLE):
            team.save()

    def set_member_running(self, agent_id: str) -> None:
        resolved = self._member_for_agent(agent_id)
        if resolved is None:
            return
        team, member = resolved
        member.set_state(TeammateState.RUNNING)
        member.last_heartbeat = time.time()
        team.save()

    def on_teammate_turn_completed(
        self,
        agent_id: str,
        result: str,
        *,
        turn_name: str = "",
    ) -> None:
        resolved = self._member_for_agent(agent_id)
        if resolved is None:
            return
        team, member = resolved
        member.set_state(TeammateState.IDLE)
        member.current_turn_id = ""
        member.last_heartbeat = time.time()
        team.save()
        self._write_teammate_event(
            team,
            member,
            event_type="turn_completed",
            result=result,
            summary=f"{turn_name or member.name} completed",
        )

    def on_teammate_failed(self, agent_id: str, error: str) -> None:
        resolved = self._member_for_agent(agent_id)
        if resolved is None:
            return
        team, member = resolved
        member.set_state(TeammateState.FAILED)
        member.current_turn_id = ""
        member.last_heartbeat = time.time()
        team.save()
        self._write_teammate_event(
            team,
            member,
            event_type="turn_failed",
            result=error,
            summary=f"{member.name} failed",
        )

    def on_teammate_stopped(self, agent_id: str) -> None:
        resolved = self._member_for_agent(agent_id)
        if resolved is None:
            return
        team, member = resolved
        member.set_state(TeammateState.STOPPED)
        member.current_turn_id = ""
        member.last_heartbeat = time.time()
        team.save()

    def _member_for_agent(
        self, agent_id: str
    ) -> tuple[AgentTeam, TeammateInfo] | None:
        team_name = self.get_team_for_teammate(agent_id)
        if team_name is None:
            return None
        team = self.get_team(team_name)
        if team is None:
            return None
        member = team.get_member(agent_id)
        if member is None:
            return None
        self._require_owner(team)
        return team, member

    def _write_teammate_event(
        self,
        team: AgentTeam,
        member: TeammateInfo,
        *,
        event_type: str,
        result: str,
        summary: str,
    ) -> None:
        mailbox = self.get_mailbox(team.name)
        if mailbox is None:
            return
        mailbox.write(
            team.lead_agent_id,
            create_message(
                from_agent=member.name,
                to_agent=team.lead_agent_id,
                content=result,
                summary=summary,
                message_type="teammate_event",
                metadata={
                    "event_type": event_type,
                    "agent_id": member.agent_id,
                    "result": result,
                },
            ),
        )

    def register_inprocess_handle(
        self, agent_id: str, handle: InProcessTeammateHandle | Any
    ) -> None:
        self._inprocess_handles[agent_id] = handle

    def register_pane_id(self, agent_id: str, pane_id: str) -> None:
        self._pane_ids[agent_id] = pane_id
        resolved = self._member_for_agent(agent_id)
        if resolved is not None:
            team, member = resolved
            member.backend_handle = pane_id
            team.save()

    def get_pane_id(self, agent_id: str) -> str | None:
        return self._pane_ids.get(agent_id)

    async def delete_team(self, team_name: str) -> None:
        team = self.get_team(team_name)
        if team is None:
            raise TeamError(f"Team '{team_name}' not found")
        self._require_owner(team)

        active = team.active_members()
        if active:
            names = ", ".join(m.name for m in active)
            raise TeamError(f"Cannot delete team: active members: {names}")

        dirty: list[str] = []
        for member in team.members:
            if member.worktree_path and not await self._worktree_is_clean(
                member.worktree_path
            ):
                dirty.append(member.name)
        if dirty:
            raise TeamError(
                "Cannot delete team: worktrees have changes or new commits: "
                + ", ".join(dirty)
            )

        for member in list(team.members):
            await self._stop_member(team, member)

        for member in list(team.members):
            if member.worktree_path and not await self._cleanup_worktree(
                member.worktree_path
            ):
                raise TeamError(
                    f"Cannot delete team: worktree cleanup failed: {member.name}"
                )
            if member.worktree_path:
                member.worktree_path = ""
                team.save()

        team_dir = resolve_team_dir(team_name)
        try:
            self._remove_dir(team_dir)
        except (OSError, ValueError) as error:
            raise TeamError(f"Cannot delete team directory: {error}") from error

        for member in team.members:
            AgentNameRegistry.instance().unregister(member.name)
            self._inprocess_handles.pop(member.agent_id, None)
            self._pane_ids.pop(member.agent_id, None)
            self._teammate_team_map.pop(member.agent_id, None)
            if self._trace_manager:
                self._trace_manager.remove(member.agent_id)

        self._teams.pop(team_name, None)
        self._task_stores.pop(team_name, None)
        self._mailboxes.pop(team_name, None)
        ownership = self._ownerships.pop(team_name, None)
        team._read_only = True
        team._ownership = None
        if ownership is not None:
            ownership.close()

        log.info("Deleted team '%s'", team_name)

    def close(self) -> None:
        """Release configuration ownership even when a team cannot be deleted."""
        for name, ownership in list(self._ownerships.items()):
            team = self._teams.get(name)
            if team is not None:
                team._read_only = True
                team._ownership = None
            ownership.close()
        self._ownerships.clear()
        self._teams.clear()

    def get_team_for_teammate(self, agent_id: str) -> str | None:
        if agent_id in self._teammate_team_map:
            return self._teammate_team_map[agent_id]
        for name, team in self._teams.items():
            for m in team.members:
                if m.agent_id == agent_id:
                    return name
        return None

    def drain_lead_mailbox(self) -> list[str]:
        notes: list[str] = []
        for team_name in list(self._teams.keys()):
            team = self.get_team(team_name)
            if team is None or team._read_only:
                continue
            mailbox = self.get_mailbox(team_name)
            if mailbox is None:
                continue
            with consume_messages(mailbox, team.lead_agent_id) as msgs:
                if not msgs:
                    continue
                parts = [f'<team-notification team="{team_name}">']
                for m in msgs:
                    if m.message_type == "teammate_event":
                        self._apply_teammate_event(team, m.metadata)
                        result = str(m.metadata.get("result", m.content))
                        event_type = str(m.metadata.get("event_type", "teammate_event"))
                        parts.append(
                            f"from={m.from_agent} event={event_type}: {result}"
                        )
                    else:
                        parts.append(f"from={m.from_agent}: {m.content}")
                parts.append("</team-notification>")
                notes.append("\n".join(parts))
        return notes

    def _apply_teammate_event(
        self, team: AgentTeam, metadata: dict[str, Any]
    ) -> None:
        agent_id = str(metadata.get("agent_id", ""))
        member = team.get_member(agent_id)
        if member is None:
            return
        event_type = str(metadata.get("event_type", ""))
        state = {
            "ready": TeammateState.IDLE,
            "turn_started": TeammateState.RUNNING,
            "turn_completed": TeammateState.IDLE,
            "turn_failed": TeammateState.FAILED,
            "worker_stopped": TeammateState.STOPPED,
        }.get(event_type)
        if state is None:
            return
        member.set_state(state)
        member.last_heartbeat = time.time()
        if state is not TeammateState.RUNNING:
            member.current_turn_id = ""
        team.save()

    def get_all_teammate_progress(self) -> list[TeammateProgress]:
        """Collect progress objects attached to every registered teammate."""
        results: list[TeammateProgress] = []
        for team in self._teams.values():
            for member in team.members:
                if hasattr(member, "progress") and member.progress is not None:
                    results.append(member.progress)
        return results

    def on_teammate_completed(self, agent_id: str) -> None:
        self.on_teammate_stopped(agent_id)

    def has_running_members(self) -> bool:
        return any(member.is_busy for team in self._teams.values() for member in team.members)

    async def _stop_member(
        self, team: AgentTeam, member: TeammateInfo
    ) -> None:
        if member.state in {TeammateState.STOPPED, TeammateState.FAILED}:
            self._clear_member_runtime_handle(member)
            member.set_state(TeammateState.STOPPED)
            team.save()
            return
        handle = self._inprocess_handles.get(member.agent_id)
        pane_id = self._pane_ids.get(member.agent_id) or member.backend_handle
        if handle is not None:
            member.set_state(TeammateState.STOPPING)
            team.save()
            cancel = getattr(handle, "cancel", None)
            if callable(cancel):
                cancel()
            for _ in range(300):
                if getattr(handle, "status", "stopped") != "running":
                    break
                await asyncio.sleep(0.01)
            else:
                raise TeamError(f"Cannot terminate teammate: {member.name}")
        if pane_id and not self._kill_pane(pane_id, member.backend_type):
            raise TeamError(f"Cannot terminate teammate pane: {member.name}")
        self._clear_member_runtime_handle(member)
        member.set_state(TeammateState.STOPPED)
        team.save()

    def _clear_member_runtime_handle(self, member: TeammateInfo) -> None:
        self._inprocess_handles.pop(member.agent_id, None)
        self._pane_ids.pop(member.agent_id, None)
        member.backend_handle = ""

    async def stop_teammate(self, agent_id: str) -> TeammateInfo:
        resolved = self._member_for_agent(agent_id)
        if resolved is None:
            raise TeamError(f"Teammate '{agent_id}' not found")
        team, member = resolved
        await self._stop_member(team, member)
        return member

    def _kill_pane(self, pane_id: str, backend_type: str) -> bool:
        try:
            if backend_type == BackendType.TMUX.value:
                from mewcode.teams.spawn_tmux import kill_pane

                kill_pane(pane_id)
                return True
            if backend_type == BackendType.ITERM2.value:
                from mewcode.teams.spawn_iterm2 import kill_session

                kill_session(pane_id)
                return True
            return False
        except Exception as e:  # noqa: BLE001 - cleanup must fail closed
            log.warning("Failed to kill pane %s: %s", pane_id, e)
            return False

    async def _worktree_is_clean(self, worktree_path: str) -> bool:
        if self._worktree_manager is None:
            log.warning(
                "Preserving worktree because its manager is unavailable: %s",
                worktree_path,
            )
            return False

        try:
            _managed, changes = await self._worktree_manager.inspect_changes(
                Path(worktree_path).name,
                expected_path=worktree_path,
            )
        except Exception as error:  # noqa: BLE001 - cleanup must fail closed
            log.warning(
                "Preserving worktree because its status cannot be inspected: %s: %s",
                worktree_path,
                error,
            )
            return False

        if changes.status == "unknown":
            log.warning(
                "Preserving worktree because its status is unknown: %s: %s",
                worktree_path,
                changes.inspection_error,
            )
            return False
        return changes.status == "clean"

    async def _cleanup_worktree(self, worktree_path: str) -> bool:
        if self._worktree_manager is None:
            log.warning(
                "Preserving worktree because its manager is unavailable: %s",
                worktree_path,
            )
            return False
        try:
            await self._worktree_manager.remove(
                Path(worktree_path).name,
                force=False,
            )
            return True
        except Exception as e:
            log.warning("Worktree removal failed for %s: %s", worktree_path, e)
            return False

    def _remove_dir(self, path: Path) -> None:
        import shutil

        if not path.exists():
            return
        ensure_no_link_components(path, root=Path.home(), allow_missing=False)
        shutil.rmtree(path)
        if path.exists():
            raise OSError(f"directory still exists after removal: {path}")
