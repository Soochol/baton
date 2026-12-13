from __future__ import annotations

from dataclasses import dataclass, field

STAGE_LABELS = ("h:ready", "h:impl", "h:verify", "h:review", "h:ship-wait", "h:merged")
ACTIVE_STAGES = ("h:impl", "h:verify", "h:review")
AUX_LABELS = ("h:needs-you", "h:human", "h:followup")

STAGE_TIMEOUTS_SECONDS: dict[str, int] = {
    "h:impl": 90 * 60,
    "h:verify": 30 * 60,
    "h:review": 20 * 60,
}


def sha_matches(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    sa = a.strip().lower()
    sb = b.strip().lower()
    if sa == sb:
        return True
    return min(len(sa), len(sb)) >= 7 and (sa.startswith(sb) or sb.startswith(sa))


def all_stages(labels: list[str] | tuple[str, ...]) -> list[str]:
    return [label for label in STAGE_LABELS if label in labels]


def current_stage(labels: list[str] | tuple[str, ...]) -> str | None:
    stages = all_stages(labels)
    return stages[0] if stages else None


@dataclass(frozen=True)
class WorkerState:
    exists: bool = False
    live: bool = False
    status: str | None = None
    turn: int | None = None
    sent_turn: int | None = None


@dataclass(frozen=True)
class ImplArtifact:
    head: str
    title: str
    summary: str = ""


@dataclass(frozen=True)
class VerifyArtifact:
    head: str
    passed: bool
    failed_command: str | None = None
    log_tail: str = ""
    timed_out: bool = False


@dataclass(frozen=True)
class ChecksArtifact:
    head: str
    passed: bool
    failed: list[str] = field(default_factory=list)
    timed_out: bool = False


@dataclass(frozen=True)
class ReviewFinding:
    severity: str
    file: str
    summary: str


@dataclass(frozen=True)
class ReviewArtifact:
    findings: list[ReviewFinding] = field(default_factory=list)
    head: str = ""


@dataclass(frozen=True)
class TicketView:
    number: int
    labels: list[str]
    pr_head: str | None = None
    pr_url: str | None = None
    pr_state: str | None = None
    pr_merge_commit: str | None = None
    pr_mergeable: str | None = None


@dataclass(frozen=True)
class RunState:
    worktree_exists: bool = False
    worktree_head: str | None = None
    worktree_dirty: bool = False
    impl_worker: WorkerState = field(default_factory=WorkerState)
    verify_worker: WorkerState = field(default_factory=WorkerState)
    review_worker: WorkerState = field(default_factory=WorkerState)
    impl_artifact: ImplArtifact | None = None
    verify_artifact: VerifyArtifact | None = None
    checks_artifact: ChecksArtifact | None = None
    review_artifact: ReviewArtifact | None = None
    nudge_count: int = 0
    review_nudge_count: int = 0
    verify_bounces: int = 0
    review_bounces: int = 0
    base_updates: int = 0
    in_update_base: bool = False
    skip_review_after_verify: bool = False
    checks_required: bool = False
    verify_timeout_seconds: int = STAGE_TIMEOUTS_SECONDS["h:verify"]
    checks_timeout_seconds: int = 30 * 60
    checks_elapsed_seconds: float = 0.0
    stage_elapsed_seconds: float = 0.0


@dataclass(frozen=True)
class Action:
    pass


@dataclass(frozen=True)
class CreateWorktree(Action):
    branch: str
    next_stage: str = "h:impl"


@dataclass(frozen=True)
class LaunchWorker(Action):
    role: str


@dataclass(frozen=True)
class SendToWorker(Action):
    role: str
    kind: str
    next_stage: str | None = None
    archive_impl: bool = False


@dataclass(frozen=True)
class PublishPR(Action):
    branch: str
    head: str
    title: str
    summary: str = ""
    next_stage: str = "h:verify"


@dataclass(frozen=True)
class RunVerify(Action):
    head: str


@dataclass(frozen=True)
class CheckPRChecks(Action):
    head: str


@dataclass(frozen=True)
class ChangeStage(Action):
    next_stage: str


@dataclass(frozen=True)
class EscalateHuman(Action):
    reason: str


@dataclass(frozen=True)
class Wait(Action):
    lead_status: str = "working"
    reason: str = ""


@dataclass(frozen=True)
class EnterShipWait(Action):
    pr_url: str | None = None
    reason: str = "PR 준비됨"


@dataclass(frozen=True)
class CompleteMerged(Action):
    pr_url: str | None = None
    merge_commit: str = ""


def _blocked_or_error(worker: WorkerState) -> bool:
    return worker.live and worker.status in ("blocked", "error")


def _worker_turn_still_pending(worker: WorkerState) -> bool:
    if not worker.live:
        return False
    if worker.status == "working":
        return True
    if worker.sent_turn is None:
        return False
    if worker.turn is None:
        return True
    return worker.turn <= worker.sent_turn


def next_action(ticket: TicketView, state: RunState) -> Action:
    if "h:human" in ticket.labels:
        return Wait(lead_status="blocked", reason="h:human 대기 중")

    stages = all_stages(ticket.labels)
    if len(stages) > 1:
        return EscalateHuman(reason=f"단계 라벨이 여러 개 붙어 있습니다: {', '.join(stages)}")

    stage = stages[0] if stages else None
    if stage == "h:merged":
        return CompleteMerged(pr_url=ticket.pr_url, merge_commit=ticket.pr_merge_commit or "")

    if stage == "h:ship-wait":
        if ticket.pr_state == "MERGED":
            return CompleteMerged(pr_url=ticket.pr_url, merge_commit=ticket.pr_merge_commit or "")
        if ticket.pr_state == "CLOSED":
            return EscalateHuman(reason="PR이 머지 없이 닫혔습니다")
        if ticket.pr_mergeable == "CONFLICTING":
            if state.base_updates < 2:
                return SendToWorker(
                    role="implementer",
                    kind="update_base",
                    next_stage="h:impl",
                    archive_impl=True,
                )
            return EscalateHuman(reason="기본 브랜치와 충돌합니다")
        return Wait(lead_status="blocked", reason="h:ship-wait 머지 대기 중")

    if stage is None:
        return EscalateHuman(reason="단계 라벨이 없습니다")

    if stage == "h:ready":
        if not state.worktree_exists:
            return CreateWorktree(branch=f"h/{ticket.number}", next_stage="h:impl")
        return ChangeStage(next_stage="h:impl")

    if stage == "h:impl":
        limit = STAGE_TIMEOUTS_SECONDS["h:impl"]
        if _blocked_or_error(state.impl_worker):
            if state.stage_elapsed_seconds > limit:
                return EscalateHuman(reason="구현 시간 상한(90분) 초과")
            return Wait(lead_status="blocked", reason=f"구현자 상태: {state.impl_worker.status}")

        if state.impl_worker.live and state.impl_worker.status == "working":
            if state.stage_elapsed_seconds > limit:
                return EscalateHuman(reason="구현 시간 상한(90분) 초과")
            return Wait(lead_status="working", reason="구현자 작업 중")

        impl_matches_head = (
            state.impl_artifact is not None
            and sha_matches(state.impl_artifact.head, state.worktree_head)
        )
        if impl_matches_head and not state.worktree_dirty:
            if sha_matches(state.worktree_head, ticket.pr_head) and ticket.pr_state == "OPEN":
                return ChangeStage(next_stage="h:verify")
            return PublishPR(
                branch=f"h/{ticket.number}",
                head=state.worktree_head or "",
                title=state.impl_artifact.title,
                summary=state.impl_artifact.summary,
                next_stage="h:verify",
            )

        if state.stage_elapsed_seconds > limit:
            return EscalateHuman(reason="구현 시간 상한(90분) 초과")

        if not state.impl_worker.exists:
            return LaunchWorker(role="implementer")

        if _worker_turn_still_pending(state.impl_worker):
            return Wait(lead_status="working", reason="구현자 턴 진행 대기 중")

        if state.nudge_count < 1:
            return SendToWorker(role="implementer", kind="nudge")
        if state.in_update_base:
            if state.base_updates < 1:
                return SendToWorker(
                    role="implementer",
                    kind="update_base",
                    next_stage="h:impl",
                    archive_impl=True,
                )
            return EscalateHuman(reason="기본 브랜치 반영 2회 연속 실패 (구현자 머지 커밋 미완료)")
        if state.worktree_dirty:
            return EscalateHuman(reason="worktree에 커밋하지 않은 변경이 남아 있습니다 (재촉 1회 후 재발)")
        return EscalateHuman(reason="구현자가 impl.json 없이 멈춤 (재촉 1회 후 재발)")

    if stage == "h:verify":
        limit = state.verify_timeout_seconds
        verify_elapsed = max(0.0, state.stage_elapsed_seconds - state.checks_elapsed_seconds)
        verify_timeout_minutes = max(1, limit // 60)
        if _blocked_or_error(state.verify_worker):
            if verify_elapsed > limit:
                return EscalateHuman(reason=f"검증 시간 상한({verify_timeout_minutes}분) 초과")
            return Wait(lead_status="blocked", reason=f"검증 상태: {state.verify_worker.status}")

        if state.verify_artifact is not None and sha_matches(state.verify_artifact.head, state.worktree_head):
            if state.verify_artifact.passed:
                if not state.checks_required:
                    if state.skip_review_after_verify:
                        return EnterShipWait(pr_url=ticket.pr_url, reason="PR 준비됨")
                    return ChangeStage(next_stage="h:review")
                if state.checks_artifact is not None and sha_matches(state.checks_artifact.head, state.worktree_head):
                    if state.checks_artifact.passed:
                        if state.skip_review_after_verify:
                            return EnterShipWait(pr_url=ticket.pr_url, reason="PR 준비됨")
                        return ChangeStage(next_stage="h:review")
                    if state.checks_artifact.timed_out or state.checks_elapsed_seconds > state.checks_timeout_seconds:
                        return EscalateHuman(
                            reason=f"GitHub 검사 시간 상한({max(1, state.checks_timeout_seconds // 60)}분) 초과"
                        )
                    failed_names = ", ".join(state.checks_artifact.failed) if state.checks_artifact.failed else "checks"
                    if state.in_update_base:
                        if state.base_updates < 1:
                            return SendToWorker(
                                role="implementer",
                                kind="checks_failed",
                                next_stage="h:impl",
                                archive_impl=True,
                            )
                        return EscalateHuman(reason=f"기본 브랜치 반영 GitHub 검사 2회 연속 실패 ({failed_names})")
                    if state.verify_bounces < 2:
                        return SendToWorker(
                            role="implementer",
                            kind="checks_failed",
                            next_stage="h:impl",
                            archive_impl=True,
                        )
                    return EscalateHuman(reason=f"GitHub 검사 실패 2회 반송 후 재실패 ({failed_names})")
                if state.checks_elapsed_seconds > state.checks_timeout_seconds:
                    return EscalateHuman(
                        reason=f"GitHub 검사 시간 상한({max(1, state.checks_timeout_seconds // 60)}분) 초과"
                    )
                return CheckPRChecks(head=state.worktree_head or "")
            if state.verify_artifact.timed_out or verify_elapsed > limit:
                return EscalateHuman(reason=f"검증 시간 상한({verify_timeout_minutes}분) 초과")
            cmd = state.verify_artifact.failed_command or "verify"
            if state.in_update_base:
                if state.base_updates < 1:
                    return SendToWorker(
                        role="implementer",
                        kind="verify_failed",
                        next_stage="h:impl",
                        archive_impl=True,
                    )
                return EscalateHuman(reason=f"기본 브랜치 반영 검증 2회 연속 실패 ({cmd})")
            if state.verify_bounces < 2:
                return SendToWorker(
                    role="implementer",
                    kind="verify_failed",
                    next_stage="h:impl",
                    archive_impl=True,
                )
            return EscalateHuman(reason=f"검증 실패 2회 반송 후 재실패 ({cmd})")

        if verify_elapsed > limit:
            return EscalateHuman(reason=f"검증 시간 상한({verify_timeout_minutes}분) 초과")

        if state.verify_worker.live:
            return Wait(lead_status="working", reason="검증 실행 중")

        return RunVerify(head=state.worktree_head or "")

    if stage == "h:review":
        limit = STAGE_TIMEOUTS_SECONDS["h:review"]
        if _blocked_or_error(state.review_worker):
            if state.stage_elapsed_seconds > limit:
                return EscalateHuman(reason="리뷰 시간 상한(20분) 초과")
            return Wait(lead_status="blocked", reason=f"리뷰어 상태: {state.review_worker.status}")

        if state.review_worker.live and state.review_worker.status == "working":
            if state.stage_elapsed_seconds > limit:
                return EscalateHuman(reason="리뷰 시간 상한(20분) 초과")
            return Wait(lead_status="working", reason="리뷰어 작업 중")

        if state.review_artifact is not None and sha_matches(state.review_artifact.head, state.worktree_head):
            has_high = any(f.severity.lower() == "high" for f in state.review_artifact.findings)
            if not has_high:
                return EnterShipWait(pr_url=ticket.pr_url, reason="PR 준비됨")
            if state.review_bounces == 0:
                return SendToWorker(
                    role="implementer",
                    kind="review_findings",
                    next_stage="h:impl",
                    archive_impl=True,
                )
            return EscalateHuman(reason="리뷰 high 지적 반영(1회) 후에도 high 지적 남음")

        if state.stage_elapsed_seconds > limit:
            return EscalateHuman(reason="리뷰 시간 상한(20분) 초과")

        if not state.review_worker.exists:
            return LaunchWorker(role="reviewer")

        if _worker_turn_still_pending(state.review_worker):
            return Wait(lead_status="working", reason="리뷰어 턴 진행 대기 중")

        if state.review_nudge_count < 1:
            return SendToWorker(role="reviewer", kind="review_nudge")
        return EscalateHuman(reason="리뷰어가 review JSON 없이 종료됨")

    return EscalateHuman(reason=f"알 수 없는 단계: {stage}")
