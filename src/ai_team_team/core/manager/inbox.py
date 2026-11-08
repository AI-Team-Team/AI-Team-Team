"""Identity-owned email delivery, read receipts, and normal-context notices."""

import asyncio
import json
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

from ..agent import Agent
from ..formation import AgentInboxMessage
from ..membership import MEMBERSHIP_VOTE_MAIL, MEMBERSHIP_VOTE_MAIL_INSTRUCTIONS


class PersonalInboxService:
    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self._read_lock = asyncio.Lock()
        self._staged_mail_ids: set[str] = set()
        self._staged_mail_owners = {}

    def notify(self, agent_id: str, message_type: str, payload: Dict[str, Any], *, message_id: Optional[str] = None, staged: bool = False, registration=None) -> str:
        self.manager._resources.check_authority()
        agent = self.manager._agents_by_id.get(agent_id)
        if registration is not None:
            if not staged or self.manager._agent_registry.pending.get(agent_id) is not registration:
                raise ValueError("Mail for a new Agent requires its own staged registration.")
            agent = registration.agent
        if agent is None:
            raise ValueError(f"Cannot notify missing Agent {agent_id!r}.")
        message = AgentInboxMessage(
            message_id=message_id or f"AIN-{uuid.uuid4().hex}",
            agent_id=agent_id,
            message_type=message_type,
            payload=dict(payload),
            created_at=self.manager._activity.clock.wall_time(),
        ).model_dump(mode="json")
        batch = self.manager._persistence_batch.get()
        provisional = batch is not None and batch.get("_provisional", False)
        with agent.inbox_lock:
            previous = next((item for item in agent.agent_inbox if item["message_id"] == message["message_id"]), None)
            if previous is not None:
                if previous["message_type"] != message_type or previous["payload"] != message["payload"]:
                    raise ValueError("A personal mail identity cannot be reused for different content.")
                return previous["message_id"]
            agent.agent_inbox.append(message)
            if provisional:
                batch.setdefault("_mail_ids", {}).setdefault(agent_id, set()).add(message["message_id"])
            if staged or provisional:
                self._staged_mail_ids.add(message["message_id"])
                self._staged_mail_owners[message["message_id"]] = self._current_task()
        return message["message_id"]

    @staticmethod
    def _current_task():
        try:
            return asyncio.current_task()
        except RuntimeError:
            return None

    def is_capturable(self, message_id):
        """Another operation's staged mail is not an arrival or snapshot source."""
        return self.is_published(message_id) or self._staged_mail_owners.get(message_id) is self._current_task()

    def is_published(self, message_id):
        return message_id not in self._staged_mail_ids or ("agent_notifications", (f"NOTICE-{message_id}",)) in self.manager._records.index

    def finish_staged(self, message_ids):
        for message_id in tuple(message_ids):
            self._staged_mail_ids.discard(message_id)
            self._staged_mail_owners.pop(message_id, None)

    def finish_provisional(self, dirty, *, accepted):
        """Finish exactly this provisional operation's newly appended mail."""
        for owner, identifiers in dirty.get("_mail_ids", {}).items():
            agent = self.manager._agents_by_id.get(owner)
            if not accepted and agent is not None:
                with agent.inbox_lock:
                    agent.agent_inbox[:] = [mail for mail in agent.agent_inbox if mail["message_id"] not in identifiers
                        or ("agent_notifications", (f"NOTICE-{mail['message_id']}",)) in self.manager._records.index]
            self.finish_staged(identifiers)

    def list(self, agent_id: str, *, unread_only: bool = True, include_staged: bool = False) -> List[AgentInboxMessage]:
        agent = self.manager._agents_by_id.get(agent_id)
        if agent is None:
            raise KeyError(f"Unknown Agent ID {agent_id!r}.")
        return self.messages(agent, unread_only=unread_only, include_staged=include_staged)

    def messages(self, agent: Agent, *, unread_only: bool, include_staged: bool) -> List[AgentInboxMessage]:
        with agent.inbox_lock:
            rows = [dict(item) for item in agent.agent_inbox
                if self.is_published(item["message_id"]) or include_staged and self.is_capturable(item["message_id"])]
        messages = [AgentInboxMessage.model_validate(row, strict=False) for row in rows]
        return [item for item in messages if item.read_at is None] if unread_only else messages

    def capture_messages(self, agent: Agent, read_times=None) -> tuple[Dict[str, Any], ...]:
        """Capture an inbox with only this operation's candidate read times."""
        read_times = read_times or {}
        with agent.inbox_lock:
            return tuple(
                {**mail, "read_at": read_times[mail["message_id"]]}
                if mail["message_id"] in read_times else dict(mail)
                for mail in agent.agent_inbox if self.is_capturable(mail["message_id"])
            )

    async def mark_read(self, agent_id: str, message_ids: Optional[Iterable[str]] = None) -> int:
        async with self._read_lock:
            self.manager._resources.check_authority()
            if self.manager._closing or self.manager._restore_in_progress:
                raise RuntimeError("ATTManager cannot change email receipts during shutdown or restore.")
            return await self._mark_read(agent_id, message_ids)

    async def _mark_read(self, agent_id: str, message_ids: Optional[Iterable[str]]) -> int:
        agent = self.manager._agents_by_id.get(agent_id)
        if agent is None:
            raise KeyError(f"Unknown Agent ID {agent_id!r}.")
        selected = set(message_ids) if message_ids is not None else None
        with agent.inbox_lock:
            receipts = {
                item["message_id"]: self.manager._activity.clock.wall_time()
                for item in agent.agent_inbox
                if self.is_published(item["message_id"]) and item.get("read_at") is None
                and (selected is None or item["message_id"] in selected)
            }
        if not receipts:
            return 0

        def validate_owner():
            if self.manager._activity.require_agent(agent_id) is not agent:
                raise PermissionError("The personal inbox owner changed before read acceptance.")

        dirty = self.manager._new_dirty_state()
        dirty["agent_inboxes"].add(agent_id)
        dirty["_agent_inbox_reads"] = {agent_id: receipts}
        await self.manager._commit_dirty_state(dirty, authority_check=validate_owner)
        return len(receipts)

    def publish_reads(self, receipts):
        """Publish exact read receipts only after the domain commit is accepted."""
        for owner, read_times in receipts.items():
            agent = self.manager._agents_by_id[owner]
            with agent.inbox_lock:
                for mail in agent.agent_inbox:
                    if mail["message_id"] in read_times and mail.get("read_at") is None:
                        mail["read_at"] = read_times[mail["message_id"]]

    def open(self, agent: Agent, message_id: str) -> Dict[str, Any]:
        """Inspects an owned email without marking it read or submitting a choice."""
        if (
            self.manager._agents_by_id.get(agent.agent_id) is not agent
            or agent.lifecycle_state != "active"
        ):
            raise PermissionError("Opening personal email requires an active registered Agent.")
        message = next(
            (
                item
                for item in self.list(agent.agent_id, unread_only=False)
                if item.message_id == message_id
            ),
            None,
        )
        if message is None:
            raise PermissionError("The email does not belong to the current Agent.")
        result = message.model_dump(mode="json")
        if message.message_type == "governance_choice_request":
            result["governance"] = self.manager._governance.inspect(
                agent, message.payload["case_id"]
            )
        elif message.message_type == MEMBERSHIP_VOTE_MAIL:
            result["system_mail"] = True
            result["instructions"] = MEMBERSHIP_VOTE_MAIL_INSTRUCTIONS
        return result

    def render(self, agent_id: str, *, limit: int = 20) -> str:
        if agent_id not in self.manager._agents_by_id:
            return ""
        visible = []
        for message in self.list(agent_id, unread_only=False):
            outstanding = (
                message.message_type == "governance_choice_request"
                and self.manager._governance.is_outstanding(
                    agent_id, message.payload.get("case_id")
                )
            )
            if message.read_at is None or outstanding:
                visible.append(message)
        if not visible:
            return ""
        lines = [
            "## PERSONAL AGENT INBOX",
            "These emails belong to your continuing Agent identity across all AgentTeams.",
        ]
        for message in visible[-limit:]:
            if message.message_type == "governance_choice_request":
                lines.append(
                    f"- You received a governance voting email `{message.message_id}` for case `{message.payload['case_id']}`. You may use `open_agent_mail` to inspect it and independently decide whether to use `submit_governance_choice`. Reading is not voting."
                )
            elif message.message_type == MEMBERSHIP_VOTE_MAIL:
                lines.append(
                    f"- You received a system email `{message.message_id}` about a membership vote. "
                    f"Use `open_agent_mail` to inspect its proposal reference. {MEMBERSHIP_VOTE_MAIL_INSTRUCTIONS}"
                )
            else:
                lines.append(
                    f"- `{message.message_id}` `{message.message_type}`: {json.dumps(message.payload, ensure_ascii=False, sort_keys=True)}"
                )
        lines.append(
            "Email read receipts and domain choices are independent. You may read without choosing or answer later; no default ballot is supplied."
        )
        return "\n".join(lines) + "\n\n"
