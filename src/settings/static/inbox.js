(() => {
  const {
    $,
    node,
    request,
    run,
    action,
    anchor,
    status,
    form,
    field,
    input,
    modal,
    url,
    badge,
    date,
    empty,
  } = KB;
  const stages = { pending: "미검토", reviewed: "검토 완료", hold: "보류", dismiss: "제외" };
  const formats = {
    metadata_only: "링크만 보관",
    available: "본문 확인 가능",
    readable: "텍스트 형식",
    too_large: "본문 2 MiB 초과",
    unsupported: "추출 미지원",
    invalid_text: "본문 읽기 실패",
  };
  const p = new URLSearchParams(location.search);
  $("q").value = p.get("q") || "";
  const heading = (item, stage, format) =>
    node(
      "div",
      "meta",
      badge(formats[format] || "읽기 확인 필요", format === "available" ? "good" : ""),
      badge(stages[stage] || stages.pending, stage === "reviewed" ? "good" : stage === "hold" ? "wait" : ""),
      date(item.created_at),
      item.size ? " · " + Math.ceil(item.size / 1024).toLocaleString() + " KiB" : null,
    );
  function capture(type, original = {}) {
    const file = type === "file",
      link = type === "link";
    const fields = [];
    const note = input("note", original.note, "textarea");
    const filename = input("file", "", "file", true);
    const linkUrl = input(link ? "url" : "original_url", original.url, "url", link);
    if (file)
      fields.push(
        field("파일", filename),
        node(
          "p",
          "subtle",
          "파일은 최대 25 MiB입니다. 본문 학습에는 2 MiB 이하의 UTF-8 텍스트·Markdown·JSON·CSV를 쓸 수 있습니다.",
        ),
      );
    else {
      fields.push(
        field(link ? "URL" : "원문 URL · 선택", linkUrl),
        field(link ? "제목 · 선택" : "제목", input("title", original.title, "text", !link)),
      );
      if (!link) fields.push(field("직접 확인한 본문 · Markdown", input("content", "", "textarea", true)));
      else fields.push(node("p", "subtle", "URL과 메모만 보관합니다. 서버가 페이지에 방문하지 않습니다."));
    }
    fields.push(field("메모 · 선택", note));
    const dlg = modal(
      file ? "파일 올리기" : link ? "링크 보관" : "본문 붙여넣기",
      form(
        "수집함에 저장",
        async (v, f) => {
          if (file && filename.files[0].size > 25 * 1024 * 1024) throw new Error("파일은 최대 25 MiB입니다.");
          if (link) v.title = v.title || null;
          if (!file && !link) v.original_url = v.original_url || null;
          const item = await request(file ? "/api/inbox/files" : link ? "/api/inbox/links" : "inbox/text", {
            body: file ? new FormData(f) : v,
          });
          dlg.close();
          $("q").value = "";
          $("stage").value = "";
          await load();
          await open(item.id);
        },
        ...fields,
      ),
    );
  }
  async function open(id) {
    const data = await request("inbox/" + encodeURIComponent(id));
    const { item, review, content, content_status: format, fingerprint, linked } = data;
    const src = item.url || item.source?.original_url;
    const actions = node("div", "actions");
    const decision = review?.decision || "pending";
    const note = input("note", review?.note);
    const change = async (decision) => {
      await request("inbox/review", { body: { item_id: id, decision, note: note.value, fingerprint } });
      dlg.close();
      await load();
      await open(id);
    };
    const dlg = modal(
      item.title,
      node(
        "div",
        "stack",
        heading(item, decision, format),
        item.note ? node("p", "subtle", item.note) : null,
        src ? Reader.reference(src) : null,
        item.type === "file" ? anchor("/api/inbox/" + id + "/file", "원본 파일 받기", "wiki-link") : null,
        item.extraction?.complete === false
          ? node("p", "notice error", "일부만 추출한 자료입니다. 원본과 대조하세요.")
          : null,
        ...(item.extraction?.warnings || []).map((msg) => node("p", "subtle", msg)),
        content
          ? node("pre", "pre-block inbox-text", content)
          : node(
              "p",
              "notice",
              "읽을 수 있는 본문이 없습니다. 자기 진단을 하거나 직접 확인한 본문을 넣어 주세요.",
            ),
        ...linked.map((doc) =>
          anchor(url("/documents", { path: doc.path }), "저장한 문서 · " + doc.title, "wiki-link"),
        ),
        field("검토 메모", note),
        actions,
      ),
    );
    if (content) {
      if (decision === "reviewed") {
        if (!linked.length)
          actions.append(
            action(
              "내 지식으로 정리",
              () => {
                dlg.close();
                Reader.editor(null, {
                  title: item.title.slice(0, 210),
                  body: content,
                  inbox_id: id,
                  inbox_sha256: fingerprint,
                  sources: ["inbox:" + id, ...(src ? [src] : [])],
                  reviewed_on: review.updated_at.slice(0, 10),
                });
              },
              "action solid",
            ),
          );
      } else actions.append(action("검토 완료", () => change("reviewed"), "action solid"));
      actions.append(anchor(url("/learning", { inbox: id }), "이 자료로 학습"));
    } else {
      actions.append(
        action(
          "본문 추가",
          () => {
            dlg.close();
            capture("text", item);
          },
          "action solid",
        ),
        anchor(url("/learning", { diagnose: id, topic: item.title }), "자기 진단"),
      );
    }
    if (decision !== "hold") actions.append(action("보류", () => change("hold")));
    if (decision !== "dismiss") actions.append(action("검토 제외", () => change("dismiss"), "action quiet"));
    if (decision !== "pending")
      actions.append(action("미검토로 되돌리기", () => change("pending"), "action quiet"));
  }
  async function load() {
    let data;
    try {
      data = await request(url("inbox", { q: $("q").value }));
    } catch (error) {
      if (!error.setup) {
        $("inbox-list").replaceChildren(empty("수집 자료를 읽지 못했습니다."));
        throw error;
      }
      $("file-open").parentElement.hidden = true;
      $("filter").hidden = true;
      $("inbox-list").replaceChildren(
        node("p", "subtle", "파일·링크와 직접 입력한 내용을 저장하려면 먼저 저장소를 연결하세요."),
        anchor("/settings/edit", "저장소 연결", "action solid"),
      );
      return;
    }
    const list = data.items.filter(
      (item) => !$("stage").value || (item.review?.decision || "pending") === $("stage").value,
    );
    $("count").textContent = list.length + "개";
    $("inbox-list").replaceChildren(
      ...list.map((item) =>
        node(
          "div",
          "spread row",
          node(
            "div",
            "",
            heading(item, item.review?.decision, item.content_status),
            node("h3", "", item.title),
            node("p", "subtle", item.note || item.url || item.content_type || ""),
          ),
          action("열어보기", () => open(item.id), "action small"),
        ),
      ),
    );
    if (!list.length)
      $("inbox-list").append(empty("표시할 자료가 없습니다. 링크나 파일, 직접 읽은 본문을 추가해 보세요."));
  }
  $("filter").onsubmit = (e) => {
    e.preventDefault();
    run(null, load);
  };
  $("stage").onchange = () => run(null, load);
  for (const name of ["file", "text", "link"]) $(name + "-open").onclick = () => capture(name);
  run(null, async () => {
    await load();
    if (p.get("id") && !$("filter").hidden) await open(p.get("id"));
  });
})();
