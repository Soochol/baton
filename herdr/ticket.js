import { exec, spaces, terminals, shared, setShared } from "herdr";
const trace = (msg) => { const prev = shared("my-sheet-side.trace") ?? []; if (prev.at(-1)?.endsWith(msg)) return; setShared("my-sheet-side.trace", [...prev.slice(-20), new Date().toISOString() + " " + msg]); };

const TICKET_LABEL = "harness.ticket";

function labelUrl(addresses) {
  for (const t of terminals()) {
    if (!addresses.has(t.address)) continue;
    const m = /^([\w.-]+\/[\w.-]+)#(\d+)$/.exec(t.labels?.[TICKET_LABEL] ?? "");
    if (m) return `https://github.com/${m[1]}/issues/${m[2]}`;
  }
  return null;
}

async function spaceUrl(space) {
  const number = /#(\d+)/.exec(space?.name ?? "")?.[1];
  if (!number || !space.folder) return null;
  const r = await exec("git", ["-C", space.folder, "remote", "get-url", "origin"], { on: space.machine });
  const slug = /github\.com[:/]([\w.-]+\/[\w.-]+?)(?:\.git)?\s*$/.exec(r?.stdout ?? "")?.[1];
  return slug ? `https://github.com/${slug}/issues/${number}` : null;
}

export const LINK_ICON = "mods/my-sheet-side/link.svg";

export function trackLinkHover(view, id, control, cx) {
  trace(`move id=${id} control=${control} hot=${view.linkHot}`);
  const hot = control ? id : view.linkHot === id ? null : view.linkHot;
  if (hot !== view.linkHot) { view.linkHot = hot; cx.notify(); }
}

export async function openSpaceTicket(spaceId, address) {
  const space = spaces().find(s => s.id === spaceId);
  const addresses = new Set(address ? [address] : (space?.tabs ?? []).flatMap(tab => tab.terminals ?? []).map(t => t.terminal ?? t.address));
  const url = labelUrl(addresses) ?? await spaceUrl(space);
  if (url) await exec("xdg-open", [url]);
}
