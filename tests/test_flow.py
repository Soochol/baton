from __future__ import annotations

import unittest

from baton.flow import (
    ChangeStage,
    CheckPRChecks,
    ChecksArtifact,
    CompleteMerged,
    CreateWorktree,
    DecisionPlan,
    EnterShipWait,
    EscalateHuman,
    ImplArtifact,
    LaunchWorker,
    PublishPR,
    ReviewArtifact,
    ReviewFinding,
    RunState,
    RunVerify,
    SendToWorker,
    TicketView,
    VerifyArtifact,
    Wait,
    WorkerState,
    next_action,
    plan_decision,
)


class FlowTest(unittest.TestCase):
    def test_ready_creates_worktree(self) -> None:
        ticket = TicketView(number=12, labels=["baton:ready"])
        action = next_action(ticket, RunState(worktree_exists=False))
        self.assertEqual(action, CreateWorktree(branch="h/12", next_stage="baton:impl"))

    def test_ready_idempotent_when_worktree_exists(self) -> None:
        ticket = TicketView(number=12, labels=["baton:ready"])
        action = next_action(ticket, RunState(worktree_exists=True))
        self.assertEqual(action, ChangeStage(next_stage="baton:impl"))

    def test_impl_launches_worker_when_absent(self) -> None:
        ticket = TicketView(number=12, labels=["baton:impl"])
        action = next_action(ticket, RunState(worktree_exists=True))
        self.assertEqual(action, LaunchWorker(role="implementer"))

    def test_impl_waits_when_newly_launched_without_status_or_idle(self) -> None:
        ticket = TicketView(number=12, labels=["baton:impl"])
        for status in (None, "idle"):
            state = RunState(
                worktree_exists=True,
                impl_worker=WorkerState(exists=True, live=True, status=status, turn=0, sent_turn=0),
            )
            self.assertEqual(
                next_action(ticket, state),
                Wait(lead_status="working", reason="구현자 턴 진행 대기 중"),
            )

    def test_impl_waits_while_working(self) -> None:
        ticket = TicketView(number=12, labels=["baton:impl"])
        state = RunState(
            worktree_exists=True,
            impl_worker=WorkerState(exists=True, live=True, status="working", turn=1, sent_turn=0),
        )
        action = next_action(ticket, state)
        self.assertEqual(action, Wait(lead_status="working", reason="구현자 작업 중"))

    def test_impl_publishes_pr_when_clean_and_impl_matches_head(self) -> None:
        sha = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        ticket = TicketView(number=12, labels=["baton:impl"])
        state = RunState(
            worktree_exists=True,
            worktree_head=sha,
            worktree_dirty=False,
            impl_worker=WorkerState(exists=True, live=True, status="done", turn=1, sent_turn=0),
            impl_artifact=ImplArtifact(head=sha, title="기능 추가", summary="요약"),
        )
        self.assertEqual(
            next_action(ticket, state),
            PublishPR(branch="h/12", head=sha, title="기능 추가", summary="요약", next_stage="baton:verify"),
        )

    def test_impl_nudges_when_worktree_has_uncommitted_changes(self) -> None:
        sha = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        ticket = TicketView(number=12, labels=["baton:impl"])
        state = RunState(
            worktree_exists=True,
            worktree_head=sha,
            worktree_dirty=True,
            impl_worker=WorkerState(exists=True, live=True, status="done", turn=1, sent_turn=0),
            impl_artifact=ImplArtifact(head=sha, title="기능 추가", summary="요약"),
            nudge_count=0,
        )
        self.assertEqual(next_action(ticket, state), SendToWorker(role="implementer", kind="nudge"))

    def test_impl_transitions_to_verify_when_pr_already_open_at_same_head(self) -> None:
        sha = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        ticket = TicketView(
            number=12,
            labels=["baton:impl"],
            pr_head=sha,
            pr_url="https://github.com/o/r/pull/3",
            pr_state="OPEN",
        )
        state = RunState(
            worktree_exists=True,
            worktree_head=sha,
            worktree_dirty=False,
            impl_worker=WorkerState(exists=True, live=True, status="done", turn=1, sent_turn=0),
            impl_artifact=ImplArtifact(head=sha, title="기능 추가", summary="done"),
        )
        action = next_action(ticket, state)
        self.assertEqual(action, ChangeStage(next_stage="baton:verify"))

    def test_impl_nudges_once_when_turn_advanced_without_impl_json(self) -> None:
        ticket = TicketView(number=12, labels=["baton:impl"])
        state = RunState(
            worktree_exists=True,
            impl_worker=WorkerState(exists=True, live=True, status="done", turn=1, sent_turn=0),
            nudge_count=0,
        )
        self.assertEqual(next_action(ticket, state), SendToWorker(role="implementer", kind="nudge"))

    def test_impl_waits_after_nudge_until_turn_advances(self) -> None:
        ticket = TicketView(number=12, labels=["baton:impl"])
        state = RunState(
            worktree_exists=True,
            impl_worker=WorkerState(exists=True, live=True, status="done", turn=1, sent_turn=1),
            nudge_count=1,
        )
        self.assertEqual(next_action(ticket, state), Wait(lead_status="working", reason="구현자 턴 진행 대기 중"))

    def test_impl_escalates_human_when_stopped_again_after_nudge(self) -> None:
        ticket = TicketView(number=12, labels=["baton:impl"])
        state = RunState(
            worktree_exists=True,
            impl_worker=WorkerState(exists=True, live=False, status=None, turn=1, sent_turn=1),
            nudge_count=1,
        )
        action = next_action(ticket, state)
        self.assertIsInstance(action, EscalateHuman)

    def test_impl_in_update_base_retries_once_then_escalates(self) -> None:
        ticket = TicketView(number=12, labels=["baton:impl"])
        worker = WorkerState(exists=True, live=False, status=None, turn=1, sent_turn=1)
        act1 = next_action(
            ticket,
            RunState(worktree_exists=True, impl_worker=worker, nudge_count=1, in_update_base=True, base_updates=0),
        )
        self.assertEqual(act1, SendToWorker(role="implementer", kind="update_base", next_stage="baton:impl", archive_impl=True))
        act2 = next_action(
            ticket,
            RunState(worktree_exists=True, impl_worker=worker, nudge_count=1, in_update_base=True, base_updates=1),
        )
        self.assertIsInstance(act2, EscalateHuman)

    def test_verify_runs_when_no_result_for_head(self) -> None:
        ticket = TicketView(number=12, labels=["baton:verify"])
        state = RunState(worktree_exists=True, worktree_head="deadbeef1234")
        self.assertEqual(next_action(ticket, state), RunVerify(head="deadbeef1234"))

    def test_verify_waits_when_verify_worker_live(self) -> None:
        ticket = TicketView(number=12, labels=["baton:verify"])
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            verify_worker=WorkerState(exists=True, live=True, status=None),
        )
        self.assertEqual(next_action(ticket, state), Wait(lead_status="working", reason="검증 실행 중"))

    def test_verify_transitions_to_review_on_pass(self) -> None:
        ticket = TicketView(number=12, labels=["baton:verify"])
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            verify_artifact=VerifyArtifact(head="deadbeef1234", passed=True),
        )
        self.assertEqual(next_action(ticket, state), ChangeStage(next_stage="baton:review"))

    def test_verify_skips_review_on_pass_after_clean_base_merge(self) -> None:
        ticket = TicketView(number=12, labels=["baton:verify"], pr_url="https://github.com/o/r/pull/3")
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            verify_artifact=VerifyArtifact(head="deadbeef1234", passed=True),
            skip_review_after_verify=True,
        )
        self.assertEqual(
            next_action(ticket, state),
            EnterShipWait(pr_url="https://github.com/o/r/pull/3", reason="PR 준비됨"),
        )

    def test_verify_bounces_back_under_two_bounces(self) -> None:
        ticket = TicketView(number=12, labels=["baton:verify"])
        for bounces in (0, 1):
            state = RunState(
                worktree_exists=True,
                worktree_head="deadbeef1234",
                verify_artifact=VerifyArtifact(head="deadbeef1234", passed=False, failed_command="pytest"),
                verify_bounces=bounces,
            )
            self.assertEqual(
                next_action(ticket, state),
                SendToWorker(role="implementer", kind="verify_failed", next_stage="baton:impl", archive_impl=True),
            )

    def test_verify_timeout_escalates_human_instead_of_bounce(self) -> None:
        ticket = TicketView(number=12, labels=["baton:verify"])
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            verify_artifact=VerifyArtifact(head="deadbeef1234", passed=False, failed_command="pytest", timed_out=True),
            verify_bounces=0,
        )
        self.assertIsInstance(next_action(ticket, state), EscalateHuman)

    def test_verify_escalates_human_at_two_bounces(self) -> None:
        ticket = TicketView(number=12, labels=["baton:verify"])
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            verify_artifact=VerifyArtifact(head="deadbeef1234", passed=False, failed_command="pytest"),
            verify_bounces=2,
        )
        self.assertIsInstance(next_action(ticket, state), EscalateHuman)

    def test_verify_in_update_base_retries_once_then_escalates(self) -> None:
        ticket = TicketView(number=12, labels=["baton:verify"])
        art = VerifyArtifact(head="deadbeef1234", passed=False, failed_command="pytest")
        act1 = next_action(
            ticket,
            RunState(worktree_exists=True, worktree_head="deadbeef1234", verify_artifact=art, in_update_base=True, base_updates=0),
        )
        self.assertEqual(act1, SendToWorker(role="implementer", kind="verify_failed", next_stage="baton:impl", archive_impl=True))
        act2 = next_action(
            ticket,
            RunState(worktree_exists=True, worktree_head="deadbeef1234", verify_artifact=art, in_update_base=True, base_updates=1),
        )
        self.assertIsInstance(act2, EscalateHuman)

    def test_review_launches_reviewer_when_absent(self) -> None:
        ticket = TicketView(number=12, labels=["baton:review"])
        state = RunState(worktree_exists=True, worktree_head="deadbeef1234")
        self.assertEqual(next_action(ticket, state), LaunchWorker(role="reviewer"))

    def test_review_waits_when_newly_launched_without_status(self) -> None:
        ticket = TicketView(number=12, labels=["baton:review"])
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            review_worker=WorkerState(exists=True, live=True, status=None, turn=0, sent_turn=0),
        )
        self.assertEqual(
            next_action(ticket, state),
            Wait(lead_status="working", reason="리뷰어 턴 진행 대기 중"),
        )

    def test_review_ignores_artifact_from_different_head(self) -> None:
        ticket = TicketView(number=12, labels=["baton:review"])
        state = RunState(
            worktree_exists=True,
            worktree_head="newhead1234",
            review_artifact=ReviewArtifact(findings=[], head="oldhead1234"),
        )
        self.assertEqual(next_action(ticket, state), LaunchWorker(role="reviewer"))

    def test_review_bounces_on_high_finding_when_zero_bounces(self) -> None:
        ticket = TicketView(number=12, labels=["baton:review"])
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            review_artifact=ReviewArtifact(
                findings=[ReviewFinding(severity="high", file="a.py", summary="bug")],
                head="deadbeef1234",
            ),
            review_bounces=0,
        )
        self.assertEqual(
            next_action(ticket, state),
            SendToWorker(role="implementer", kind="review_findings", next_stage="baton:impl", archive_impl=True),
        )

    def test_review_escalates_on_high_finding_after_one_bounce(self) -> None:
        ticket = TicketView(number=12, labels=["baton:review"])
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            review_artifact=ReviewArtifact(
                findings=[ReviewFinding(severity="high", file="a.py", summary="bug")],
                head="deadbeef1234",
            ),
            review_bounces=1,
        )
        self.assertIsInstance(next_action(ticket, state), EscalateHuman)

    def test_review_enters_ship_wait_when_no_high_findings(self) -> None:
        ticket = TicketView(number=12, labels=["baton:review"], pr_url="https://github.com/o/r/pull/3")
        state = RunState(
            worktree_exists=True,
            worktree_head="deadbeef1234",
            review_artifact=ReviewArtifact(
                findings=[ReviewFinding(severity="medium", file="a.py", summary="nit")],
                head="deadbeef1234",
            ),
        )
        self.assertEqual(
            next_action(ticket, state),
            EnterShipWait(pr_url="https://github.com/o/r/pull/3", reason="PR 준비됨"),
        )

    def test_ship_wait_states(self) -> None:
        self.assertEqual(
            next_action(TicketView(12, ["baton:ship-wait", "baton:needs-you"], pr_state="OPEN", pr_mergeable="MERGEABLE"), RunState()),
            Wait(lead_status="blocked", reason="baton:ship-wait 머지 대기 중"),
        )
        self.assertEqual(
            next_action(TicketView(12, ["baton:ship-wait", "baton:needs-you"], pr_state="OPEN", pr_mergeable="UNKNOWN"), RunState()),
            Wait(lead_status="blocked", reason="baton:ship-wait 머지 대기 중"),
        )
        self.assertEqual(
            next_action(
                TicketView(12, ["baton:ship-wait", "baton:needs-you"], pr_state="OPEN", pr_mergeable="CONFLICTING"),
                RunState(base_updates=0),
            ),
            SendToWorker(role="implementer", kind="update_base", next_stage="baton:impl", archive_impl=True),
        )
        self.assertEqual(
            next_action(
                TicketView(12, ["baton:ship-wait", "baton:needs-you"], pr_state="OPEN", pr_mergeable="CONFLICTING"),
                RunState(base_updates=1),
            ),
            SendToWorker(role="implementer", kind="update_base", next_stage="baton:impl", archive_impl=True),
        )
        self.assertEqual(
            next_action(
                TicketView(12, ["baton:ship-wait", "baton:needs-you"], pr_state="OPEN", pr_mergeable="CONFLICTING"),
                RunState(base_updates=2),
            ),
            EscalateHuman(reason="기본 브랜치와 충돌합니다"),
        )
        self.assertEqual(
            next_action(
                TicketView(12, ["baton:ship-wait", "baton:needs-you"], pr_url="https://github.com/o/r/pull/3", pr_state="MERGED", pr_merge_commit="abc999"),
                RunState(),
            ),
            CompleteMerged(pr_url="https://github.com/o/r/pull/3", merge_commit="abc999"),
        )
        self.assertIsInstance(
            next_action(TicketView(12, ["baton:ship-wait", "baton:needs-you"], pr_state="CLOSED"), RunState()),
            EscalateHuman,
        )

    def test_worker_blocked_or_error_blocks_lead(self) -> None:
        for status in ("blocked", "error"):
            ticket = TicketView(number=12, labels=["baton:impl"])
            state = RunState(
                worktree_exists=True,
                impl_worker=WorkerState(exists=True, live=True, status=status),
            )
            action = next_action(ticket, state)
            self.assertIsInstance(action, Wait)
            assert isinstance(action, Wait)
            self.assertEqual(action.lead_status, "blocked")

    def test_stage_timeouts_escalate_to_human(self) -> None:
        self.assertIsInstance(
            next_action(TicketView(1, ["baton:impl"]), RunState(worktree_exists=True, stage_elapsed_seconds=90 * 60 + 1)),
            EscalateHuman,
        )
        self.assertIsInstance(
            next_action(TicketView(1, ["baton:verify"]), RunState(worktree_exists=True, stage_elapsed_seconds=30 * 60 + 1)),
            EscalateHuman,
        )
        # Custom verify_timeout_seconds extends local verify budget
        self.assertEqual(
            next_action(
                TicketView(1, ["baton:verify"]),
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_timeout_seconds=60 * 60,
                    stage_elapsed_seconds=45 * 60,
                ),
            ),
            RunVerify(head="aaa1111"),
        )
        esc_60 = next_action(
            TicketView(1, ["baton:verify"]),
            RunState(
                worktree_exists=True,
                worktree_head="aaa1111",
                verify_timeout_seconds=60 * 60,
                stage_elapsed_seconds=60 * 60 + 1,
            ),
        )
        self.assertIsInstance(esc_60, EscalateHuman)
        assert isinstance(esc_60, EscalateHuman)
        self.assertIn("60분", esc_60.reason)
        # checks_elapsed_seconds is excluded from baton:verify local verify timeout calculation
        self.assertEqual(
            next_action(
                TicketView(1, ["baton:verify"]),
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_timeout_seconds=30 * 60,
                    checks_elapsed_seconds=40 * 60,
                    stage_elapsed_seconds=65 * 60,
                ),
            ),
            RunVerify(head="aaa1111"),
        )
        self.assertIsInstance(
            next_action(TicketView(1, ["baton:review"]), RunState(worktree_exists=True, stage_elapsed_seconds=20 * 60 + 1)),
            EscalateHuman,
        )

    def test_human_label_waits_blocked(self) -> None:
        action = next_action(TicketView(1, ["baton:impl", "baton:human", "baton:needs-you"]), RunState())
        self.assertEqual(action, Wait(lead_status="blocked", reason="baton:human 대기 중"))

    def test_multiple_stage_labels_escalate(self) -> None:
        action = next_action(TicketView(1, ["baton:impl", "baton:verify"]), RunState())
        self.assertIsInstance(action, EscalateHuman)

    def test_verify_with_required_checks(self) -> None:
        ticket = TicketView(1, ["baton:verify"], pr_url="https://github.com/o/r/pull/1")
        passed_verify = VerifyArtifact(head="aaa1111", passed=True)

        # checks_required=True waits for GitHub checks even if local verify passed >30m into stage
        self.assertEqual(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_timeout_seconds=45 * 60,
                    checks_elapsed_seconds=100.0,
                    stage_elapsed_seconds=31 * 60,
                ),
            ),
            CheckPRChecks(head="aaa1111"),
        )

        # checks passed -> baton:review (or EnterShipWait when skip_review_after_verify)
        self.assertEqual(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_artifact=ChecksArtifact(head="aaa1111", passed=True),
                ),
            ),
            ChangeStage(next_stage="baton:review"),
        )
        self.assertEqual(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_artifact=ChecksArtifact(head="aaa1111", passed=True),
                    skip_review_after_verify=True,
                ),
            ),
            EnterShipWait(pr_url="https://github.com/o/r/pull/1", reason="PR 준비됨"),
        )

        # checks failed -> bounces sharing verify_bounces limit 2
        failed_checks = ChecksArtifact(head="aaa1111", passed=False, failed=["ci-ok"])
        self.assertEqual(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_artifact=failed_checks,
                    verify_bounces=1,
                ),
            ),
            SendToWorker(role="implementer", kind="checks_failed", next_stage="baton:impl", archive_impl=True),
        )
        self.assertIsInstance(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_artifact=failed_checks,
                    verify_bounces=2,
                ),
            ),
            EscalateHuman,
        )

        # update_base shares base_updates limit
        self.assertEqual(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_artifact=failed_checks,
                    in_update_base=True,
                    base_updates=0,
                ),
            ),
            SendToWorker(role="implementer", kind="checks_failed", next_stage="baton:impl", archive_impl=True),
        )
        self.assertIsInstance(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_artifact=failed_checks,
                    in_update_base=True,
                    base_updates=1,
                ),
            ),
            EscalateHuman,
        )

        # checks timeout escalates
        self.assertIsInstance(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_timeout_seconds=30 * 60,
                    checks_elapsed_seconds=30 * 60 + 1,
                ),
            ),
            EscalateHuman,
        )

        # M1: already passed checks wins even if checks_elapsed_seconds exceeded timeout
        self.assertEqual(
            next_action(
                ticket,
                RunState(
                    worktree_exists=True,
                    worktree_head="aaa1111",
                    verify_artifact=passed_verify,
                    checks_required=True,
                    checks_artifact=ChecksArtifact(head="aaa1111", passed=True),
                    checks_timeout_seconds=30 * 60,
                    checks_elapsed_seconds=30 * 60 + 1,
                ),
            ),
            ChangeStage(next_stage="baton:review"),
        )

    def test_decision_mode_worker_blocked_escalates_immediately(self) -> None:
        for stage, state_kw in (
            ("baton:impl", {"impl_worker": WorkerState(exists=True, live=True, status="blocked")}),
            ("baton:verify", {"verify_worker": WorkerState(exists=True, live=True, status="blocked")}),
            ("baton:review", {"review_worker": WorkerState(exists=True, live=True, status="error")}),
        ):
            ticket = TicketView(12, [stage])
            script_act = next_action(ticket, RunState(worktree_exists=True, decision_mode=False, **state_kw))
            self.assertIsInstance(script_act, Wait)
            assert isinstance(script_act, Wait)
            self.assertEqual(script_act.lead_status, "blocked")

            dec_act = next_action(ticket, RunState(worktree_exists=True, decision_mode=True, **state_kw))
            self.assertIsInstance(dec_act, EscalateHuman)
            assert isinstance(dec_act, EscalateHuman)
            self.assertEqual(dec_act.kind, "worker_blocked")

    def test_escalate_human_kinds_cover_all_reasons(self) -> None:
        sha = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
        cases: list[tuple[TicketView, RunState, str]] = [
            (TicketView(1, ["baton:impl", "baton:verify"]), RunState(), "invalid_stage"),
            (TicketView(1, []), RunState(), "invalid_stage"),
            (TicketView(1, ["baton:ship-wait"], pr_state="CLOSED"), RunState(), "pr_closed"),
            (
                TicketView(1, ["baton:ship-wait"], pr_state="OPEN", pr_mergeable="CONFLICTING"),
                RunState(base_updates=2),
                "base_update_failed",
            ),
            (
                TicketView(1, ["baton:impl"]),
                RunState(worktree_exists=True, stage_elapsed_seconds=90 * 60 + 1),
                "stage_timeout",
            ),
            (
                TicketView(1, ["baton:impl"]),
                RunState(
                    worktree_exists=True,
                    impl_worker=WorkerState(exists=True, live=False, turn=1, sent_turn=1),
                    nudge_count=1,
                    in_update_base=True,
                    base_updates=1,
                ),
                "base_update_failed",
            ),
            (
                TicketView(1, ["baton:impl"]),
                RunState(
                    worktree_exists=True,
                    worktree_dirty=True,
                    impl_worker=WorkerState(exists=True, live=False, turn=1, sent_turn=1),
                    nudge_count=1,
                ),
                "worker_stalled",
            ),
            (
                TicketView(1, ["baton:verify"]),
                RunState(
                    worktree_exists=True,
                    worktree_head=sha,
                    verify_artifact=VerifyArtifact(head=sha, passed=False, failed_command="pytest"),
                    verify_bounces=2,
                ),
                "send_back_limit",
            ),
            (
                TicketView(1, ["baton:verify"]),
                RunState(
                    worktree_exists=True,
                    worktree_head=sha,
                    verify_artifact=VerifyArtifact(head=sha, passed=True),
                    checks_required=True,
                    checks_artifact=ChecksArtifact(head=sha, passed=False, failed=["ci"]),
                    verify_bounces=2,
                ),
                "checks_failed_limit",
            ),
            (
                TicketView(1, ["baton:verify"]),
                RunState(
                    worktree_exists=True,
                    worktree_head=sha,
                    verify_artifact=VerifyArtifact(head=sha, passed=True),
                    checks_required=True,
                    checks_timeout_seconds=1800,
                    checks_elapsed_seconds=1801,
                ),
                "checks_timeout",
            ),
            (
                TicketView(1, ["baton:review"]),
                RunState(
                    worktree_exists=True,
                    worktree_head=sha,
                    review_artifact=ReviewArtifact(
                        findings=[ReviewFinding(severity="high", file="a.py", summary="bug")],
                        head=sha,
                    ),
                    review_bounces=1,
                ),
                "review_high_limit",
            ),
            (
                TicketView(1, ["baton:review"]),
                RunState(
                    worktree_exists=True,
                    worktree_head=sha,
                    review_worker=WorkerState(exists=True, live=False, turn=1, sent_turn=1),
                    review_nudge_count=1,
                ),
                "worker_stalled",
            ),
        ]
        for ticket, state, expected_kind in cases:
            act = next_action(ticket, state)
            self.assertIsInstance(act, EscalateHuman, f"expected EscalateHuman for {expected_kind}")
            assert isinstance(act, EscalateHuman)
            self.assertEqual(act.kind, expected_kind)

    def test_plan_decision_rules(self) -> None:
        sha = "aaa111122223333"
        # Unknown choice & missing open decision
        self.assertFalse(plan_decision(TicketView(1, ["baton:impl"]), RunState(), "bogus").accepted)
        self.assertFalse(
            plan_decision(TicketView(1, ["baton:impl"]), RunState(), "send-back", has_open_decision=False).accepted
        )

        # dismiss-review: only valid in baton:review with high findings
        self.assertFalse(plan_decision(TicketView(1, ["baton:impl"]), RunState(), "dismiss-review").accepted)
        self.assertFalse(
            plan_decision(
                TicketView(1, ["baton:review"]),
                RunState(worktree_head=sha, review_artifact=ReviewArtifact(findings=[], head=sha)),
                "dismiss-review",
            ).accepted
        )
        dismiss_ok = plan_decision(
            TicketView(1, ["baton:review"]),
            RunState(
                worktree_head=sha,
                review_artifact=ReviewArtifact(
                    findings=[ReviewFinding("high", "a.py", "bug")],
                    head=sha,
                ),
            ),
            "dismiss-review",
        )
        self.assertEqual(
            dismiss_ok,
            DecisionPlan(accepted=True, choice="dismiss-review", effect="dismiss_review", next_stage="baton:ship-wait"),
        )

        # retry-checks: only valid in baton:verify with checks_required & passed local verify & checks not passed
        self.assertFalse(plan_decision(TicketView(1, ["baton:impl"]), RunState(), "retry-checks").accepted)
        self.assertFalse(
            plan_decision(
                TicketView(1, ["baton:verify"]),
                RunState(worktree_head=sha, checks_required=False),
                "retry-checks",
            ).accepted
        )
        self.assertFalse(
            plan_decision(
                TicketView(1, ["baton:verify"]),
                RunState(
                    worktree_head=sha,
                    checks_required=True,
                    verify_artifact=VerifyArtifact(head=sha, passed=False),
                ),
                "retry-checks",
            ).accepted
        )
        retry_ok = plan_decision(
            TicketView(1, ["baton:verify"]),
            RunState(
                worktree_head=sha,
                checks_required=True,
                verify_artifact=VerifyArtifact(head=sha, passed=True),
                checks_artifact=ChecksArtifact(head=sha, passed=False, failed=["ci"]),
            ),
            "retry-checks",
        )
        self.assertEqual(retry_ok, DecisionPlan(accepted=True, choice="retry-checks", effect="retry_checks"))

        # restart-worker: valid in baton:impl, baton:review, baton:verify(with worker), rejected in baton:ship-wait
        self.assertEqual(
            plan_decision(TicketView(1, ["baton:impl"]), RunState(), "restart-worker"),
            DecisionPlan(accepted=True, choice="restart-worker", effect="restart_worker", role="implementer"),
        )
        self.assertEqual(
            plan_decision(TicketView(1, ["baton:review"]), RunState(), "restart-worker"),
            DecisionPlan(accepted=True, choice="restart-worker", effect="restart_worker", role="reviewer"),
        )
        self.assertFalse(plan_decision(TicketView(1, ["baton:ship-wait"]), RunState(), "restart-worker").accepted)
        self.assertFalse(plan_decision(TicketView(1, ["baton:verify"]), RunState(), "restart-worker").accepted)
        self.assertTrue(
            plan_decision(
                TicketView(1, ["baton:verify"]),
                RunState(),
                "restart-worker",
                decision_kind="worker_blocked",
            ).accepted
        )

        # send-back: valid in baton:impl, baton:verify, baton:review(with review JSON), baton:ship-wait(CONFLICTING)
        self.assertEqual(
            plan_decision(TicketView(1, ["baton:impl"]), RunState(), "send-back"),
            DecisionPlan(
                accepted=True,
                choice="send-back",
                effect="send_back",
                role="implementer",
                next_stage="baton:impl",
                send_kind="send_back",
                archive_impl=True,
            ),
        )
        self.assertFalse(plan_decision(TicketView(1, ["baton:review"]), RunState(worktree_head=sha), "send-back").accepted)
        self.assertFalse(
            plan_decision(
                TicketView(1, ["baton:review"]),
                RunState(worktree_head=sha, review_artifact=ReviewArtifact(findings=[], head="other")),
                "send-back",
            ).accepted
        )
        self.assertEqual(
            plan_decision(
                TicketView(1, ["baton:review"]),
                RunState(
                    worktree_head=sha,
                    review_artifact=ReviewArtifact(
                        findings=[ReviewFinding("high", "a.py", "bug")],
                        head=sha,
                    ),
                ),
                "send-back",
            ),
            DecisionPlan(
                accepted=True,
                choice="send-back",
                effect="send_back",
                role="implementer",
                next_stage="baton:impl",
                send_kind="review_findings",
                archive_impl=True,
            ),
        )
        self.assertEqual(
            plan_decision(
                TicketView(1, ["baton:verify"]),
                RunState(worktree_head=sha, checks_artifact=ChecksArtifact(head=sha, passed=False, failed=["ci"])),
                "send-back",
                decision_kind="checks_failed_limit",
            ),
            DecisionPlan(
                accepted=True,
                choice="send-back",
                effect="send_back",
                role="implementer",
                next_stage="baton:impl",
                send_kind="checks_failed",
                archive_impl=True,
            ),
        )
        self.assertFalse(plan_decision(TicketView(1, ["baton:ready"]), RunState(), "send-back").accepted)
        self.assertFalse(
            plan_decision(TicketView(1, ["baton:ship-wait"], pr_state="CLOSED"), RunState(), "send-back").accepted
        )
        self.assertTrue(
            plan_decision(
                TicketView(1, ["baton:ship-wait"], pr_state="OPEN", pr_mergeable="CONFLICTING"),
                RunState(),
                "send-back",
            ).accepted
        )

        # ask-human: valid when baton:human absent
        self.assertEqual(
            plan_decision(TicketView(1, ["baton:impl"]), RunState(), "ask-human"),
            DecisionPlan(accepted=True, choice="ask-human", effect="ask_human"),
        )
        self.assertFalse(
            plan_decision(TicketView(1, ["baton:impl", "baton:human"]), RunState(), "ask-human").accepted
        )


if __name__ == "__main__":
    unittest.main()
