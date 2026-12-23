"""Receipt-published approvals backed only by explicit personal ballots."""

from ..communication import (
    AgreementDirection, CommunicationAgreement, CommunicationApprovalStatus,
    CommunicationRequestStatus, route_fingerprint,
)
from ..config import _parse_communication_config
from ..decision import TeamDecisionProvider


class BrokerApprovalMixin:
    async def _claim_approval(self, request_id, principal):
        request = self.communication_requests.get(request_id)
        approval = self.communication_approvals.get(f"{request_id}:{principal.key}")
        if (request is None or approval is None
                or request.status not in {CommunicationRequestStatus.PENDING, CommunicationRequestStatus.PROCESSING}
                or approval.status not in {CommunicationApprovalStatus.PENDING, CommunicationApprovalStatus.PROCESSING}):
            return None
        # This is a local scheduling claim, not authority or a nested model call.
        return approval

    async def _process_principal_approval(self, request_id, principal):
        if await self._claim_approval(request_id, principal) is None:
            return
        request = self.communication_requests[request_id]
        outcome = await self.decision_provider.decide_principal_boolean(
            principal, request_id, self._request_prompt(request, principal), business_kind="communication"
        )
        if outcome.status != "pending":
            await self._complete_approval(request_id, principal, outcome)

    def _create_agreement_locked(self, request):
        existing = self.active_agreement_for_request(
            request.sender_team_id, request.recipient_team_id, request.direction
        )
        if existing is not None:
            return existing, set()
        replaced = ()
        if request.direction is AgreementDirection.BIDIRECTIONAL:
            pair = {request.sender_team_id, request.recipient_team_id}
            replaced = tuple(prior for prior in self.agreements.values()
                             if prior.active and {prior.source_team_id, prior.target_team_id} == pair)
        agreement = CommunicationAgreement(
            source_team_id=request.sender_team_id, target_team_id=request.recipient_team_id,
            direction=request.direction, created_from_request_id=request.request_id,
            policy_snapshot=dict(request.policy_snapshot),
            created_at=self._agreement_transition_time(replaced, request.resolved_at),
        )
        changed = {agreement.agreement_id}
        for prior in replaced:
            replacement = prior.model_copy(deep=True)
            replacement.active = False
            replacement.revoked_at = agreement.created_at
            replacement.revoke_reason = "Superseded by a bidirectional agreement."
            replacement.superseded_by_agreement_id = agreement.agreement_id
            self.agreements[prior.agreement_id] = replacement
            changed.add(prior.agreement_id)
        self.agreements[agreement.agreement_id] = agreement
        return agreement, changed

    def route_changed(self, request):
        sender = self.manager.teams.get(request.sender_team_id)
        recipient = self.manager.teams.get(request.recipient_team_id)
        if any(team is None or getattr(team, "_lifecycle_state", "active") != "active"
               for team in (sender, recipient)):
            return True
        policy = _parse_communication_config(request.policy_snapshot)
        return route_fingerprint(self.approval_path(sender, recipient, policy),
            self.approval_route_evidence(sender, recipient, policy)) != request.route_fingerprint

    def _request_resolution_time(self, request, approvals):
        approval_times = (timestamp for item in approvals for timestamp in (item.created_at, item.resolved_at))
        return self._wall_time(request.created_at, *approval_times)

    def stale_candidate(self, request, dirty):
        """Never reuse a changed route's ballots, even if it later changes back."""
        request.status = CommunicationRequestStatus.STALE
        request.decision_reason = "The relevant organizational route changed."
        approvals = self.approvals_for_request(request.request_id)
        request.resolved_at = self._request_resolution_time(request, approvals)
        for prior in approvals:
            if prior.status in {CommunicationApprovalStatus.PENDING, CommunicationApprovalStatus.PROCESSING}:
                approval = prior.model_copy(deep=True)
                approval.status = CommunicationApprovalStatus.CANCELLED
                approval.reason = "The originating route became stale."
                approval.resolved_at = request.resolved_at
                self.communication_approvals[approval.key] = approval
        dirty["communication_requests"].add(request.request_id)
        dirty["communication_approvals"].add(request.request_id)
        sender = self.manager.teams.get(request.sender_team_id)
        recipient = self.manager.teams.get(request.recipient_team_id)
        if any(team is None or getattr(team, "_lifecycle_state", "active") != "active"
               for team in (sender, recipient)):
            return None
        successor = self._new_request_locked(sender, recipient, request.initiated_by_agent_id,
            request.rationale, _parse_communication_config(request.policy_snapshot),
            supersedes_request_id=request.request_id)
        request.superseded_by_request_id = successor.request_id
        if not successor.approval_principals:
            successor.status = CommunicationRequestStatus.APPROVED
            successor.decision_reason = "Both endpoints are now explicitly independent; no authority or channel is required."
            successor.resolved_at = successor.created_at
        dirty["communication_requests"].add(successor.request_id)
        dirty["communication_approvals"].add(successor.request_id)
        return successor

    def schedule_route_review(self):
        for request in tuple(self.communication_requests.values()):
            if request.status in {CommunicationRequestStatus.PENDING, CommunicationRequestStatus.PROCESSING}:
                self._track_task(f"route:{request.request_id}", self.review_route(request.request_id))

    async def review_route(self, request_id):
        manager = self.manager
        async with self._transaction_lock, manager._governance.lock, manager._topology.transition_lock, manager._activity.lock:
            original = self.communication_requests.get(request_id)
            if (original is None or original.status not in {
                    CommunicationRequestStatus.PENDING, CommunicationRequestStatus.PROCESSING}
                    or not self.route_changed(original)):
                return
            operation_id = f"STALE-{request_id}"
            successor = None
            with self.stage() as candidate:
                request = original.model_copy(deep=True)
                self.communication_requests[request_id] = request
                dirty = manager._new_dirty_state()
                successor = self.stale_candidate(request, dirty)
                try:
                    await manager._records.commit((), dirty=dirty, broker_state=candidate, operation_id=operation_id)
                finally:
                    if operation_id in manager._records.receipts:
                        self.cancel_obsolete_cases(request_id)
                        if successor is not None:
                            self._schedule_initial_approvals(successor)

    def cancel_obsolete_cases(self, request_id):
        for case in tuple(self.manager._governance.cases.values()):
            if case.business_kind == "communication" and case.business_id == request_id and case.status == "PENDING":
                self.manager._governance.track(f"expire:{case.case_id}",
                    self.manager._governance.expire(case.case_id, "The originating request is resolved or stale."))

    def _project_approval_outcome(self, request, approval, case, outcome):
        resolved_at = self.manager._governance.case_wall_time(
            case, request.created_at, approval.created_at, approval.resolved_at)
        decided = approval.model_copy(update={
            "case_id": outcome.case_id,
            "status": CommunicationApprovalStatus.APPROVED if outcome.status == "approved" else CommunicationApprovalStatus.DENIED,
            "reason": outcome.reason,
            "resolved_at": resolved_at,
        })
        self.communication_approvals[decided.key] = decided
        self.ballots[approval.request_id] = [
            ballot for ballot in self.ballots.get(approval.request_id, ()) if ballot.principal != approval.principal
        ] + list(outcome.ballots)

    async def _complete_approval(self, request_id, principal, outcome):
        manager = self.manager
        async with self._transaction_lock, manager._governance.lock, manager._topology.transition_lock, manager._activity.lock:
            original = self.communication_requests.get(request_id)
            approval = self.communication_approvals.get(f"{request_id}:{principal.key}")
            if original is None or approval is None or original.status not in {
                    CommunicationRequestStatus.PENDING, CommunicationRequestStatus.PROCESSING}:
                return
            case = manager._governance.latest("communication", request_id, principal)
            if (case is None or case.case_id != outcome.case_id or not manager._governance.electorate_valid(case)):
                return
            outcome = TeamDecisionProvider.outcome(case)
            if outcome.status == "pending":
                return
            operation_id = f"APPROVAL-{case.case_id}"
            successor, agreement = None, None
            needs_renewal = False
            with self.stage() as candidate:
                request = original.model_copy(deep=True)
                self.communication_requests[request_id] = request
                dirty = manager._new_dirty_state()
                dirty["communication_requests"].add(request_id)
                dirty["communication_approvals"].add(request_id)
                if self.route_changed(request):
                    successor = self.stale_candidate(request, dirty)
                else:
                    self._project_approval_outcome(request, approval, case, outcome)
                    if outcome.status == "denied":
                        approvals = self.approvals_for_request(request_id)
                        request.status = CommunicationRequestStatus.DENIED
                        request.decision_reason = outcome.reason
                        request.resolved_at = self._request_resolution_time(request, approvals)
                        for other in approvals:
                            if other.status in {CommunicationApprovalStatus.PENDING, CommunicationApprovalStatus.PROCESSING}:
                                item = other.model_copy(deep=True)
                                item.status, item.reason, item.resolved_at = (
                                    CommunicationApprovalStatus.CANCELLED, "Another principal explicitly denied.", request.resolved_at)
                                self.communication_approvals[item.key] = item
                    else:
                        for item in self.approvals_for_request(request_id):
                            if item.status is not CommunicationApprovalStatus.APPROVED:
                                continue
                            voted = manager._governance.latest("communication", request_id, item.principal)
                            if voted is None or voted.status != "APPROVED" or not manager._governance.electorate_valid(voted):
                                item = item.model_copy(deep=True)
                                item.status, item.reason, item.resolved_at = CommunicationApprovalStatus.PENDING, "A new electorate case is required.", None
                                item.case_id = None
                                self.ballots[request_id] = [ballot for ballot in self.ballots.get(request_id, ())
                                    if ballot.principal != item.principal]
                                self.communication_approvals[item.key] = item
                                needs_renewal = True
                            elif item.case_id != voted.case_id:
                                # The latest ballots may already be accepted while their own finalizer waits.
                                self._project_approval_outcome(request, item, voted, TeamDecisionProvider.outcome(voted))
                        approvals = self.approvals_for_request(request_id)
                        if all(item.status is CommunicationApprovalStatus.APPROVED for item in approvals):
                            request.status = CommunicationRequestStatus.APPROVED
                            request.decision_reason = "All required principals explicitly approved."
                            request.resolved_at = self._request_resolution_time(request, approvals)
                            agreement, changed = self._create_agreement_locked(request)
                            dirty["communication_agreements"].update(changed)
                try:
                    await manager._records.commit((), dirty=dirty, broker_state=candidate, operation_id=operation_id)
                finally:
                    if operation_id in manager._records.receipts:
                        if request.status not in {CommunicationRequestStatus.PENDING, CommunicationRequestStatus.PROCESSING}:
                            self.cancel_obsolete_cases(request_id)
                        if successor is not None:
                            self._schedule_initial_approvals(successor)
                        elif needs_renewal and request.status in {
                            CommunicationRequestStatus.PENDING, CommunicationRequestStatus.PROCESSING,
                        }:
                            self._schedule_initial_approvals(request)
            manager._emit_callback("on_system_event", "communication_approval_updated",
                {"request_id": request_id, "principal": principal.model_dump(mode="json"), "status": outcome.status})
            if agreement is not None:
                manager._emit_callback("on_system_event", "communication_agreement_created",
                    {"request_id": request_id, "agreement_id": agreement.agreement_id})
