// 사이드바에 보이는 이름: "프로젝트 · 세션 목적". 실제 space 이름은 baton과 이슈 링크가 쓰므로 바꾸지 않는다.

export const projectOf = spaceName => (spaceName ?? "").replace(/\s*#\d+/, "").trim() || (spaceName ?? "");

export const purposeOf = title => title.replace(/\s*(?:#\d+|\(#\d+\))$/, "").trim() || title;

// "/backtest 영상 전략"처럼 빗금 명령으로 시작하는 제목은 경로가 아니다.
export const isPath = title => /^(?:[~/]\S*|[A-Za-z]:\\.*)$/.test((title ?? "").replace(/^[^\p{L}\p{N}~/]+/u, "").trim());

export const repeatsProject = (repo, project) => repo.toLowerCase().startsWith(project.toLowerCase());
