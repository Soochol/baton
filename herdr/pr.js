import { svg } from "gpui-kit";
import { h_flex } from "gpui-base";
import { agents, exec, panes, spaces, terminals, window } from "herdr";
import { buildQuery, describePr, prFor, slugFromRemote, ticketFrom, workBranch } from "./pr-state.js";

const TICK_MS = 5000;
const REFRESH_MS = 45000;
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
      return { address: a.address, ...ticketFrom(labels.get(a.address), a.space_name), branch: workBranch(pane?.branch),
        folder: pane?.cwd || space?.folder, machine: space?.machine ?? null };
    }).filter(target => target.branch || target.issue);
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

  async refresh(targets) {
    const repos = new Map();
    for (const target of targets) {
      const slug = await this.slugOf(target);
      if (slug) repos.set(slug, [...(repos.get(slug) ?? []), target]);
    }
    const next = new Map();
    await Promise.all([...repos].map(async ([slug, members]) => {
      const { branches, query } = buildQuery(slug, members);
      let repository = null;
      // 없는 번호가 섞이면 gh는 실패로 끝나도 나머지 답을 stdout에 준다.
      try { repository = JSON.parse((await exec("gh", ["api", "graphql", "-f", `query=${query}`])).stdout).data?.repository; } catch {}
      for (const target of members) {
        if (!repository) {
          const old = this.shown.get(target.address);
          if (old) next.set(target.address, { ...old, stale: true });
          continue;
        }
        const pr = prFor(target, repository, branches);
        if (pr) next.set(target.address, describePr(pr));
      }
    }));
    this.shown = next;
  }

  badge(t, address) {
    const pr = this.shown.get(address);
    if (!pr) return null;
    const [path, color] = ICONS[pr.kind];
    return h_flex().id(`pr-${address}`).h(18).gap(3).flex_none().items_center().text_size(11.5).text_color(t.dim)
      .hover(s => s.text_color(t.foreground)).cursor_pointer().when(Boolean(pr.stale), el => el.opacity(0.5)).tooltip(pr.stale ? `${pr.tip} · 새로 읽지 못함` : pr.tip)
      .on_click((_e, cx) => { cx.stop_propagation(); exec("xdg-open", [pr.url]); })
      .child(svg(path).size(13).flex_none().text_color(t[color])).child(`#${pr.number}`);
  }
}
