(() => {
  const { $, node, status, run, request, badge, url, anchor, empty, date } = KB;
  $("today").textContent = new Date().toLocaleDateString("ko-KR", {
    year: "numeric",
    month: "long",
    day: "numeric",
    weekday: "long",
  });
  $("quick").onclick = () => Reader.editor();
  function task(title, number, href, tone = "") {
    return anchor(href, node("div", "spread", node("span", "", title), badge(number + "건", tone)), "row");
  }
  async function load() {
    const { recent, stats: s, configured } = await request("home");
    if (!configured) {
      $("quick").hidden = true;
      document.querySelector("header a[href='/inbox']").hidden = true;
    }
    if (!configured || !s.documents) {
      $("setup").hidden = false;
      $("setup").append(
        node(
          "div",
          "spread",
          node(
            "div",
            "",
            node("h2", "", configured ? "첫 문서를 준비해 보세요" : "저장소를 연결하면 기록할 수 있어요"),
            node(
              "p",
              "subtle",
              configured
                ? "빠른 기록으로 문서를 저장한 뒤 검색해 보세요. 기존 저장소의 자료는 색인 점검에서 불러올 수 있어요."
                : "설정에서 S3 또는 R2 저장소를 등록하고 검색 모델을 확인하세요.",
            ),
          ),
          configured
            ? anchor("/settings/data", "기존 자료 점검")
            : anchor("/settings/edit", "저장소 연결", "action solid"),
        ),
      );
    }
    $("recent").replaceChildren(
      ...recent.map((doc) => {
        const preview = node(
          "div",
          "recent-text",
          node("strong", "", doc.title),
          node(
            "div",
            "meta",
            (doc.path.startsWith("qa/") ? "저널" : "토픽") +
              " · " +
              (doc.opened_at ? "열어봄 " : "수정 ") +
              date(doc.opened_at || doc.updated_at),
            doc.index_status !== "ready" ? Reader.state(doc.index_status) : null,
          ),
        );
        return anchor(
          url("/documents", { path: doc.path }),
          node("div", "recent-line", Reader.icon(doc.path), preview, node("span", "row-arrow", "↗")),
          "row",
        );
      }),
    );
    if (!recent.length) $("recent").append(empty("저장하거나 열어 본 문서가 여기에 표시됩니다."));
    const tags = [...new Set(recent.flatMap((doc) => doc.tags))].filter((t) => t.length < 20).slice(0, 4);
    $("topics").replaceChildren(
      ...tags.map((t) => anchor(url("/documents", { q: t }), "# " + t, "topic-chip")),
    );
    const tasks = [
      ["색인 실패", s.failed, "/review?type=failed", "bad"],
      ["오늘 복습", s.due, "/learning", "wait"],
      ["검토 기한이 된 문서", s.expired, "/review?type=expiry", "wait"],
      ["비교할 문서 쌍", s.pairs, "/review?type=pairs"],
      ["학습 후보 검토", s.candidates, "/review?type=candidates", "wait"],
      ["원문이 바뀐 기준본", s.changed, "/review?type=baselines", "wait"],
      ["확정 전 초안", s.drafts, "/baselines"],
      ["진행 중인 학습", s.active, "/learning"],
    ].filter((row) => row[1]);
    $("todo").replaceChildren(...tasks.map((row) => task(...row)));
    if (!tasks.length) $("todo").append(empty("예정된 복습과 대기 중인 작업이 없습니다."));
    $("todo").append(anchor("/review", "검토함 열기 →", "row"));
    $("overview").replaceChildren(
      task("저장된 문서", s.documents, "/documents", "good"),
      task("검색 준비 중", s.pending, "/settings/data"),
      anchor("/documents?view=map", "문서 관계도 보기 →", "row"),
    );
  }
  run(null, load);
})();
