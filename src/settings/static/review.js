(() => {
  const { $, node, request, status, run, badge, empty, date, url, action, anchor, field, input, details } =
    KB;
  let filter = new URLSearchParams(location.search).get("type") || "all",
    data;
  const noteField = () => input("note");
  const link = (path, label = "원문 열기") => anchor(url("/documents", { path }), label, "wiki-link");
  const section = (tag, title, ...body) =>
    node(
      "section",
      "panel stack",
      node("div", "actions", badge(tag, "wait"), node("h2", "", title)),
      ...body,
    );
  const finish = async (message) => {
    await load();
    status(message);
  };
  function comparison(d, title) {
    return node(
      "div",
      "compare-side",
      node(
        "p",
        "meta",
        title + " · " + date(d.updated_at, true),
        badge(d.visibility === "private" ? "나만 보기" : "공유"),
      ),
      node("h3", "", link(d.path, d.title)),
      node("p", "prewrap", d.claim),
      d.conditions ? node("p", "subtle", "적용 조건 · " + d.conditions) : null,
      d.exceptions ? node("p", "subtle", "예외 · " + d.exceptions) : null,
      d.counter_evidence ? node("p", "subtle", "반대 근거 · " + d.counter_evidence) : null,
      node(
        "div",
        "source-links",
        d.sources.length ? d.sources.map((s) => Reader.reference(s)) : "등록한 출처 없음",
      ),
    );
  }
  function pair(row) {
    const note = noteField();
    note.value = row.note || "";
    const choices = node("div", "actions");
    const decide = (label, decision, warning = "") =>
      action(
        label,
        async () => {
          if (warning && !confirm(warning)) return;
          await request("review/pair", {
            body: {
              older: row.older.path,
              newer: row.newer.path,
              fingerprint: row.fingerprint,
              decision,
              note: note.value,
            },
          });
          await finish(label + " 처리를 기록했습니다.");
        },
        "action small",
      );
    if (row.older.visibility === "private")
      choices.append(
        decide(
          "근거 추가",
          "append",
          "새 문서의 본문 전체를 앞 문서 끝에 출처와 함께 추가할까요? 두 문서 모두 유지됩니다.",
        ),
      );
    choices.append(
      decide(
        "교체",
        "replace",
        "이전 문서를 보관함으로 옮깁니다. 기존 기준본은 그대로 유지됩니다. 계속할까요?",
      ),
      decide("둘 다 유지", "keep"),
      decide("보류", "hold"),
      decide("제안 거절", "reject"),
    );
    return section(
      row.decision === "hold" ? "보류" : "비교 후보",
      row.reason,
      node("p", "subtle", "주제나 표현이 겹친 문서입니다. 적용 기간과 조건이 다른지도 확인해 주세요."),
      node("div", "columns", comparison(row.older, "이전 기록"), comparison(row.newer, "새 기록")),
      field("판단 이유 · 선택", note),
      choices,
    );
  }
  function candidate(row) {
    const note = noteField();
    const states = {
      pending: "승인 대기",
      approved: "저장 대기",
      committing: "저장 중",
      rejected: "거절",
      committed: "저장 완료",
    };
    const decide = async (approved) => {
      await request("candidate/" + row.candidate_id + "/review", { body: { approved, note: note.value } });
      await finish(
        approved
          ? "승인했습니다. 내 지식에 반영할 때 저장을 눌러 주세요."
          : "후보를 거절했습니다. 원문은 유지됩니다.",
      );
    };
    const controls = node("div", "stack");
    if (row.status === "pending")
      controls.append(
        field("판단 이유 · 선택", note),
        node(
          "div",
          "actions",
          action("승인", () => decide(true), "action solid"),
          action("거절", () => decide(false), "action warn"),
        ),
      );
    if (row.status === "approved" || (row.status === "committing" && row.can_retry)) {
      controls.append(
        action(
          "내 지식에 저장",
          async () => {
            const result = await request("candidate/" + row.candidate_id + "/commit", { method: "POST" });
            const path = result.candidate?.qa_file_path || result.qa_file_path;
            await finish("학습 후보를 저장했습니다.");
            if (path) $("notice").append(" ", link(path, "저장한 기록 보기"));
          },
          "action solid",
        ),
      );
    }
    if (row.qa_file_path) controls.append(link(row.qa_file_path, "저장된 문서"));
    return section(
      "학습 후보 · " + states[row.status],
      row.title,
      node("p", "subtle", row.description),
      node("p", "pre-block", row.content),
      row.topic_name
        ? node("p", "subtle", "토픽 · " + row.topic_name + " / " + (row.topic_update_text || ""))
        : null,
      node(
        "div",
        "source-links",
        anchor(url("/learning", { id: row.session_id }), "학습 기록 확인", "wiki-link"),
        ...(row.evidence_refs?.length
          ? row.evidence_refs.map((s) => Reader.reference(s))
          : ["등록한 근거 없음"]),
      ),
      row.approval_note ? node("p", "subtle", row.approval_note) : null,
      controls,
    );
  }
  function expiry(row) {
    const next = input("expires_on", "", "date"),
      note = noteField();
    note.value = row.note || "";
    const decide = async (decision) => {
      if (
        decision === "reviewed" &&
        row.visibility === "public" &&
        !confirm("공유 토픽의 검토일과 기한을 변경할까요?")
      )
        return;
      await request("review/expiry", {
        body: {
          expected: row.hash,
          path: row.path,
          decision,
          expires_on: next.value || null,
          note: note.value,
          confirm_public: row.visibility === "public",
        },
      });
      await finish("검토 상태를 변경했습니다.");
    };
    return section(
      row.decision === "hold" ? "보류" : "기한 도래",
      row.title,
      comparison(row, "검토 기한 " + row.expires_on),
      node("div", "columns", field("다음 기한 · 비우면 기한 해제", next), field("메모", note)),
      node(
        "div",
        "actions",
        action("검토 완료", () => decide("reviewed"), "action solid"),
        action("보류", () => decide("hold")),
        action("이번 버전 제외", () => decide("dismiss")),
      ),
    );
  }
  function failed(row) {
    return section(
      "색인 실패",
      row.file_path,
      node("p", "subtle", "시도 " + row.attempts + "회 · " + date(row.updated_at, true)),
      node(
        "div",
        "actions",
        link(row.file_path),
        action("다시 색인", async () => {
          await request("reindex", { body: { paths: [row.file_path] } });
          await finish("대기열에 등록했습니다.");
        }),
        anchor("/settings/data", "처리 상태 보기", "action quiet"),
      ),
    );
  }
  function changed(row) {
    return section(
      "기준본 확인",
      row.name + " · " + row.version,
      node(
        "p",
        "",
        row.title || row.path,
        " · ",
        row.missing ? "목록에 원문 없음" : row.archived_at ? "원문 보관됨" : "원문과 확정본이 달라졌습니다.",
      ),
      node(
        "div",
        "actions",
        anchor(url("/baselines", { release: row.release_id }), "변경점 보기"),
        row.missing ? null : link(row.path),
      ),
    );
  }
  function draw() {
    const done = data.candidates.filter((c) => ["committed", "rejected"].includes(c.status));
    const groups = {
      failed: ["색인 실패", data.jobs.filter((j) => j.status === "failed"), failed],
      candidates: ["학습 후보", data.candidates.filter((c) => !done.includes(c)), candidate],
      pairs: ["문서 비교", data.pairs, pair],
      expiry: ["검토 기한", data.expired, expiry],
      baselines: ["기준본 변경", data.changed, changed],
    };
    const count = Object.values(groups).reduce((n, [, items]) => n + items.length, 0);
    groups.history = ["학습 처리 이력", done, candidate];
    const tabs = $("review-filter");
    tabs.replaceChildren();
    for (const [key, [title, items]] of Object.entries({ all: ["전체", null], ...groups })) {
      const b = action(
        title + " " + (items ? items.length : count),
        () => {
          filter = key;
          history.replaceState(null, "", url("/review", { type: key }));
          draw();
        },
        "action small" + (key === filter ? " solid" : ""),
      );
      b.setAttribute("aria-pressed", String(filter === key));
      tabs.append(b);
    }
    const cards = [];
    for (const [key, [, items, render]] of Object.entries(groups)) {
      if (key !== filter && (filter !== "all" || key === "history")) continue;
      for (const item of items) cards.push(render(item));
    }
    $("items").replaceChildren(...cards);
    if (!cards.length)
      $("items").append(
        node(
          "div",
          "panel",
          empty(
            filter === "history"
              ? "학습 처리 이력이 없습니다."
              : "이 분류에는 검토를 기다리는 항목이 없습니다.",
          ),
          node("div", "actions", anchor("/inbox", "수집함 확인"), anchor("/settings/data", "저장소 점검")),
        ),
      );
  }
  async function load() {
    data = await request("review");
    draw();
  }
  $("reload").onclick = () => run($("reload"), load);
  run(null, load);
})();
