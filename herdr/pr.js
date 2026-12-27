import { svg } from "gpui-kit";
import { h_flex } from "gpui-base";
import { agents, appHome, exec, panes, spaces, terminals, window } from "herdr";
import { buildQuery, createdPr, describePr, describeSession, prFor, slugFromRemote, ticketFrom, workBranch } from "./pr-state.js";

const TICK_MS = 5000;
const REFRESH_MS = 45000;
const SESSION_PRS_MAX = 10;
const ICONS = {
  running: ["mods/my-sheet-side/git-pull-request.svg", "ansi3"],
  passed: ["mods/workspace-chrome/circle-check.svg", "ansi2"],
  failed: ["mods/my-sheet-side/circle-x.svg", "ansi1"],
  queued: ["mods/my-sheet-side/list-end.svg", "ansi4"],
  merged: ["mods/my-sheet-side/git-merge.svg", "ansi5"],
  unchecked: ["mods/my-sheet-side/git-pull-request.svg", "dim"],
};

export class PrStatus {
  constructor(cx) {
    this.shown = new Map();
    this.slugs = new Map();
    this.sessions = {};
    this.asked = "";
    this.askedAt = 0;
    this.busy = false;
    cx.timer.every(TICK_MS, cx => this.tick(cx));
  }

  targets() {
    const paneOf = new Map(panes().map(p => [p.pane, p]));
    const spaceOf = new Map(spaces().map(s => [s.id, s]));
    const labels = new Map(terminals().map(k => [k.address, k.labels?.["harness.ticket"]]));
    return agents().map(a => {
      const pane = paneOf.get(a.pane);
      const space = spaceOf.get(a.space);
      const label = labels.get(a.address);
      return { address: a.address, labeled: Boolean(label), ...ticketFrom(label, a.space_name), branch: workBranch(pane?.branch),
        folder: pane?.cwd || space?.folder, machine: space?.machine ?? null };
    });
  }

  // 보이는 동안 45초마다, 에이전트나 브랜치가 바뀌면 다음 tick에 바로 묻는다.
  tick(cx) {
    if (this.busy || !window()?.visible) return;
    const targets = this.targets();
    const asked = JSON.stringify(targets);
    if (asked === this.asked && Date.now() - this.askedAt < REFRESH_MS) return;
    this.asked = asked;
    this.askedAt = Date.now();
    this.busy = true;
    cx.spawn(async cx => {
      try { await this.refresh(targets); }
      finally { this.busy = false; }
      cx.notify();
    });
  }

  async slugOf({ slug, folder, machine }) {
    if (slug || !folder) return slug;
    const key = JSON.stringify([machine, folder]);
    if (!this.slugs.has(key)) {
      try {
        const r = await exec("git", ["-C", folder, "remote", "get-url", "origin"], { on: machine });
        this.slugs.set(key, slugFromRemote(r.stdout));
      } catch { return null; }
    }
    return this.slugs.get(key);
  }

  async readSessions() {
    try {
      const r = await exec("python3", [`${appHome()}/mods/my-sheet-side/session-prs.py`]);
      if (r.code === 0) this.sessions = JSON.parse(r.stdout);
    } catch {}
  }

  // 세션이 만든 PR이 있으면 그것만 본다. 없으면 브랜치, 그다음 이슈 번호로 찾는다.
  // 손으로 연 Claude 세션은 space 이름의 번호가 옛 일일 수 있어 이슈로 찾지 않는다.
  async lookups(target) {
    const created = this.sessions[target.address];
    if (created?.length) return created.slice(-SESSION_PRS_MAX).map(({ slug, number }) => ({ slug, issue: number, created: true }));
    const issue = created && !target.labeled ? null : target.issue;
    if (!target.branch && !issue) return [];
    const slug = await this.slugOf(target);
    return slug ? [{ slug, branch: target.branch, issue, created: false }] : [];
  }

  async ask(slug, lookups) {
    const { branches, query } = buildQuery(slug, lookups);
    try {
      // 없는 번호가 섞이면 gh는 실패로 끝나도 나머지 답을 stdout에 준다.
      const r = await exec("gh", ["api", "graphql", "-f", `query=${query}`]);
      const repository = JSON.parse(r.stdout).data?.repository;
      return repository ? { repository, branches } : null;
    } catch { return null; }
  }

  async refresh(targets) {
    await this.readSessions();
    const wanted = await Promise.all(targets.map(async target => ({ address: target.address, lookups: await this.lookups(target) })));
    const repos = new Map();
    for (const lookup of wanted.flatMap(w => w.lookups)) repos.set(lookup.slug, [...(repos.get(lookup.slug) ?? []), lookup]);
    const answers = new Map(await Promise.all([...repos].map(async ([slug, lookups]) => [slug, await this.ask(slug, lookups)])));

    const next = new Map();
    for (const { address, lookups } of wanted) {
      if (!lookups.length) continue;
      if (lookups.some(l => !answers.get(l.slug))) {
        const old = this.shown.get(address);
        if (old) next.set(address, { ...old, stale: true });
        continue;
      }
      const found = lookups.map(l => {
        const { repository, branches } = answers.get(l.slug);
        return { slug: l.slug, pr: l.created ? createdPr(l.issue, repository) : prFor(l, repository, branches) };
      }).filter(({ pr }) => pr);
      const shown = lookups[0].created ? describeSession(found) : found[0] && describePr(found[0].pr);
      if (shown) next.set(address, shown);
    }
    this.shown = next;
  }

  badge(t, address) {
    const pr = this.shown.get(address);
    if (!pr) return null;
    const [path, color] = ICONS[pr.kind];
    return h_flex().id(`pr-${address}`).h(18).gap(3).flex_none().items_center().text_size(11.5).text_color(t.dim)
      .hover(s => s.text_color(t.foreground)).cursor_pointer().when(Boolean(pr.stale), el => el.opacity(0.5)).tooltip(pr.stale ? `${pr.tip}\n\n새로 읽지 못함` : pr.tip)
      .on_click((_e, cx) => { cx.stop_propagation(); exec("xdg-open", [pr.url]); })
      .child(svg(path).size(13).flex_none().text_color(t[color])).child(`#${pr.number}`);
  }
}
