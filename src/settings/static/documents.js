(() => {
  const { $, node, request, action, anchor, status, run, url, badge, date, modal, details, empty, diff } = KB;
  const params = () => new URLSearchParams(location.search);
  const selected = (doc) => (doc.shared_id ? { shared: doc.shared_id } : { path: doc.path });
  const onMobile = () => matchMedia("(max-width:930px)").matches;
  let cache = null,
    searchKey = null,
    serial = 0,
    diagram = null;
  const votes = new Map();
  const adoptions = new Set();
  history.scrollRestoration = "manual";

  function remember() {
    history.replaceState(
      { ...history.state, y: scrollY, sidebar: document.querySelector(".results").scrollTop },
      "",
    );
  }
  function goto(next, opts = {}) {
    remember();
    history.pushState(opts, "", next);
    run(null, render);
  }
  function back() {
    if (history.state?.fromList) {
      history.back();
      return;
    }
    const p = params();
    ["path", "shared", "highlight", "view"].forEach((k) => p.delete(k));
    goto("/documents?" + p);
  }
  function search() {
    const p = Object.fromEntries(new FormData($("find")));
    if (["inbox", "baselines"].includes(p.scope)) {
      location.assign(url("/" + p.scope, { q: p.q }));
      return;
    }
    goto(url("/documents", p));
  }
  function behavior(type, doc, idx) {
    if (!cache?.search_id || !cache.items.some((item) => item.path === doc.path)) return;
    return request("/api/search-feedback/" + cache.search_id + "/behavior", {
      body: { action: type, file_path: doc.path, position: idx || null },
    });
  }
  async function vote(doc, helpful) {
    if (!cache?.search_id) return;
    const id = cache.search_id;
    const grades = new Map(votes.get(id) || []);
    if (doc) grades.set(doc.path, helpful);
    const select = (value) => [...grades].filter(([, v]) => v === value).map(([k]) => k);
    await request("/api/search-feedback/" + id, {
      method: "PUT",
      body: {
        expected_no_answer: false,
        relevant_paths: select(true),
        irrelevant_paths: select(false),
        satisfaction: doc ? (helpful ? "satisfied" : "partial") : "dissatisfied",
        result_feedback: [...grades].map(([path, v]) => ({ file_path: path, relevance_grade: v ? 3 : 0 })),
        notes: doc ? null : "찾는 답이 결과에 없습니다.",
      },
    });
    votes.set(id, grades);
    if (cache?.search_id !== id) return;
    status("검색 평가를 기록했습니다.");
    const feedback = $("inline-result");
    if (feedback)
      feedback.textContent = doc
        ? helpful
          ? "도움이 됐다고 기록했습니다."
          : "다른 결과가 필요하다고 기록했습니다."
        : "찾는 답이 없다고 기록했습니다.";
    $("no-result").textContent = doc ? "찾는 답 없음" : "평가 완료";
  }
  function showCount(data, filter) {
    const target = $("document-count");
    const { q, scope, section } = filter;
    if (filter.semantic) {
      const unavailable = data.warning && !data.items.length && !data.search_id;
      target.textContent = q.trim() && !unavailable ? "유사도순 · " + data.items.length + "건" : "유사도 검색";
      return;
    }
    if (data.total != null) {
      target.textContent = data.total.toLocaleString("ko-KR") + "개 문서";
    } else {
      const count = action(
        "전체 건수 보기",
        async () => {
          const result = await request(url("search/count", { q, scope, section }));
          if (cache !== data) return;
          if (result.warning) status(result.warning);
          data.total = result.total;
          if (scope === "storage") data.unlisted = result.unlisted;
          showCount(data, filter);
        },
        "action quiet small",
      );
      target.replaceChildren(count);
    }
    if (scope === "storage") {
      const info = data.unlisted == null
        ? "내 자료에 빠진 원문을 먼저 보여줍니다."
        : "내 자료에 빠진 원문 " + data.unlisted.toLocaleString("ko-KR") + "건";
      $("file-info").textContent = info + " · 보관한 문서는 제외합니다. 원문을 열면 내 자료에 추가됩니다.";
    }
  }
  function list(data, filter) {
    const list = $("document-list");
    list.replaceChildren();
    showCount(data, filter);
    $("browse-files").hidden = filter.scope !== "mine" || !data.configured || !!filter.q || !!filter.semantic;
    $("file-info").hidden = filter.scope !== "storage";
    $("no-result").hidden = !data.search_id;
    $("no-result").textContent = "찾는 답 없음";
    $("quick").hidden = !data.configured;
    if (!data.configured && filter.scope !== "shared") {
      list.append(anchor("/settings/edit", "먼저 내 저장소 연결하기", "action solid small"));
    }
    if (filter.semantic && !data.items.length) {
      if (!filter.q.trim()) {
        list.append(empty("찾고 싶은 내용을 문장으로 입력해 보세요."));
      } else {
        if (!data.warning) list.append(empty("의미가 가까운 문서를 찾지 못했습니다."));
        list.append(action("키워드로 검색", () => {
          $("keyword").checked = true;
          search();
        }, "action small"));
      }
    } else if (!data.items.length) {
      list.append(empty(filter.q ? "검색어를 줄이거나 범위를 바꿔보세요." : "이 범위에는 문서가 없습니다."));
      if (data.configured && filter.scope === "mine")
        list.append(
          anchor(
            url("/documents", { scope: "storage", q: filter.q, section: filter.section }),
            "저장소 원문에서 찾기",
            "action quiet small",
          ),
        );
    }
    const terms = filter.semantic ? [] : filter.q.split(/\s+/).filter(Boolean);
    for (const [idx, doc] of data.items.entries()) {
      const label = node("strong"),
        snippet = node("p", "snippet");
      Reader.highlight(label, doc.title, terms);
      Reader.highlight(snippet, doc.snippet, terms);
      const next = url("/documents", { ...filter, ...selected(doc) });
      const title = filter.semantic
        ? node("div", "ranked-title", node("span", "result-rank", String(idx + 1)), label)
        : label;
      const a = anchor(next, title, "doc-link");
      a.dataset.path = String(doc.shared_id || doc.path);
      a.append(
        snippet,
        node(
          "div",
          "meta",
          doc.path.startsWith("qa/") ? "저널" : "토픽",
          doc.storage_only
            ? badge("원문만 있음", "wait")
            : badge(doc.visibility === "public" ? "공유" : "나만 보기"),
          doc.updated_at ? date(doc.updated_at) : null,
          doc.storage_only || doc.index_status === "ready" ? null : Reader.state(doc.index_status),
        ),
      );
      if (doc.tags.length)
        a.append(
          node(
            "div",
            "meta",
            doc.tags
              .slice(0, 4)
              .map((x) => "#" + x)
              .join("  "),
          ),
        );
      a.onclick = (e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey) return;
        e.preventDefault();
        const opened = behavior("open", doc, idx + 1)?.catch(() => null);
        remember();
        history.replaceState({ ...history.state, selected: a.dataset.path }, "");
        history.pushState(
          { fromList: true, sidebar: document.querySelector(".results").scrollTop },
          "",
          next,
        );
        run(null, () => render(opened));
      };
      list.append(a);
    }
    $("pages").replaceChildren();
    const turn = (label, cursor) =>
      action(label, () => goto(url("/documents", { ...filter, page: null, cursor })), "action small");
    if (!filter.semantic && (data.prev_cursor || data.next_cursor)) {
      $("pages").append(
        data.prev_cursor ? turn("← 이전", data.prev_cursor) : node("span"),
        node("span", "subtle", data.page + "쪽"),
        data.next_cursor ? turn("다음 →", data.next_cursor) : node("span"),
      );
    } else if (!filter.semantic && data.page > 1) {
      $("pages").append(turn("첫 페이지로", null));
    }
    if (data.warning) status(data.warning);
  }

  function relations(doc) {
    const names = new Map(doc.relations.nodes.map((item) => [item.path, item.title]));
    const links = node("div", "source-links");
    doc.relations.edges.forEach((e) => {
      const to = e.source === doc.path;
      const path = to ? e.target : e.source;
      links.append(
        anchor(
          url("/documents", { path }),
          (e.kind === "suggested" ? "관계 후보 · " : to ? "이 문서에서 참조 → " : "이 문서를 참조 ← ") +
            names.get(path),
          "wiki-link",
        ),
      );
    });
    if (!links.childElementCount) links.append("연결된 문서가 없습니다.");
    return details(
      "연결된 문서 · " + doc.relations.edges.length,
      links,
      anchor("/documents?view=map", "관계도 보기", "action small"),
    );
  }
  function historyPanel(doc, revision) {
    const box = node("div", "rows");
    for (const item of doc.versions) {
      const match = item.content_hash === doc.content_hash;
      const compare = action(
        "비교·복원",
        async () => {
          const data = await request(url("compare", { path: doc.path, version_id: item.id }));
          const fields = {
            title: "제목",
            description: "요약",
            tags: "태그",
            aliases: "별칭",
            conclusion: "결론",
            conditions: "적용 조건",
            exceptions: "예외",
            counter_evidence: "반대 근거",
            sources: "출처",
            supersedes: "대체 문서",
            references: "참조",
            reviewed_on: "검토일",
            expires_on: "검토 기한",
            visibility: "공개 범위",
          };
          const display = (field, v) => {
            if (field === "visibility" && v === "private") return "나만 보기";
            if (field === "visibility" && v === "public") return "공유";
            return v == null ? "없음" : typeof v === "object" ? JSON.stringify(v) : String(v);
          };
          const dlg = modal(
            "이전 버전과 비교",
            node("p", "subtle", date(item.created_at, true) + " · " + item.reason),
            data.body_diff.length ? diff(data.body_diff) : empty("본문에는 변경이 없습니다."),
            ...data.metadata_changes.map((d) =>
              node(
                "div",
                "row prewrap",
                node("strong", "", fields[d.field] || d.field),
                " · " + display(d.field, d.before) + " → " + display(d.field, d.after),
              ),
            ),
            details("원본 변경점 전체", diff(data.diff)),
            details("당시 원문 전체", node("pre", "pre-block", data.markdown)),
          );
          if (!doc.archived_at && data.diff.length)
            dlg.append(
              action(
                "이 버전 복원",
                async () => {
                  if (
                    !confirm(
                      (data.visibility === "public" ? "복원하면 모든 사용자에게 공유됩니다.\n" : "") +
                        "현재 내용도 이력에 남기고 복원할까요?",
                    )
                  )
                    return;
                  await request("restore", {
                    body: { ...revision, version_id: item.id, confirm_public: data.visibility === "public" },
                  });
                  dlg.close();
                  await refresh("이전 버전으로 복원했습니다.");
                },
                "action solid",
              ),
            );
        },
        "action small",
      );
      box.append(
        node(
          "div",
          "spread row",
          node("div", "", item.reason, node("p", "subtle", date(item.created_at, true))),
          match ? badge("현재와 동일", "good") : compare,
        ),
      );
    }
    return details(
      "변경 이력 · " + doc.versions.length,
      doc.versions.length ? box : empty("첫 편집부터 이전 원문을 보관합니다."),
    );
  }
  const array = (value) => (Array.isArray(value) ? value : value ? [value] : []);
  function renderNote(doc, query, highlight, preview = false, opened) {
    const target = $("document-content");
    const fm = doc.metadata;
    const mine = !doc.shared_id;
    const editable = mine && !doc.read_only && !doc.archived_at;
    const revision = { path: doc.path, expected: doc.content_hash };
    $("preview-label").hidden = !preview;
    $("open-editor").hidden = !editable;
    $("open-editor").onclick = () =>
      Reader.editor(doc, {}, async () => {
        if (preview) {
          const next = params();
          next.set("path", doc.path);
          remember();
          history.pushState({ fromList: true }, "", "/documents?" + next);
        }
        await refresh("변경 내용을 저장했습니다.");
      });
    target.replaceChildren(
      node(
        "div",
        "meta",
        badge(doc.visibility === "public" ? "공유" : "나만 보기"),
        doc.archived_at ? null : badge("저장 완료", "good"),
        Reader.state(doc.index_status),
        doc.shared_id ? badge("읽기 전용") : null,
      ),
      node("h2", "doc-title", doc.title),
      node(
        "div",
        "meta",
        (doc.path.startsWith("qa/") ? "저널" : "토픽") + " · " + date(doc.updated_at, true) + " 수정",
        ...array(fm.tags).map((t) =>
          anchor(url("/documents", { q: t, scope: mine ? "mine" : "shared" }), "#" + t, "wiki-link"),
        ),
      ),
    );
    if (mine && doc.read_only)
      target.append(node("p", "notice error", "YAML 머리말을 해석할 수 없습니다. 원본을 확인하세요."));
    const summary = node("div", "summary-note");
    for (const [key, label] of [
      ["conclusion", "현재 결론"],
      ["conditions", "적용 조건"],
      ["exceptions", "예외"],
      ["counter_evidence", "반대 근거"],
    ]) {
      if (fm[key]) summary.append(node("section", "prewrap", node("strong", "", label), fm[key]));
    }
    if (summary.childElementCount) target.append(summary);
    else if (fm.description) target.append(node("p", "doc-sub", fm.description));
    const activity = doc.activity || { opened: 0, adopted: 0 };
    const summaryText = () =>
      "전체 버전에서 검색 결과를 열어 본 횟수 " +
      activity.opened +
      "회 · 근거로 직접 채택한 검색 " +
      activity.adopted +
      "건";
    const searchHistory = node("p", "subtle", summaryText());
    // Document loading and telemetry run in parallel. A late open must not undo a later adoption.
    const updateCounts = (result) => {
      if (!result?.activity) return;
      activity.opened = Math.max(activity.opened, result.activity.opened);
      activity.adopted = Math.max(activity.adopted, result.activity.adopted);
      searchHistory.textContent = summaryText();
    };
    opened?.then(updateCounts);
    const body = Reader.markdown(doc, query);
    target.append(body);
    if (mine && cache?.search_id && cache.items.some((i) => i.path === doc.path)) {
      const label = node("span", "", "이 문서에서 답을 찾았나요?");
      const key = cache.search_id + "/" + doc.path;
      const adopt = action(
        adoptions.has(key) ? "채택함" : "근거로 채택",
        async () => {
          if (adoptions.has(key)) return;
          updateCounts(await behavior("cite", doc));
          adoptions.add(key);
          adopt.textContent = "채택함";
          adopt.setAttribute("aria-pressed", "true");
          label.textContent = "이 검색의 근거로 채택했습니다.";
        },
        "action small",
      );
      adopt.setAttribute("aria-pressed", String(adoptions.has(key)));
      label.id = "inline-result";
      label.setAttribute("role", "status");
      target.append(
        node(
          "div",
          "review-inline",
          label,
          action("도움 됨", () => vote(doc, true), "action small"),
          action("다름", () => vote(doc, false), "action small"),
          adopt,
          anchor("/search-feedback/" + cache.search_id, "검색 경로", "action quiet small"),
        ),
      );
    }
    if (mine) {
      const controls = node("div", "actions doc-controls");
      if (editable) {
        controls.append(
          anchor(url("/learning", { path: doc.path }), "이 문서로 학습", "action small"),
          anchor(url("/baselines", { path: doc.path }), "기준본에 담기", "action small"),
          action(
            "검토 완료",
            async () => {
              if (doc.visibility === "public" && !confirm("공유 토픽의 검토일을 갱신할까요?")) return;
              const now = new Date();
              const day = new Date(now - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
              await request("note", {
                method: "PUT",
                body: { ...revision, reviewed_on: day, confirm_public: true },
              });
              await refresh("검토일을 기록했습니다.");
            },
            "action small",
          ),
        );
      }
      if (!doc.archived_at)
        controls.append(
          action(
            "다시 색인",
            async () => {
              await request("reindex", { body: { paths: [doc.path] } });
              await refresh("색인 대기열에 추가했습니다.");
            },
            "action quiet small",
          ),
        );
      controls.append(
        action(
          doc.archived_at ? "보관 해제" : "보관",
          async () => {
            if (
              !confirm(
                doc.archived_at
                  ? "내 지식과 검색 결과에 다시 표시할까요?"
                  : "원문과 기준본은 남기고 검색과 목록에서 숨길까요?",
              )
            )
              return;
            await request("archive", { body: { ...revision, archived: !doc.archived_at } });
            searchKey = null;
            goto(url("/documents", { scope: doc.archived_at ? "mine" : "archive", path: doc.path }));
          },
          "action quiet small",
        ),
      );
      target.append(controls);
      const sources = node("div", "source-links");
      const refs = [...array(fm.sources), ...array(fm.source_path)];
      if (fm.inbox_id && !refs.includes("inbox:" + fm.inbox_id)) refs.push("inbox:" + fm.inbox_id);
      sources.append(...refs.map((r) => Reader.reference(String(r))));
      if (!refs.length) sources.append("등록한 출처가 없습니다.");
      target.append(
        node("h3", "", "출처와 검토"),
        node(
          "div",
          "doc-sub",
          "검토일 " + (fm.reviewed_on || "미기록") + " · 검토 기한 " + (fm.expires_on || "미지정"),
        ),
        sources,
      );
      if (doc.attachments?.length)
        target.append(
          node(
            "div",
            "source-links",
            ...doc.attachments.map((name) =>
              anchor(
                url("/api/library/asset", { path: doc.path, name }),
                "첨부 다운로드 · " + name,
                "wiki-link",
              ),
            ),
          ),
        );
      for (const [key, label] of [
        ["supersedes", "대체한 문서"],
        ["references", "관련 작업·테스트"],
      ]) {
        if (array(fm[key]).length)
          target.append(
            node("h3", "", label),
            node("div", "source-links", ...array(fm[key]).map((r) => Reader.reference(String(r)))),
          );
      }
      for (const pair of doc.replacements || []) {
        const previous = pair.newer === doc.path;
        target.append(
          node(
            "p",
            "subtle",
            previous ? "교체한 이전 문서 · " : "이 문서를 대체한 기록 · ",
            Reader.reference(previous ? pair.older : pair.newer),
          ),
        );
      }
      const bases = node("div", "source-links");
      for (const item of doc.baselines) {
        bases.append(
          node(
            "div",
            "actions",
            anchor(
              url("/baselines", { release: item.release_id }),
              item.name + " · " + item.version,
              "wiki-link",
            ),
            item.content_hash === doc.content_hash
              ? badge("원문 일치", "good")
              : badge("원문과 다름", "wait"),
            ...(item.uses || []).map((u) =>
              badge("사용 · " + u.project + " / " + u.task + (u.tests ? " · " + u.tests : "")),
            ),
            ...(item.destinations || []).map((t) => badge("내보낸 대상 · " + t)),
          ),
        );
      }
      target.append(
        relations(doc),
        details("검색에서 사용한 기록", searchHistory),
        details(
          "연결된 기준본 · " + doc.baselines.length,
          doc.baselines.length ? bases : empty("아직 연결된 기준본이 없습니다."),
        ),
        historyPanel(doc, revision),
      );
    }
    target.append(
      details(
        "원본 정보",
        node(
          "div",
          "source-links",
          doc.path,
          "SHA-256 · " + doc.content_hash,
          node("pre", "pre-block", JSON.stringify(doc.metadata, null, 2)),
        ),
      ),
    );
    if (preview) return;
    $("pane").focus({ preventScroll: true });
    window.scrollTo(0, onMobile() ? 0 : Math.max(0, $("browser").getBoundingClientRect().top + scrollY - 20));
    if (highlight) {
      const needle = highlight.trim().replace(/\s+/g, " ").substring(0, 35);
      const match =
        Array.from(body.children).find((n) => n.textContent.replace(/\s+/g, " ").includes(needle)) ||
        body.querySelector("mark");
      if (match) {
        match.classList.add("focused-line");
        match.scrollIntoView({ block: "center" });
      }
    }
  }
  async function mapView(rev) {
    const data = await request("graph");
    if (rev !== serial) return;
    $("map-links").replaceChildren();
    if (!data.nodes.length) {
      $("map").replaceChildren(empty("문서를 저장하면 관계도가 만들어집니다."));
      return;
    }
    const ids = new Map(data.nodes.map((d, i) => [d.path, String(i)]));
    diagram = cytoscape({
      container: $("map"),
      elements: [
        ...data.nodes.map((d) => ({
          data: {
            id: ids.get(d.path),
            label: d.title.slice(0, 24),
            path: d.path,
            topic: +d.path.startsWith("topics/"),
          },
        })),
        ...data.edges.map((e) => ({
          data: { source: ids.get(e.source), target: ids.get(e.target), kind: e.kind },
        })),
      ],
      style: [
        {
          selector: "node",
          style: {
            "background-color": "#39846a",
            label: "data(label)",
            width: 21,
            height: 21,
            "font-size": 12,
            "text-margin-y": -5,
            "text-background-color": "white",
            "text-background-opacity": 0.85,
            color: "#173a2f",
          },
        },
        { selector: "node[topic=1]", style: { "background-color": "#c08b31", shape: "round-rectangle" } },
        {
          selector: "edge",
          style: {
            width: 1.6,
            "line-color": "#6e9d89",
            "target-arrow-color": "#6e9d89",
            "target-arrow-shape": "triangle",
            "curve-style": "bezier",
          },
        },
        { selector: 'edge[kind="suggested"]', style: { "line-style": "dashed", "line-color": "#9fa9a2" } },
      ],
      layout: {
        name: data.nodes.length > 150 ? "grid" : "cose",
        animate: false,
        nodeRepulsion: 18000,
        padding: 32,
      },
    });
    diagram.on("tap", "node", (e) => goto(url("/documents", { path: e.target.data("path") })));
    $("map-fit").onclick = () => diagram.fit(undefined, 32);
    $("map-links").append(
      details(
        "문서 목록 · " + data.nodes.length,
        node(
          "div",
          "source-links",
          ...data.nodes.map((d) => anchor(url("/documents", { path: d.path }), d.title, "wiki-link")),
        ),
      ),
    );
  }
  async function refresh(message) {
    searchKey = null;
    await render();
    status(message);
  }
  async function render(opened) {
    const rev = ++serial;
    const p = params();
    const view = p.get("view") === "map";
    diagram?.destroy();
    diagram = null;
    $("browser").hidden = view;
    $("map-panel").hidden = !view;
    status(sessionStorage.getItem("knowledge.saved") || "");
    sessionStorage.removeItem("knowledge.saved");
    if (view) return mapView(rev);
    const scope = p.get("scope") || "mine";
    const semantic = scope === "mine" && ["1", "true"].includes(p.get("semantic"));
    if (semantic && (p.has("page") || p.has("cursor"))) {
      // Old mixed-search bookmarks now open the single ranked list.
      p.delete("page");
      p.delete("cursor");
      history.replaceState(history.state, "", "/documents?" + p);
    }
    const filter = {
      q: (p.get("q") || "").slice(0, 300),
      scope,
      section: p.get("section") || "all",
      cursor: p.get("cursor"),
      page: !p.has("cursor") && p.has("page") ? Math.max(1, Number(p.get("page")) || 1) : null,
      semantic: semantic ? "1" : "",
    };
    $("document-search").value = filter.q;
    $("document-search").placeholder = semantic ? "찾고 싶은 내용이나 질문"
      : scope === "storage" ? "파일명, 경로, 등록한 제목" : "제목, 내용, 태그, 경로";
    $("scope").value = filter.scope;
    $("section").value = filter.section;
    $("search-mode").hidden = scope !== "mine";
    $(semantic ? "semantic" : "keyword").checked = true;
    $("similarity-hint").hidden = !semantic;
    const id = p.get("shared"),
      path = p.get("path"),
      key = url("search", semantic ? filter : { ...filter, include_total: false });
    const active = !!(id || path);
    $("browser").classList.toggle("open", active);
    $("back").hidden = !active;
    $("preview-label").hidden = true;
    $("open-editor").hidden = true;
    $("document-content").replaceChildren(
      empty(active ? "문서를 불러오는 중입니다." : "목록에서 문서를 선택하세요."),
    );
    if (key !== searchKey) {
      cache = null;
      searchKey = null;
      $("document-list").replaceChildren();
      $("pages").replaceChildren();
      $("no-result").hidden = $("browse-files").hidden = $("file-info").hidden = true;
      $("document-count").textContent = "목록을 불러오는 중입니다.";
      let data;
      try {
        data = await request(key);
      } catch (error) {
        if (rev !== serial) return;
        $("document-count").textContent = "목록을 불러오지 못했습니다.";
        const retry = filter.cursor && error.code === 422
          ? action("첫 페이지로", () => goto(url("/documents", { ...filter, cursor: null })), "action small")
          : action("다시 시도", () => render(), "action small");
        $("document-list").replaceChildren(retry);
        throw error;
      }
      if (rev !== serial) return;
      cache = data;
      searchKey = key;
      list(data, filter);
    }
    document.querySelectorAll(".doc-link").forEach((el) => {
      if (el.dataset.path === (id || path)) el.setAttribute("aria-current", "true");
      else el.removeAttribute("aria-current");
      if (!active && el.dataset.path === history.state?.selected) el.focus({ preventScroll: true });
    });
    document.querySelector(".results").scrollTop = history.state?.sidebar || 0;
    if (!active) {
      window.scrollTo(0, history.state?.y || 0);
      if (filter.scope === "storage" || onMobile() || !cache.items.length) return;
      const first = cache.items[0];
      const data = await request(
        first.shared_id ? "shared/" + first.shared_id : url("note", { path: first.path, preview: true }),
      );
      if (rev === serial) {
        renderNote(data, semantic ? "" : filter.q, null, true);
        $("document-list").firstElementChild?.setAttribute("aria-current", "true");
      }
      return;
    }
    const data = await request(id ? "shared/" + encodeURIComponent(id) : url("note", { path }));
    if (rev !== serial) return;
    if (filter.scope === "storage") {
      // Retain the user's page, position and order while reflecting this first open.
      const item = cache.items.find((entry) => entry.path === path && entry.storage_only);
      if (item) {
        Object.assign(item, {
          title: data.title,
          updated_at: data.updated_at,
          visibility: data.visibility,
          index_status: data.index_status,
          storage_only: false,
        });
        if (cache.unlisted != null) cache.unlisted = Math.max(0, cache.unlisted - 1);
        list(cache, filter);
        for (const el of document.querySelectorAll(".doc-link")) {
          if (el.dataset.path === path) el.setAttribute("aria-current", "true");
        }
        document.querySelector(".results").scrollTop = history.state?.sidebar || 0;
      }
    }
    renderNote(data, semantic ? "" : filter.q, p.get("highlight"), false, opened);
  }
  $("find").onsubmit = (e) => {
    e.preventDefault();
    search();
  };
  $("scope").onchange = () => {
    $("keyword").checked = true;
    search();
  };
  $("search-mode").onchange = search;
  $("section").onchange = search;
  $("quick").onclick = () => Reader.editor();
  $("back").onclick = back;
  $("no-result").onclick = () => run($("no-result"), () => vote(null, false));
  $("map-open").onclick = () => goto("/documents?view=map", { fromList: true });
  $("map-close").onclick = back;
  window.onpopstate = () => run(null, render);
  document.addEventListener("keydown", (e) => {
    if (
      e.defaultPrevented ||
      document.querySelector("dialog[open]") ||
      e.target.matches("input,textarea,select")
    )
      return;
    if (e.key === "Escape" && (params().has("path") || params().has("shared") || params().has("view")))
      back();
    if (e.key === "/" && !$("browser").classList.contains("open")) {
      e.preventDefault();
      $("document-search").focus();
    }
  });
  run(null, render);
})();
