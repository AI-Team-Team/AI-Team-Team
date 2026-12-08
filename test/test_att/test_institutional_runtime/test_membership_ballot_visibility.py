"""Current-team queries project only the ballots the viewer may see."""

import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from unittest.mock import patch

from ai_team_team import StatePersistenceError, StateRestoreError
from ai_team_team.core.membership import MEMBERSHIP_VOTE_MAIL
from ai_team_team.core.response import ToolResultStatus
from ai_team_team.core.tool_runtime import ToolExecutor
from ai_team_team.tool import get_default_tools
from test.async_waits import wait_for_runtime
from test.test_att.test_conversations._support import ChatTestCase


class MembershipBallotVisibilityTests(ChatTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager.config.enable_membership_voting = True

    def tools(self, actor):
        return get_default_tools(self.manager.tools_context, actor)

    async def propose(self, team, actor, **options):
        await self.manager.flush_state()
        response = await self.tools(actor)["initiate_membership_vote"](
            "add", "Reviewer", "The project needs a reviewer.", **options,
        )
        self.assertIn("successfully initiated", response)
        return response.split("'")[1]

    async def inspect(self, actor, proposal_id):
        return await self.tools(actor)["inspect_membership_vote"].invoke(proposal_id)

    async def test_live_visibility_reopens_earlier_public_ballots_and_final_tally_counts_private_votes(self):
        team = self.team()
        initiator, public_voter, private_voter, last = team.members
        proposal_id = await self.propose(team, initiator)
        initial = await self.inspect(last, proposal_id)
        self.assertTrue(initial["show_votes_during"] and initial["show_votes_after"])
        self.assertEqual(initial["participation"], {"voted": 1, "eligible": 4})

        change = self.tools(initiator)["set_membership_vote_visibility"]
        denied = await self.tools(last)["set_membership_vote_visibility"](proposal_id, show_votes_during=False)
        self.assertIn("Only the initiating Agent", denied)
        await change(proposal_id, show_votes_during=False, show_votes_after=False)
        await self.tools(public_voter)["cast_vote"](proposal_id, "Agree", rationale="Public evidence")
        private = {"vote": "Disagree", "public": False, "rationale": "Owner-only evidence"}
        await self.tools(private_voter)["cast_vote"](proposal_id, **private)
        hidden = await self.inspect(last, proposal_id)
        self.assertFalse(hidden["show_votes_during"] or hidden["show_votes_after"] or hidden["votes_visible"])
        for field in ("participation", "public_ballots", "tally"):
            self.assertNotIn(field, hidden)
        self.assertEqual((await self.inspect(private_voter, proposal_id))["own_ballot"], private)

        await change(proposal_id, show_votes_during=True)
        reopened = await self.inspect(initiator, proposal_id)
        self.assertFalse(reopened["show_votes_after"])
        self.assertEqual(reopened["participation"], {"voted": 3, "eligible": 4})
        self.assertEqual({row["voter_agent_id"] for row in reopened["public_ballots"]}, {initiator.agent_id, public_voter.agent_id})
        self.assertIn("Public evidence", json.dumps(reopened))
        self.assertNotIn("Owner-only evidence", json.dumps(reopened))

        await change(proposal_id, show_votes_during=False, show_votes_after=True)
        self.assertFalse((await self.inspect(last, proposal_id))["votes_visible"])
        self.assertIn("rejected", await self.tools(last)["cast_vote"](proposal_id, "Abstain"))
        final = await self.inspect(initiator, proposal_id)
        self.assertTrue(final["votes_visible"])
        self.assertEqual(final["tally"], {"Agree": 2, "Disagree": 1, "Abstain": 1})
        self.assertNotIn(private_voter.agent_id, json.dumps(final))
        self.assertNotIn("Owner-only evidence", json.dumps(final))
        self.assertEqual((await self.inspect(private_voter, proposal_id))["own_ballot"], private)
        self.assertIn("already closed", await change(proposal_id, show_votes_after=False))

    async def test_final_visibility_is_independent_and_at_proposal_has_an_actual_author(self):
        team = self.team()
        initiator, other, *remaining = team.members
        proposal_id = await self.propose(team, initiator, initiator_type="AT", show_votes_after=False)
        current = await self.inspect(other, proposal_id)
        self.assertTrue(current["votes_visible"])
        self.assertEqual(current["public_ballots"], [])
        denied = await self.tools(other)["set_membership_vote_visibility"](proposal_id, show_votes_after=True)
        self.assertIn("Only the initiating Agent", denied)
        result = await self.tools(initiator)["set_membership_vote_visibility"](proposal_id, show_votes_after=True)
        self.assertTrue(json.loads(result)["show_votes_after"])
        await self.tools(initiator)["set_membership_vote_visibility"](proposal_id, show_votes_after=False)
        for person in (initiator, other, *remaining):
            result = await self.tools(person)["cast_vote"](proposal_id, "Agree")
        self.assertIn("approved", result)
        self.assertNotIn("4/4", result)
        final = await self.inspect(other, proposal_id)
        self.assertTrue(final["show_votes_during"])
        self.assertFalse(final["votes_visible"])
        self.assertNotIn("tally", final)
        self.assertNotIn("public_ballots", final)
        listed = json.loads(await self.tools(other)["list_membership_votes"](active_only=False))
        self.assertEqual(listed["proposals"][0]["proposal_id"], proposal_id)
        self.assertFalse(listed["proposals"][0]["show_votes_after"])

    async def test_departure_excludes_the_old_ballot_and_final_tally_survives_new_membership(self):
        parent = self.manager.create_agent_team(self.root)
        team = self.manager.create_agent_team(parent, member_count=4, parent=parent)
        initiator, departed, next_voter, last = team.members
        proposal_id = await self.propose(team, initiator, proposed_details={"model": "fixture"})
        await self.tools(departed)["cast_vote"](proposal_id, "Agree", public=False)
        removed = await self.tools(parent.members[0])["remove_team_member"](team.team_id, departed.name)
        self.assertIn("Successfully removed", removed)
        await self.tools(next_voter)["cast_vote"](proposal_id, "Disagree")
        self.assertEqual(team.proposals[proposal_id]["status"], "active")
        self.assertEqual((await self.inspect(last, proposal_id))["participation"], {"voted": 2, "eligible": 3})
        self.assertIn(departed.agent_id, team.proposals[proposal_id]["votes"])
        self.assertIn("approved", await self.tools(last)["cast_vote"](proposal_id, "Agree"))
        self.assertEqual(len(team.members), 4)
        self.assertEqual((await self.inspect(last, proposal_id))["tally"], {"Agree": 2, "Disagree": 1, "Abstain": 0})
        stale = await ToolExecutor(team, departed, self.manager).execute(
            "inspect_membership_vote", [proposal_id], tools=team.tools,
        )
        self.assertIs(stale.status, ToolResultStatus.DENIED)
        await self.manager.load_state(self.path)
        restored = self.manager._agents_by_id[last.agent_id]
        self.assertEqual((await self.inspect(restored, proposal_id))["tally"], {"Agree": 2, "Disagree": 1, "Abstain": 0})

    async def test_complete_remaining_electorate_can_settle_without_replacing_a_ballot(self):
        parent = self.manager.create_agent_team(self.root)
        team = self.manager.create_agent_team(parent, member_count=4, parent=parent)
        initiator, second, third, departed = team.members
        proposal_id = await self.propose(team, initiator)
        await self.tools(second)["cast_vote"](proposal_id, "Agree", public=False)
        await self.tools(third)["cast_vote"](proposal_id, "Abstain")
        await self.tools(parent.members[0])["remove_team_member"](team.team_id, departed.name)
        denied = await self.tools(second)["cast_vote"](proposal_id, "Disagree", public=False)
        self.assertIn("has already voted", denied)
        settled = await self.tools(second)["cast_vote"](proposal_id, "Agree", public=False)
        self.assertIn("approved", settled)
        self.assertEqual(len(team.proposals[proposal_id]["votes"]), 3)

    async def test_queries_use_the_selected_team_even_for_a_shared_agent(self):
        first, second = self.team(), self.team()
        proposal_id = await self.propose(first, first.members[-1], show_votes_during=False)
        registry = self.manager.get_available_tools(second, self.root)
        wrong_team = await ToolExecutor(second, self.root, self.manager).execute(
            "inspect_membership_vote", [proposal_id], tools=registry,
        )
        self.assertIs(wrong_team.status, ToolResultStatus.BUSINESS_ERROR)
        personal = await ToolExecutor(None, self.root, self.manager).execute(
            "inspect_membership_vote", [proposal_id], tools=registry,
        )
        self.assertIs(personal.status, ToolResultStatus.DENIED)
        self.assertNotIn("inspect_membership_vote", self.manager.get_available_tools(None, self.root))
        self.manager.config.enable_membership_voting = False
        self.assertNotIn("inspect_membership_vote", self.manager.get_available_tools(first, self.root))
        self.assertNotIn("set_membership_vote_visibility", self.manager.get_available_tools(first, self.root))

    async def test_creation_mail_and_proposal_are_staged_together_and_rolled_back_on_failure(self):
        team = self.team()
        initiator, *voters = team.members
        await self.manager.flush_state()
        entered, release = asyncio.Event(), asyncio.Event()

        async def reject(*args, **kwargs):
            self.assertIn(team.team_id, kwargs["team_proposals"])
            entered.set()
            await release.wait()
            raise StatePersistenceError("Rejected proposal receipt")

        tool = self.tools(initiator)["initiate_membership_vote"]
        with patch.object(self.manager._records, "commit", reject):
            creating = asyncio.create_task(tool.invoke("add", "Reviewer", "Need a reviewer."))
            try:
                await wait_for_runtime(self.manager, entered.wait(), label="Proposal and mail staging")
                self.assertEqual(team.proposals, {})
                self.assertTrue(self.manager._inbox._staged_mail_ids)
                for person in voters:
                    self.assertFalse(any(mail.message_type == MEMBERSHIP_VOTE_MAIL for mail in self.manager.list_agent_inbox(person.agent_id)))
            finally:
                release.set()
                with self.assertRaisesRegex(StatePersistenceError, "Rejected proposal receipt"):
                    await creating
        self.assertEqual(team.proposals, {})
        self.assertFalse(self.manager._inbox._staged_mail_ids)
        self.assertTrue(all(mail["message_type"] != MEMBERSHIP_VOTE_MAIL for person in voters for mail in person.agent_inbox))

    async def test_overlapping_formation_snapshot_retains_the_accepted_voting_email(self):
        team = self.team()
        initiator, recipient, *_ = team.members
        await self.manager.flush_state()
        entered, release = threading.Event(), threading.Event()
        store = self.manager._persistence._store(self.path)
        write = store.write

        def slow(snapshot, **kwargs):
            if snapshot.get("proposals", {}).get(team.team_id):
                entered.set()
                if not release.wait(30):
                    raise TimeoutError("The membership writer was not released.")
            return write(snapshot, **kwargs)

        tool = self.tools(initiator)["initiate_membership_vote"]
        with patch.object(store, "write", slow):
            creating = asyncio.create_task(tool.invoke("add", "Reviewer", "Need a reviewer."))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 20))
                formation = self.manager.create_agent_team(self.root, existing_members=[recipient], member_configs={
                    "Researcher": {"model": "fixture"}, "Developer": {"model": "fixture"},
                })
            finally:
                release.set()
                await creating
        await self.manager.flush_state()
        await self.manager.load_state(self.path)
        mail = self.manager.list_agent_inbox(recipient.agent_id)
        self.assertTrue(any(item.message_type == MEMBERSHIP_VOTE_MAIL for item in mail))
        self.assertTrue(any(item.payload.get("request_id") == formation.request_id for item in mail))

    async def test_restore_keeps_visibility_and_private_ballots_and_rejects_malformed_settings(self):
        team = self.team()
        initiator, voter, *_ = team.members
        proposal_id = await self.propose(team, initiator, show_votes_during=False)
        await self.tools(voter)["cast_vote"](proposal_id, "Disagree", public=False, rationale="Retained owner note")
        before = await self.inspect(voter, proposal_id)
        await self.manager.load_state(self.path)
        restored = self.manager._agents_by_id[voter.agent_id]
        self.assertEqual(await self.inspect(restored, proposal_id), before)
        self.assertEqual(self.manager._agents_by_id[voter.agent_id].agent_id, voter.agent_id)
        self.assertTrue(any(mail.payload.get("proposal_id") == proposal_id for mail in self.manager.list_agent_inbox(restored.agent_id)))
        with closing(sqlite3.connect(self.path)) as connection:
            (details,) = connection.execute("SELECT proposed_details FROM team_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
        invalid = json.loads(details)
        invalid["ballot_visibility"]["show_votes_during"] = "false"
        missing = json.loads(details)
        del missing["ballot_visibility"]
        for candidate, error in ((invalid, "invalid ballot visibility"), (missing, "invalid proposal reference")):
            with self.subTest(error=error):
                with closing(sqlite3.connect(self.path)) as connection:
                    connection.execute("UPDATE team_proposals SET proposed_details=? WHERE proposal_id=?",
                                       (json.dumps(candidate), proposal_id))
                    connection.commit()
                with self.assertRaisesRegex(StateRestoreError, error):
                    await self.manager.load_state(self.path)
                self.assertIs(self.manager._agents_by_id[voter.agent_id], restored)
                self.assertEqual(await self.inspect(restored, proposal_id), before)

    async def test_restore_rejects_approved_proposals_without_the_recorded_majority(self):
        team = self.team()
        initiator, second, third, private_voter = team.members
        proposal_id = await self.propose(team, initiator, proposed_details={"model": "fixture"})
        for voter in (second, third):
            await self.tools(voter)["cast_vote"].invoke(proposal_id, "Agree")
        outcome = await self.tools(private_voter)["cast_vote"].invoke(proposal_id, "Abstain", public=False)
        self.assertIn("approved", outcome)
        expected = await self.inspect(initiator, proposal_id)
        self.assertEqual(expected["tally"], {"Agree": 3, "Disagree": 0, "Abstain": 1})

        with closing(sqlite3.connect(self.path)) as connection:
            (original,) = connection.execute(
                "SELECT proposed_details FROM team_proposals WHERE proposal_id=?", (proposal_id,),
            ).fetchone()
            for voters, error in (([], "invalid final tally"),
                                  ([initiator.agent_id, private_voter.agent_id], "required final tally majority")):
                with self.subTest(voters=voters):
                    details = json.loads(original)
                    details["final_tally_voter_ids"] = voters
                    connection.execute("UPDATE team_proposals SET proposed_details=? WHERE proposal_id=?",
                                       (json.dumps(details), proposal_id))
                    connection.commit()
                    with self.assertRaisesRegex(StateRestoreError, error):
                        await self.manager.load_state(self.path)
                    self.assertIs(self.manager.teams[team.team_id], team)
                    self.assertEqual(await self.inspect(initiator, proposal_id), expected)
