// GitHub에서 읽은 PR을 사이드바 아이콘 하나로 바꾼다. Herdr에 기대지 않아 node로 시험한다.

const PR_FIELDS = "number title url state mergeable updatedAt isInMergeQueue labels(first:20){nodes{name}} "
  + "commits(last:1){nodes{commit{statusCheckRollup{state contexts(first:100){totalCount nodes{... on CheckRun{conclusion} ... on StatusContext{state}}}}}}}";

const TITLE_MAX = 48;
const DEFAULT_BRANCHES = new Set(["main", "master"]);
const PASSED = new Set(["SUCCESS", "SKIPPED", "NEUTRAL"]);

export const slugFromRemote = url => /github\.com[:/]([\w.-]+\/[\w.-]+?)(?:\.git)?\s*$/.exec(url ?? "")?.[1] ?? null;

export function ticketFrom(label, spaceName) {
  const labeled = /^([\w.-]+\/[\w.-]+)#(\d+)$/.exec(label ?? "");
  if (labeled) return { slug: labeled[1], issue: Number(labeled[2]) };
  const number = /#(\d+)/.exec(spaceName ?? "")?.[1];
  return { slug: null, issue: number ? Number(number) : null };
}

export const workBranch = branch => branch && !DEFAULT_BRANCHES.has(branch) ? branch : null;

export function buildQuery(slug, targets) {
  const [owner, name] = slug.split("/");
  const branches = [...new Set(targets.map(t => t.branch).filter(Boolean))];
  const issues = [...new Set(targets.map(t => t.issue).filter(Boolean))];
  const parts = [
    ...branches.map((b, i) => `b${i}:pullRequests(headRefName:${JSON.stringify(b)},first:5,orderBy:{field:CREATED_AT,direction:DESC}){nodes{${PR_FIELDS}}}`),
    ...issues.map(n => `i${n}:issueOrPullRequest(number:${n}){... on PullRequest{${PR_FIELDS}} ... on Issue{closedByPullRequestsReferences(first:10,includeClosedPrs:true){nodes{${PR_FIELDS}}}}}`),
  ];
  return { branches, query: `query{repository(owner:${JSON.stringify(owner)},name:${JSON.stringify(name)}){${parts.join(" ")}}}` };
}

// 열린 PR이 먼저, 없으면 가장 최근에 머지된 PR. 머지 없이 닫힌 PR은 보이지 않는다.
export function pickPr(nodes) {
  const newest = state => (nodes ?? []).filter(pr => pr?.state === state)
    .sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))[0];
  return newest("OPEN") ?? newest("MERGED") ?? null;
}

export function prFor(target, repository, branches) {
  const byBranch = target.branch ? pickPr(repository[`b${branches.indexOf(target.branch)}`]?.nodes) : null;
  if (byBranch) return byBranch;
  const item = target.issue ? repository[`i${target.issue}`] : null;
  return pickPr(item?.closedByPullRequestsReferences?.nodes ?? (item?.state ? [item] : []));
}

export const createdPr = (number, repository) => {
  const item = repository[`i${number}`];
  return item?.state && item.number === number ? item : null;
};

export function describePr(pr) {
  const rollup = pr.commits?.nodes?.[0]?.commit?.statusCheckRollup;
  const total = rollup?.contexts?.totalCount ?? 0;
  const passed = (rollup?.contexts?.nodes ?? []).filter(c => PASSED.has(c.conclusion ?? c.state)).length;
  const checks = total ? `검사 ${passed}/${total} 통과` : "검사 없음";
  const title = pr.title.length > TITLE_MAX ? `${pr.title.slice(0, TITLE_MAX - 1).trimEnd()}…` : pr.title;
  const shown = (kind, label, detail) => {
    const status = [label, detail].filter(Boolean).join(" · ");
    return { kind, number: pr.number, url: pr.url, title, status, tip: `#${pr.number} ${title}\n${status}` };
  };
  if (pr.state === "MERGED") return shown("merged", "머지됨");
  if (pr.state === "CLOSED") return shown("closed", "머지 없이 닫힘");
  if (pr.mergeable === "CONFLICTING") return shown("failed", "충돌", checks);
  if (rollup?.state === "FAILURE" || rollup?.state === "ERROR") return shown("failed", "CI 실패", checks);
  if (pr.isInMergeQueue || pr.labels?.nodes?.some(l => l.name === "queue")) return shown("queued", "머지 큐 대기", checks);
  if (!rollup) return shown("unchecked", checks);
  return rollup.state === "SUCCESS" ? shown("passed", "CI 통과", checks) : shown("running", "CI 도는 중", checks);
}

// created: 세션이 만든 순서의 [{ slug, pr }]. 줄에는 닫히지 않은 마지막 PR을, 툴팁에는 새것부터 모두 보인다.
export function describeSession(created) {
  const all = created.map(({ slug, pr }) => ({ repo: slug.split("/")[1], ...describePr(pr) })).reverse();
  const last = all.find(pr => pr.kind !== "closed");
  if (!last) return null;
  const manyRepos = new Set(all.map(pr => pr.repo)).size > 1;
  const entries = all.map(pr => `${manyRepos ? `${pr.repo} ` : ""}#${pr.number} ${pr.title}\n${pr.status}`);
  return { ...last, tip: [`이 세션의 PR ${all.length}개`, ...entries].join("\n\n") };
}
