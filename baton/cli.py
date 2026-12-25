from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Sequence

from dataclasses import replace

from baton.answer import answer_ticket, ask_human
from baton.config import (
    LEAD_LABEL_CHOICES,
    ORCA_RUNNER,
    RUNNER_CHOICES,
    SESSION_LEAD_MODES,
    VALID_LEAD_AGENTS,
    ConfigError,
    LeadSettings,
    load_effective_repo_config,
    load_lead_settings,
    load_models_config,
    load_projects,
    load_repo_config,
    resolve_lead_settings_path,
    resolve_models,
    write_lead_settings,
)
from baton.direct import Place, finish_direct, new_workspace, new_worktree, reusable_workspace, reuse_workspace, start_direct, worktrees_dir
from baton.github import ExternalCommandError, GitClient, GitHubClient
from baton.hc import HcClient
from baton.init import run_init
from baton.issue import ParsedIssue, render_issue_template, create_issue_from_file, default_flow, lint_issue, resolve_repo_target
from baton.landing import land_ticket
from baton.lead import TicketLead, parse_ticket_ref
from baton.notes import NotesEntry, clear_notes, collect_notes, notes_errors, post_notes, write_deploy_notes, write_notes
from baton.orca import OrcaClient, link_direct_workspace
from baton.rules import followup_guide
from baton.runner import RUNNER_NAMES, session_runner
from baton.statusboard import redact_secrets
from baton.tick import _acquire_tick_lock, collect_status, run_tick
from baton.ticket_space import move_to_ticket_space


def _cmd_issue_lint(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        sys.stderr.write(f"오류: 파일을 찾을 수 없습니다: {path}\n")
        return 1

    allowed_risks = None
    if args.repo:
        repo_path = Path(args.repo).expanduser().resolve()
        if (repo_path / "baton.toml").exists():
            allowed_risks = load_repo_config(repo_path).issue_risks

    result = lint_issue(path.read_text(encoding="utf-8"), allowed_risks=allowed_risks, require_repro_status=True)
    if not result.ok:
        for err in result.errors:
            sys.stderr.write(f"오류: {err}\n")
        return 1

    assert result.issue is not None
    sys.stdout.write(f"통과: 종류={result.issue.kind}, 크기={result.issue.size}, 위험={result.issue.risk}\n")
    sys.stdout.write(f"baton에 넘기면: {_launch_plan(result.issue, args.repo)}\n")
    return 0


def _launch_plan(issue: ParsedIssue, repo_arg: str | None) -> str:
    flow = next(iter(default_flow(issue)), "")
    contract = Path(repo_arg).expanduser().resolve() if repo_arg else None
    if not flow and contract is not None and (contract / "baton.toml").exists():
        flow = load_effective_repo_config(contract).lead.mode
    if issue.origin is not None:
        place = "출처 이슈가 도는 곳"
    else:
        try:
            place = RUNNER_NAMES[session_runner()]
        except ConfigError as exc:
            place = f"띄울 곳을 정해야 함({exc})"
    return f"흐름 {flow or '저장소 기본'} · 띄울 곳 {place}"


def _cmd_issue_template(args: argparse.Namespace) -> int:
    sys.stdout.write(render_issue_template())
    return 0


def _cmd_issue_create(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        sys.stderr.write(f"오류: 파일을 찾을 수 없습니다: {path}\n")
        return 1

    gh = GitHubClient()
    parsed = lint_issue(path.read_text(encoding="utf-8")).issue
    origin = args.origin or (parsed.origin if parsed is not None else None)
    runner = args.runner or (None if origin else session_runner())
    ref, result = create_issue_from_file(gh, args.repo, path, title=args.title, lead=args.lead or (), hold=args.hold, after=args.after or (), origin=args.origin, runner=runner)
    if not result.ok:
        for err in result.errors:
            sys.stderr.write(f"오류: {err}\n")
        return 1

    sys.stdout.write(f"등록됨: #{ref.number} {ref.url}\n")
    if runner:
        sys.stdout.write(f"띄울 곳: {RUNNER_NAMES[runner]}\n")
    if args.hold:
        sys.stdout.write("baton:ready 대신 baton:followup을 붙였습니다. 사람이 baton:ready를 붙이면 baton이 받습니다.\n")
    elif ref.held_reason:
        sys.stdout.write(f"{ref.held_reason}. 사람이 baton:ready를 붙이면 baton이 받습니다.\n")
    return 0


def _cmd_labels_ensure(args: argparse.Namespace) -> int:
    gh = GitHubClient()
    repo_slug, _ = resolve_repo_target(gh, args.repo)
    created, skipped = gh.ensure_labels(repo_slug)
    for name in created:
        sys.stdout.write(f"생성: {name}\n")
    for name in skipped:
        sys.stdout.write(f"건너뜀: {name}\n")
    return 0


def _notes_entries(gh: GitHubClient, repo_arg: str | None) -> list[NotesEntry]:
    if repo_arg:
        return collect_notes(gh, resolve_repo_target(gh, repo_arg)[0])
    entries: list[NotesEntry] = []
    for project in load_projects():
        if project.path.exists():
            entries.extend(collect_notes(gh, gh.resolve_repo_slug(project.path)))
    return entries


def _cmd_notes_list(args: argparse.Namespace) -> int:
    write = write_deploy_notes if args.deploy else write_notes
    write(_notes_entries(GitHubClient(), args.repo), sys.stdout)
    return 0


def _picked_notes_entries(gh: GitHubClient, tickets: Sequence[str]) -> list[NotesEntry]:
    picked = dict.fromkeys(parse_ticket_ref(ticket) for ticket in tickets)
    found = {(entry.repo_slug, entry.number): entry for slug in dict.fromkeys(slug for slug, _ in picked) for entry in collect_notes(gh, slug)}
    missing = [f"{slug}#{number}" for slug, number in picked if (slug, number) not in found]
    if missing:
        raise ValueError(f"baton:notes가 없는 이슈입니다: {', '.join(missing)}. 아무것도 떼지 않았습니다")
    return [found[ref] for ref in picked]


def _cmd_notes_clear(args: argparse.Namespace) -> int:
    gh = GitHubClient()
    if args.tickets and args.repo:
        raise ValueError("이슈를 고를 때는 --repo를 함께 쓰지 않습니다")
    entries = _picked_notes_entries(gh, args.tickets) if args.tickets else _notes_entries(gh, args.repo)
    write_notes(entries, sys.stdout)
    clear_notes(gh, entries)
    if entries:
        sys.stdout.write(f"\nbaton:notes를 {len(entries)}건에서 뗐습니다.\n")
    return 0


def _read_notes_file(raw_path: str) -> str | None:
    path = Path(raw_path).expanduser()
    if not path.exists():
        sys.stderr.write(f"오류: 파일을 찾을 수 없습니다: {path}\n")
        return None
    text = path.read_text(encoding="utf-8")
    errors = notes_errors(text)
    for err in errors:
        sys.stderr.write(f"오류: {err}\n")
    return None if errors else text


def _cmd_notes_post(args: argparse.Namespace) -> int:
    repo_slug, number = parse_ticket_ref(args.ticket)
    text = _read_notes_file(args.file)
    if text is None:
        return 1
    labeled = post_notes(GitHubClient(), repo_slug, number, text)
    sys.stdout.write(f"남김: {repo_slug}#{number} '사람이 알 것' 댓글{', baton:notes 붙임' if labeled else ''}\n")
    return 0


def _cmd_answer(args: argparse.Namespace) -> int:
    repo_slug, number = parse_ticket_ref(args.ticket)
    error = answer_ticket(GitHubClient(), repo_slug, number, args.text)
    if error:
        sys.stderr.write(f"오류: {error}\n")
        return 1
    sys.stdout.write(f"답함: {repo_slug}#{number}. 다음 tick에 세션이 이어서 진행합니다.\n")
    return 0


def _cmd_direct_start(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        sys.stderr.write(f"오류: 파일을 찾을 수 없습니다: {path}\n")
        return 1
    repo_path = Path(args.repo).expanduser().resolve()
    if not repo_path.is_dir():
        sys.stderr.write(f"오류: 저장소 경로가 없습니다: {repo_path}\n")
        return 1

    gh = GitHubClient()
    git = GitClient()
    orca = OrcaClient()
    main_path = git.main_checkout(repo_path)
    if args.branch and git.has_branch(main_path, args.branch):
        sys.stderr.write(f"오류: 이미 있는 브랜치입니다: {args.branch}. 다른 이름을 줍니다\n")
        return 1
    worktrees = worktrees_dir(main_path)
    on_orca = (args.runner or session_runner()) == ORCA_RUNNER
    reuse = reusable_workspace(orca, git, gh, resolve_repo_target(gh, str(main_path))[0], main_path) if on_orca else None

    def open_folder(number: int, title: str, branch: str) -> Place:
        if reuse is not None:
            return reuse_workspace(git, reuse, branch)
        if on_orca:
            return new_workspace(orca, git, main_path, number, title, branch)
        return new_worktree(git, worktrees, main_path, number, branch)

    def move(repo: Path, number: int, title: str) -> str:
        if reuse is not None:
            return link_direct_workspace(repo, number, title)
        if on_orca:
            return "지금 워크스페이스에는 다른 일이 있어 새 Orca 워크스페이스에서 합니다."
        return move_to_ticket_space(repo, number, title)

    started = start_direct(gh, main_path, path, branch=args.branch, move=move, open_folder=open_folder)
    if not started.lint.ok:
        for err in started.lint.errors:
            sys.stderr.write(f"오류: {err}\n")
        return 1
    sys.stdout.write(f"등록됨: #{started.ref.number} {started.ref.url}\n")
    sys.stdout.write("baton:direct를 붙이고 나에게 배정했습니다. baton은 이 이슈를 받지 않습니다.\n")
    sys.stdout.write(f"{started.moved}\n\n{started.rules}\n")
    return 0


def _cmd_ask(args: argparse.Namespace) -> int:
    repo_slug, number = parse_ticket_ref(args.ticket)
    path = Path(args.file).expanduser()
    if not path.exists():
        sys.stderr.write(f"오류: 파일을 찾을 수 없습니다: {path}\n")
        return 1
    error = ask_human(GitHubClient(), repo_slug, number, path.read_text(encoding="utf-8"))
    if error:
        sys.stderr.write(f"오류: {error}\n")
        return 1
    sys.stdout.write(f"물음: {repo_slug}#{number}. 턴을 끝냅니다. 답이 오면 baton이 이 세션에 알립니다.\n")
    return 0


def _cmd_followup(args: argparse.Namespace) -> int:
    sys.stdout.write(followup_guide(*parse_ticket_ref(args.ticket)) + "\n")
    return 0


def _cmd_direct_finish(args: argparse.Namespace) -> int:
    repo_slug, number = parse_ticket_ref(args.ticket)
    text = _read_notes_file(args.notes)
    if text is None:
        return 1
    finish = finish_direct(GitHubClient(), repo_slug, number, pr=args.pr, notes_text=text)
    if finish.errors:
        for err in finish.errors:
            sys.stderr.write(f"오류: {err}\n")
        return 1
    for line in finish.done:
        sys.stdout.write(f"{line}\n")
    sys.stdout.write("남은 일: 이 티켓용으로 만든 브랜치와 worktree를 지웁니다. 이 대화가 도는 폴더는 지우지 않습니다.\n")
    return 0


def _cmd_land(args: argparse.Namespace) -> int:
    repo_slug, number = parse_ticket_ref(args.ticket)
    text = _read_notes_file(args.notes)
    if text is None:
        return 1
    gh = GitHubClient()
    entry = next((e for e in load_projects() if e.path.exists() and gh.resolve_repo_slug(e.path) == repo_slug), None)
    if entry is None:
        sys.stderr.write(f"오류: {repo_slug}은 baton에 등록된 저장소가 아니라 머지를 이어받을 수 없습니다\n")
        return 1
    with _acquire_tick_lock(wait=True):
        result = land_ticket(
            gh=gh,
            git=GitClient(),
            hc=HcClient(),
            orca=OrcaClient(),
            repo_cfg=load_effective_repo_config(entry.path, project=entry),
            repo_path=entry.path,
            repo_slug=repo_slug,
            number=number,
            pr_number=args.pr,
            notes_text=text,
            cwd=Path.cwd(),
            terminal=os.environ.get("HC_TERMINAL_ID", ""),
        )
    if result.errors:
        for err in result.errors:
            sys.stderr.write(f"오류: {err}\n")
        return 1
    sys.stdout.write(
        f"넘김: {repo_slug}#{number}, PR #{args.pr}. 이 세션의 일은 끝났습니다. 머지를 기다리지 않습니다.\n"
        "머지되면 baton이 댓글을 남기고 이슈, 브랜치, 작업 폴더를 정리합니다. 머지되지 못하면 baton이 이 세션에 알립니다.\n"
    )
    return 0


def _cmd_tick(args: argparse.Namespace) -> int:
    projects_path = Path(args.projects).expanduser() if args.projects else None
    run_tick(dry_run=args.dry_run, projects_path=projects_path)
    return 0


def _cmd_lead(args: argparse.Namespace) -> int:
    repo_path = Path(args.repo_path).expanduser() if args.repo_path else None
    lead = TicketLead(args.ticket, repo_path=repo_path)
    return lead.run(once=args.once)


def _cmd_status(args: argparse.Namespace) -> int:
    projects_path = Path(args.projects).expanduser() if args.projects else None
    collect_status(projects_path=projects_path)
    return 0


def _cmd_models(args: argparse.Namespace) -> int:
    models_cfg = load_models_config()
    repo_cfg = load_effective_repo_config(Path(args.repo)) if args.repo else None
    resolved, warnings = resolve_models(models_cfg, repo_cfg)
    if repo_cfg is not None and repo_cfg.lead.mode in SESSION_LEAD_MODES:
        sys.stdout.write(f"lead ({repo_cfg.lead.mode}): {repo_cfg.lead.agent} / {repo_cfg.lead.model}\n")
    for role, rm in resolved.items():
        sys.stdout.write(f"{role}: {rm.agent} / {rm.model}\n")
    for w in warnings:
        sys.stderr.write(f"{w}\n")
    return 0


def _write_setup_summary(settings: LeadSettings) -> None:
    path = resolve_lead_settings_path()
    sys.stdout.write(f"설정 파일: {path}{'' if path.exists() else ' (없음)'}\n")
    sys.stdout.write(f"기본 에이전트: {settings.agent or '저장소 baton.toml 값'}\n")
    for name in VALID_LEAD_AGENTS:
        sys.stdout.write(f"{name} 모델: {settings.models.get(name, '저장소 baton.toml 값 또는 기본값')}\n")
    for entry in load_projects():
        if not (entry.path / "baton.toml").exists():
            continue
        try:
            lead = load_effective_repo_config(entry.path, settings).lead
        except ConfigError as exc:
            sys.stdout.write(f"{entry.path}: 오류 {exc}\n")
            continue
        if lead.mode not in SESSION_LEAD_MODES:
            sys.stdout.write(f"{entry.path}: 리드 모드 {lead.mode} (세션 리드 아님)\n")
            continue
        sys.stdout.write(f"{entry.path}: {lead.mode} · {lead.agent} / {lead.model}\n")


def _cmd_setup_show(args: argparse.Namespace) -> int:
    _write_setup_summary(load_lead_settings())
    return 0


def _cmd_setup_lead(args: argparse.Namespace) -> int:
    settings = load_lead_settings()
    models = dict(settings.models)
    if args.model:
        models[args.agent] = args.model.strip()
    updated = replace(settings, agent=args.agent, models=models)
    write_lead_settings(updated)
    _write_setup_summary(updated)
    return 0


def _cmd_setup_model(args: argparse.Namespace) -> int:
    settings = load_lead_settings()
    updated = replace(settings, models={**settings.models, args.agent: args.model.strip()})
    write_lead_settings(updated)
    _write_setup_summary(updated)
    return 0


def _cmd_setup_reset(args: argparse.Namespace) -> int:
    path = resolve_lead_settings_path()
    if path.exists():
        path.unlink()
    _write_setup_summary(LeadSettings())
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    return run_init(args.repo_path, dry_run=args.dry_run, pr=args.pr, no_trust=args.no_trust)


def _build_step_lead(args: argparse.Namespace) -> TicketLead:
    repo_path = Path(args.repo_path).expanduser() if args.repo_path else None
    projects_path = Path(args.projects).expanduser() if args.projects else None
    return TicketLead(args.ticket, repo_path=repo_path, projects_path=projects_path)


def _step_error_line(exc: Exception) -> str:
    return " ".join(redact_secrets(str(exc)).splitlines()).strip()


def _cmd_step_run(args: argparse.Namespace) -> int:
    try:
        lead = _build_step_lead(args)
        return lead.step_run(max_minutes=args.max_minutes)
    except (ConfigError, ExternalCommandError, ValueError) as exc:
        sys.stdout.write(f"결과: 오류: {_step_error_line(exc)}\n")
        return 2


def _cmd_step_decide(args: argparse.Namespace) -> int:
    note = args.note or ""
    if args.note_file:
        note_path = Path(args.note_file).expanduser()
        if not note_path.exists():
            sys.stdout.write(f"거부: note 파일을 찾을 수 없습니다: {note_path}\n")
            return 1
        note = note_path.read_text(encoding="utf-8")
    try:
        lead = _build_step_lead(args)
        return lead.step_decide(args.choice, note=note)
    except (ConfigError, ExternalCommandError, ValueError) as exc:
        sys.stdout.write(f"거부: {_step_error_line(exc)}\n")
        return 1


def _cmd_step_status(args: argparse.Namespace) -> int:
    try:
        lead = _build_step_lead(args)
        return lead.step_status()
    except (ConfigError, ExternalCommandError, ValueError) as exc:
        sys.stdout.write(f"오류: {_step_error_line(exc)}\n")
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="baton", description="에이전트 하네스 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_issue = sub.add_parser("issue", help="이슈 형식 검사 및 등록")
    issue_sub = p_issue.add_subparsers(dest="issue_command", required=True)

    p_lint = issue_sub.add_parser("lint", help="이슈 초안 형식 검사")
    p_lint.add_argument("file", help="이슈 초안 마크다운 파일")
    p_lint.add_argument("--repo", help="저장소 경로(선택)")
    p_lint.set_defaults(func=_cmd_issue_lint)

    p_template = issue_sub.add_parser("template", help="이슈 본문 양식 출력(형식 검사와 같은 기준)")
    p_template.set_defaults(func=_cmd_issue_template)

    p_create = issue_sub.add_parser("create", help="형식 검사 후 GitHub 이슈 등록")
    p_create.add_argument("--repo", required=True, help="저장소 경로 또는 owner/name")
    p_create.add_argument("--file", required=True, help="이슈 초안 마크다운 파일")
    p_create.add_argument("--title", help="이슈 제목(파일 첫 줄 '# 제목' 대신 지정)")
    p_create.add_argument("--lead", choices=LEAD_LABEL_CHOICES, action="append", help="세션 리드 라벨(lead:<값>)을 함께 붙인다. 에이전트(claude, agy) 하나와 흐름(poteto, matt, plain) 하나를 함께 줄 수 있다. 흐름을 생략하면 위험 없는 chore와 후속 이슈는 plain, 나머지는 저장소 기본이다")
    p_create.add_argument("--hold", action="store_true", help="baton:ready 대신 baton:followup을 붙여 사람이 baton:ready를 붙일 때까지 baton이 받지 않게 한다")
    p_create.add_argument("--after", type=int, action="append", metavar="번호", help="먼저 머지돼야 하는 같은 저장소 이슈 번호. '## 선행' 절로 넣고, baton은 그 이슈가 머지되기 전에는 받지 않는다. 여러 번 쓸 수 있다")
    p_create.add_argument("--from", dest="origin", type=int, metavar="번호", help="이 이슈를 남긴 이슈 번호. '## 출처' 절로 넣는다. 후속이 3단계를 넘으면 --hold처럼 보류로 올린다")
    p_create.add_argument("--runner", choices=RUNNER_CHOICES, help="세션을 띄울 곳. 생략하면 이 세션이 도는 곳(Orca 또는 Herdr)이고, --from을 주면 그 이슈가 도는 곳이다")
    p_create.set_defaults(func=_cmd_issue_create)

    p_labels = sub.add_parser("labels", help="저장소 baton 라벨 관리")
    labels_sub = p_labels.add_subparsers(dest="labels_command", required=True)
    p_ensure = labels_sub.add_parser("ensure", help="baton:·lead: 라벨 생성")
    p_ensure.add_argument("--repo", required=True, help="저장소 경로 또는 owner/name")
    p_ensure.set_defaults(func=_cmd_labels_ensure)

    p_notes = sub.add_parser("notes", help="사람이 알 것(baton:notes) 모아 보기·떼기·남기기")
    notes_sub = p_notes.add_subparsers(dest="notes_command", required=True)
    p_notes_list = notes_sub.add_parser("list", help="baton:notes 이슈의 배포 때 할 일과 대신 정한 것을 한 목록으로 출력")
    p_notes_list.add_argument("--repo", help="저장소 경로 또는 owner/name(생략하면 등록된 저장소 모두)")
    p_notes_list.add_argument("--deploy", action="store_true", help="배포 때 할 일만 출력")
    p_notes_list.set_defaults(func=_cmd_notes_list)
    p_notes_clear = notes_sub.add_parser("clear", help="목록을 출력한 뒤 그 이슈들에서 baton:notes를 뗀다")
    p_notes_clear.add_argument("tickets", nargs="*", help="뗄 티켓 (<owner/name>#<번호>). 생략하면 모두")
    p_notes_clear.add_argument("--repo", help="저장소 경로 또는 owner/name(생략하면 등록된 저장소 모두)")
    p_notes_clear.set_defaults(func=_cmd_notes_clear)
    p_notes_post = notes_sub.add_parser("post", help="'사람이 알 것' 댓글을 남기고 알릴 것이 있으면 baton:notes를 붙인다")
    p_notes_post.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_notes_post.add_argument("--file", required=True, help="다섯 칸을 채운 '사람이 알 것' 파일")
    p_notes_post.set_defaults(func=_cmd_notes_post)

    p_answer = sub.add_parser("answer", help="세션의 질문에 답을 댓글로 남기고 baton:human을 떼어 이어가게 한다")
    p_answer.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_answer.add_argument("text", help="답")
    p_answer.set_defaults(func=_cmd_answer)

    p_ask = sub.add_parser("ask", help="세션이 혼자 정할 수 없는 것을 이슈에 묻고 멈춘다")
    p_ask.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_ask.add_argument("--file", required=True, help="질문, 선택지, 추천안을 적은 파일")
    p_ask.set_defaults(func=_cmd_ask)

    p_followup = sub.add_parser("followup", help="이 티켓에서 찾은 다른 할 일을 후속 이슈로 올리는 법을 출력한다")
    p_followup.add_argument("ticket", help="지금 티켓 식별자 (<owner/name>#<번호>)")
    p_followup.set_defaults(func=_cmd_followup)

    p_direct = sub.add_parser("direct", help="대화 중인 세션이 직접 구현하는 이슈의 등록과 마무리")
    direct_sub = p_direct.add_subparsers(dest="direct_command", required=True)
    p_direct_start = direct_sub.add_parser("start", help="baton:direct로 등록하고 작업 폴더를 만들고 작업 규칙을 출력한다")
    p_direct_start.add_argument("--repo", required=True, help="저장소 경로")
    p_direct_start.add_argument("--file", required=True, help="이슈 초안 마크다운 파일")
    p_direct_start.add_argument("--branch", help="작업할 브랜치 이름. 생략하면 ticket/<번호>. 이슈 댓글로 남긴다")
    p_direct_start.add_argument("--runner", choices=RUNNER_CHOICES, help="작업할 곳. 생략하면 이 세션이 도는 곳(Orca 또는 Herdr)")
    p_direct_start.set_defaults(func=_cmd_direct_start)
    p_direct_finish = direct_sub.add_parser("finish", help="PR 머지를 확인하고 '사람이 알 것' 댓글, 이슈 닫기, baton:direct 떼기를 한다")
    p_direct_finish.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_direct_finish.add_argument("--pr", type=int, required=True, help="이 이슈를 닫는 머지된 PR 번호")
    p_direct_finish.add_argument("--notes", required=True, help="다섯 칸을 채운 '사람이 알 것' 파일")
    p_direct_finish.set_defaults(func=_cmd_direct_finish)

    p_land = sub.add_parser("land", help="PR을 머지에 넘기고 세션을 끝낸다. 머지 확인과 마무리는 tick이 한다. PR 브랜치의 작업 폴더에서 돌린다")
    p_land.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_land.add_argument("--pr", type=int, required=True, help="넘길 PR 번호")
    p_land.add_argument("--notes", required=True, help="다섯 칸을 채운 '사람이 알 것' 파일")
    p_land.set_defaults(func=_cmd_land)

    p_tick = sub.add_parser("tick", help="등록된 저장소를 조회해 리드 실행")
    p_tick.add_argument("--dry-run", action="store_true", help="변경 없이 할 일만 출력")
    p_tick.add_argument("--projects", help="projects.toml 경로(선택)")
    p_tick.set_defaults(func=_cmd_tick)

    p_lead = sub.add_parser("lead", help="티켓 하나를 끝까지 진행")
    p_lead.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_lead.add_argument("--repo-path", help="로컬 저장소 경로(선택)")
    p_lead.add_argument("--once", action="store_true", help="한 단계만 실행")
    p_lead.set_defaults(func=_cmd_lead)

    p_status = sub.add_parser("status", help="진행 중인 티켓 상태 조회")
    p_status.add_argument("--projects", help="projects.toml 경로(선택)")
    p_status.set_defaults(func=_cmd_status)

    p_models = sub.add_parser("models", help="역할별 에이전트와 모델 확인")
    p_models.add_argument("--repo", help="저장소 경로(선택)")
    p_models.set_defaults(func=_cmd_models)

    p_setup = sub.add_parser("setup", help="리드 에이전트와 모델을 사용자 설정으로 바꾸기")
    setup_sub = p_setup.add_subparsers(dest="setup_command", required=True)
    p_setup_show = setup_sub.add_parser("show", help="리드 설정과 등록 저장소별 실제 리드 확인")
    p_setup_show.set_defaults(func=_cmd_setup_show)
    p_setup_lead = setup_sub.add_parser("lead", help="기본 리드 에이전트를 정하고, 주면 그 에이전트의 모델도 정한다")
    p_setup_lead.add_argument("--agent", required=True, choices=VALID_LEAD_AGENTS, help="기본 리드 에이전트")
    p_setup_lead.add_argument("--model", help="그 에이전트의 모델")
    p_setup_lead.set_defaults(func=_cmd_setup_lead)
    p_setup_model = setup_sub.add_parser("model", help="기본 에이전트는 두고 한 에이전트의 모델만 정한다")
    p_setup_model.add_argument("--agent", required=True, choices=VALID_LEAD_AGENTS, help="모델을 바꿀 에이전트")
    p_setup_model.add_argument("--model", required=True, help="모델 이름")
    p_setup_model.set_defaults(func=_cmd_setup_model)
    p_setup_reset = setup_sub.add_parser("reset", help="사용자 리드 설정을 지우고 저장소 baton.toml 값으로 돌아간다")
    p_setup_reset.set_defaults(func=_cmd_setup_reset)

    p_init = sub.add_parser("init", help="저장소에 baton 설정 초기화")
    p_init.add_argument("repo_path", help="대상 git 저장소 경로")
    p_init.add_argument("--dry-run", action="store_true", help="변경 없이 실행 계획과 초안만 출력")
    p_init.add_argument("--pr", action="store_true", help="임시 worktree에서 baton/setup 브랜치로 커밋·push 후 PR 생성")
    p_init.add_argument("--no-trust", action="store_true", help="Claude·agy 신뢰 폴더 등록 건너뛰기")
    p_init.set_defaults(func=_cmd_init)

    p_step = sub.add_parser("step", help="판단 모드로 티켓 진행·판단·조회")
    step_sub = p_step.add_subparsers(dest="step_command", required=True)

    p_step_run = step_sub.add_parser("run", help="판단 모드로 다음 멈춤 지점까지 진행")
    p_step_run.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_step_run.add_argument("--max-minutes", type=float, default=None, help="최대 대기 시간(분)")
    p_step_run.add_argument("--repo-path", help="로컬 저장소 경로(선택)")
    p_step_run.add_argument("--projects", help="projects.toml 경로(선택)")
    p_step_run.set_defaults(func=_cmd_step_run)

    p_step_decide = step_sub.add_parser("decide", help="열린 판단 요청에 대해 결정 실행")
    p_step_decide.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_step_decide.add_argument(
        "choice",
        help="선택 (send-back, retry-checks, dismiss-review, restart-worker, ask-human)",
    )
    note_group = p_step_decide.add_mutually_exclusive_group()
    note_group.add_argument("--note", default="", help="판단 사유 또는 지시문")
    note_group.add_argument("--note-file", help="판단 사유 또는 지시문이 담긴 파일 경로")
    p_step_decide.add_argument("--repo-path", help="로컬 저장소 경로(선택)")
    p_step_decide.add_argument("--projects", help="projects.toml 경로(선택)")
    p_step_decide.set_defaults(func=_cmd_step_decide)

    p_step_status = step_sub.add_parser("status", help="티켓의 현재 단계·판단 상태 요약")
    p_step_status.add_argument("ticket", help="티켓 식별자 (<owner/name>#<번호>)")
    p_step_status.add_argument("--repo-path", help="로컬 저장소 경로(선택)")
    p_step_status.add_argument("--projects", help="projects.toml 경로(선택)")
    p_step_status.set_defaults(func=_cmd_step_status)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, ExternalCommandError, ValueError) as exc:
        sys.stderr.write(f"오류: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
