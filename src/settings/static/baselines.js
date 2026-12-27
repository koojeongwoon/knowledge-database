(() => {
  const {
    $,
    node,
    anchor,
    action,
    request,
    save,
    url,
    modal,
    field,
    input,
    form,
    badge,
    details,
    empty,
    diff,
    run,
    status,
    date,
  } = KB;
  const p = new URLSearchParams(location.search);
  const target = $("releases");
  const states = {
    pending: "검토 중",
    confirmed: "확정",
    rejected: "초안 폐기",
    retired: "사용 종료",
    revoked: "철회",
  };
  const mark = (s) =>
    badge(states[s], s === "confirmed" ? "good" : s === "pending" ? "wait" : s === "revoked" ? "bad" : "");
  const open = (key, id) => location.assign(url("/baselines", { [key]: id }));
  const label = (r) => r.name + " · " + r.version;
  const panel = (title, ...items) => node("section", "panel stack", node("h2", "", title), ...items);
  function uses(items) {
    return items.length
      ? node(
          "div",
          "rows",
          ...items.map((item) =>
            node(
              "div",
              "row",
              node("strong", "", item.project + " · " + item.task),
              node("p", "subtle", date(item.recorded_at, true)),
              node("p", "prewrap", item.tests || "기록한 테스트 없음"),
            ),
          ),
        )
      : empty("직접 등록한 사용 기록이 없습니다.");
  }
  function compare(data) {
    if (!data) return null;
    if (data.error) return node("p", "notice error", data.error);
    return panel(
      "이전 버전과 비교 · " + label(data),
      ...(data.files.length
        ? data.files.map((f) => details(f.path, diff(f.diff)))
        : [empty("이전 기준본과 같은 내용입니다.")]),
      details("이전 버전을 사용한 작업과 테스트", uses(data.uses)),
    );
  }
  async function draft(original = null) {
    const update = !!original?.draft_id;
    const picked = new Map((original?.documents || []).map((d) => [d.path, d.title]));
    if (!original && p.get("path")) picked.set(p.get("path"), p.get("path"));
    const name = input("name", original?.name, "text", true),
      version = input("version", update ? original.version : "", "text", true);
    name.maxLength = 160;
    version.maxLength = 80;
    name.placeholder = "예) 주문 정책";
    version.placeholder = "예) v1.0";
    if (update) {
      name.readOnly = true;
      version.readOnly = true;
    }
    const purpose = input("purpose", original?.purpose, "text", true);
    purpose.placeholder = "어느 업무에 언제 적용할지 적어 주세요.";
    const search = input("filter", "", "search");
    const chosen = node("div", "actions");
    const choices = node("div", "pick-list rows");
    let results = [],
      previous = null,
      next = null,
      lastQuery = "",
      sequence = 0;
    function render() {
      chosen.replaceChildren(
        ...[...picked.entries()].map(([path, title]) =>
          action(
            title + " ×",
            () => {
              picked.delete(path);
              render();
            },
            "action small",
          ),
        ),
      );
      if (!picked.size) chosen.append(node("span", "subtle", "선택한 문서가 없습니다."));
      choices.replaceChildren(
        ...results.map((doc) => {
          const tick = input("pick", doc.path, "checkbox");
          tick.checked = picked.has(doc.path);
          tick.onchange = () => {
            if (tick.checked) picked.set(doc.path, doc.title);
            else picked.delete(doc.path);
            render();
          };
          return node(
            "label",
            "check row",
            tick,
            node(
              "div",
              "",
              node("strong", "", doc.title),
              node("p", "subtle", doc.path),
              doc.index_status !== "ready" ? badge("색인 확인 필요", "wait") : null,
            ),
          );
        }),
      );
      if (!results.length) choices.append(empty("문서를 찾지 못했습니다."));
      const pager = node("div", "spread");
      if (previous) pager.append(action("이전", () => find(previous), "action small"));
      if (next) pager.append(action("다음", () => find(next), "action small"));
      choices.append(pager);
    }
    async function find(cursor = null) {
      const revision = ++sequence;
      const q = search.value;
      const data = await request(url("search", {
        q, cursor: q === lastQuery ? cursor : null, include_total: false,
      }));
      if (revision !== sequence) return;
      lastQuery = q;
      previous = data.prev_cursor;
      next = data.next_cursor;
      results = data.items;
      render();
    }
    search.onkeydown = (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        run(null, () => find());
      }
    };
    const controls = node(
      "div",
      "query-row",
      search,
      action("찾기", () => find(), "action small"),
    );
    modal(
      update ? "현재 원문으로 초안 갱신" : original ? "다음 버전 준비" : "새 기준본 준비",
      form(
        update ? "기존 초안 교체" : "초안 검토로 이동",
        async (values) => {
          if (!picked.size) throw new Error("문서를 하나 이상 선택하세요.");
          const result = await request("baselines/drafts", {
            body: {
              name: values.name,
              version: values.version,
              purpose: values.purpose,
              paths: [...picked.keys()],
              replacing: original?.draft_id || null,
              base_release_id: original?.release_id || original?.base_release_id || null,
            },
          });
          open("draft", result.draft_id);
        },
        node("div", "columns", field("이름", name), field("버전", version)),
        field("사용 목적", purpose),
        node("h3", "", "담은 문서"),
        chosen,
        field("내 지식에서 추가", controls),
        choices,
        node("p", "subtle", "선택한 문서의 현재 내용으로 초안을 만듭니다. 검토 후 별도로 확정합니다."),
      ),
    );
    await find();
  }
  function usage(item) {
    modal(
      "업무 사용 기록",
      node("p", "subtle", label(item) + "을 실제 사용한 업무를 직접 기록합니다. 외부로 전송하지 않습니다."),
      form(
        "기록 저장",
        async (values) => {
          await request("baselines/" + item.release_id + "/use", { body: values });
          location.reload();
        },
        field("프로젝트", input("project", "", "text", true)),
        field("작업", input("task", "", "text", true)),
        field("영향받는 테스트·검증 기록", input("tests", "", "textarea")),
      ),
    );
  }
  function packageFor(item, mode) {
    const original = mode === "original";
    const section = node("div", "stack");
    const passageFields = [];
    if (!original) {
      for (const doc of item.documents) {
        const raw = doc.markdown.replace(/^---[ \t]*\r?\n[\s\S]*?\n---[ \t]*(?:\r?\n|$)/, "");
        const text = input("passage", "", "textarea");
        text.placeholder = "위 원문에서 선택한 연속된 구절을 여기에 붙여넣으세요.";
        const area = input("full", raw, "textarea");
        area.readOnly = true;
        const group = details(
          doc.title,
          field("확정 본문", area),
          action(
            "선택 영역 가져오기",
            () => {
              const part = area.value.slice(area.selectionStart, area.selectionEnd);
              if (!part) throw new Error("원문에서 공유할 구절을 먼저 선택해 주세요.");
              text.value = part;
            },
            "action small",
          ),
          field("공유할 구절 · 비우면 제외", text),
        );
        group.open = passageFields.length === 0;
        section.append(group);
        passageFields.push([doc.path, text]);
      }
    }
    const destination = input("destination", original ? "개인 보관용" : "", "text", true);
    destination.maxLength = 210;
    modal(
      original ? "원본 ZIP 보관" : "대상별 공유 미리보기",
      node(
        "p",
        "subtle",
        original
          ? "전체 원문, 개인 메타데이터와 기준본 목록이 포함됩니다. 첨부 원본은 별도 백업에 포함됩니다."
          : "문서 제목과 경로는 제외합니다. 문장 안의 이름·링크 등은 직접 확인하세요. 받는 사람에게 자동으로 보내지 않습니다.",
      ),
      form(
        "포함될 내용 확인",
        async (values) => {
          const selection = {
            mode,
            destination: values.destination,
            passages: passageFields
              .filter(([, t]) => t.value.trim())
              .map(([path, t]) => ({ path, text: t.value })),
          };
          if (!original && !selection.passages.length)
            throw new Error("문서를 펼쳐 공유할 구절을 선택하거나 붙여넣어 주세요.");
          const base = "baselines/" + item.release_id;
          const preview = await request(base + "/preview", { body: selection });
          const previewDialog = modal(
            "내보낼 파일 확인",
            node(
              "div",
              "stack",
              node("p", "", preview.destination + " · " + Object.keys(preview.files).length + "개 파일"),
              ...Object.entries(preview.files).map(([name, text]) =>
                node("div", "", node("strong", "", name), node("pre", "pre-block", text)),
              ),
              node("p", "subtle", "ZIP SHA-256 · " + preview.sha256),
              action(
                "확인하고 ZIP 다운로드",
                async () => {
                  const data = await request(base + "/export", {
                    binary: true,
                    body: { ...selection, proof: preview.proof, confirmed: true },
                  });
                  save(data, item.name + "-" + item.version + "-" + mode + ".zip");
                  previewDialog.close();
                  document.querySelector("dialog[open]")?.close();
                  await release(item.release_id);
                  status("내보내기를 기록했습니다. 외부로 전송한 내용은 없습니다.");
                },
                "action solid",
              ),
            ),
          );
        },
        field(original ? "보관 목적" : "전달 대상", destination),
        section,
      ),
    );
  }
  function fileCard(doc, editMode) {
    const changed = doc.expected !== doc.current;
    const controls = node(
      "div",
      "actions",
      anchor(url("/documents", { path: doc.path }), "원문 열기", "action small"),
    );
    if (doc.current && !doc.archived && !doc.indexed)
      controls.append(
        action(
          "다시 색인",
          async () => {
            await request("reindex", { body: { paths: [doc.path] } });
            status("색인을 요청했습니다. 처리 후 새로고침하세요.");
          },
          "action small",
        ),
      );
    return node(
      "article",
      "row stack",
      node("div", "spread", node("h3", "", doc.title), controls),
      node(
        "div",
        "meta",
        badge(doc.visibility === "private" ? "개인 원문" : "공유 원문"),
        !doc.current
          ? badge("원문 없음", "bad")
          : doc.archived
            ? badge("보관된 원문", "wait")
            : changed
              ? badge("원문과 다름", "wait")
              : badge("원문 일치", "good"),
        doc.indexed ? badge("원문 색인 완료", "good") : badge("원문 색인 필요", "wait"),
      ),
      doc.tests?.length ? node("p", "subtle", "관련 작업·테스트 · " + [].concat(doc.tests).join(", ")) : null,
      changed && doc.diff.length ? details("현재 원문과 비교", diff(doc.diff)) : null,
      details(
        editMode ? "검토할 내용과 해시" : "확정한 내용과 해시",
        node("p", "subtle", doc.path),
        node("p", "subtle", "SHA-256 · " + doc.expected),
        node("pre", "pre-block", doc.markdown ?? "초안을 갱신해 현재 원문을 확인하세요."),
      ),
    );
  }
  async function pending(id) {
    const base = "baselines/drafts/" + id;
    const item = await request(base);
    const ok = action(
      "내용 확인 후 확정",
      async () => {
        if (
          !confirm(
            label(item) +
              "의 문서 " +
              item.documents.length +
              "개를 확정할까요? 확정한 파일은 이후 원문을 바꿔도 유지됩니다.",
          )
        )
          return;
        const release = await request(base + "/confirm", { body: { confirmed: true } });
        open("release", release.release_id);
      },
      "action solid",
    );
    ok.disabled = !item.ready;
    target.replaceChildren(
      panel(
        label(item),
        node("div", "actions", mark(item.status), item.purpose),
        item.ready
          ? node("p", "subtle", "원문과 색인 상태가 일치합니다. 아래 문서와 변경점을 검토하세요.")
          : node(
              "p",
              "notice error",
              "바뀐 원문은 초안을 갱신하고, 색인이 필요한 문서는 다시 색인한 뒤 새로고침하세요.",
            ),
        node(
          "div",
          "actions",
          ok,
          action("초안 갱신", () => draft(item)),
          action("새로고침", () => pending(id)),
          action(
            "초안 폐기",
            async () => {
              if (!confirm("초안을 폐기할까요? 원문은 유지됩니다.")) return;
              await request(base + "/reject", { body: { confirmed: true } });
              location.assign("/baselines");
            },
            "action warn",
          ),
        ),
      ),
      panel("검토할 문서", node("div", "rows", ...item.documents.map((d) => fileCard(d, true)))),
    );
    if (item.comparison) target.append(compare(item.comparison));
  }
  async function release(id) {
    const item = await request("baselines/" + id);
    const active = item.status === "confirmed";
    const controls = node("div", "actions");
    const change = async (next) => {
      const label =
        next === "retired"
          ? "이 기준본의 검색과 새 업무 사용을 종료합니다. 개인 원본 보관은 가능합니다."
          : "검색과 내보내기를 모두 중단합니다. 이미 받은 파일은 회수할 수 없습니다.";
      if (!confirm(label + " 계속할까요?")) return;
      await request("baselines/" + id + "/status", { body: { confirmed: true, status: next } });
      await release(id);
    };
    if (active && item.verified)
      controls.append(
        action("새 버전", () => draft(item), "action solid"),
        action("사용 기록", () => usage(item)),
        action("구절 공유", () => packageFor(item, "share")),
      );
    if (item.status !== "revoked" && item.verified)
      controls.append(action("원본 ZIP", () => packageFor(item, "original")));
    if (active) controls.append(action("사용 종료", () => change("retired"), "action quiet"));
    if (item.status !== "revoked") controls.append(action("철회", () => change("revoked"), "action warn"));
    target.replaceChildren(
      panel(
        label(item),
        node(
          "div",
          "actions",
          mark(item.status),
          item.purpose,
          item.verified ? badge("목록·원본·색인 검증 완료", "good") : badge("검증 실패", "bad"),
        ),
        node("p", "subtle", "확정 " + date(item.confirmed_at, true) + " · SHA-256 " + item.manifest_hash),
        item.error ? node("p", "notice error", item.error) : null,
        controls,
      ),
    );
    if (active && item.verified) {
      const q = input("q", p.get("q") || "", "search", true);
      q.placeholder = "이 버전 안에서만 검색";
      const out = node("div", "rows");
      const f = form(
        "검색",
        async (values) => {
          out.replaceChildren();
          const data = await request(url("baselines/" + id + "/search", values));
          if (data.warning) out.append(node("p", "notice", data.warning));
          if (!data.matches.length) out.append(empty("이 버전에서는 관련 근거를 찾지 못했습니다."));
          for (const match of data.matches)
            out.append(
              node(
                "article",
                "row",
                node("h3", "", match.title),
                node("p", "prewrap", match.content),
                node(
                  "p",
                  "subtle",
                  match.source_path + " · 구간 " + (match.chunk_index + 1) + " · " + match.sha256,
                ),
              ),
            );
        },
        field("기준본 검색", q),
      );
      f.className = "query-row";
      target.append(node("div", "panel", f, out));
      if (q.value) f.requestSubmit();
    }
    if (item.comparison) target.append(compare(item.comparison));
    if (item.documents.length)
      target.append(
        panel(
          "확정 문서 · " + item.documents.length,
          node("div", "rows", ...item.documents.map((d) => fileCard(d, false))),
        ),
      );
    target.append(
      panel("사용 기록", uses(item.uses)),
      panel(
        "내보내기 이력",
        item.exports.length
          ? node(
              "div",
              "rows",
              ...item.exports.map((x) =>
                node(
                  "div",
                  "row",
                  node("strong", "", x.destination),
                  node("p", "subtle", date(x.created_at, true) + " · " + x.document_paths.length + "건"),
                  details(
                    "경로와 파일 해시",
                    node("p", "prewrap", x.document_paths.join("\n") + "\n" + x.digest),
                  ),
                ),
              ),
            )
          : empty("내보낸 파일이 없습니다."),
      ),
    );
  }
  async function listing() {
    const q = input("q", p.get("q"), "search");
    q.placeholder = "이름·버전·사용 목적";
    const f = form("찾기", (values) => location.assign(url("/baselines", values)), field("기준본 찾기", q));
    f.className = "query-row";
    const data = await request(url("baselines", { q: q.value }));
    $("new-draft").hidden = data.configured === false;
    const row = (r) =>
      node(
        "div",
        "spread row",
        node(
          "div",
          "",
          node(
            "div",
            "actions",
            node("h3", "", label(r)),
            mark(r.status),
            r.changed ? badge("원문 변경 " + r.changed, "wait") : null,
          ),
          node("p", "subtle", r.purpose),
          node("p", "meta", r.documents + "개 문서 · " + date(r.created_at || r.confirmed_at)),
        ),
        r.status === "rejected"
          ? null
          : anchor(
              url("/baselines", r.draft_id ? { draft: r.draft_id } : { release: r.release_id, q: q.value }),
              r.draft_id ? "검토" : "열기",
              "action small",
            ),
      );
    const drafts = data.drafts.filter((d) => d.status === "pending");
    const active = data.releases.filter((r) => r.status === "confirmed");
    const history = [
      ...data.drafts.filter((d) => d.status === "rejected"),
      ...data.releases.filter((r) => r.status !== "confirmed"),
    ];
    target.replaceChildren(
      f,
      node(
        "div",
        "columns",
        panel(
          "검토할 초안 · " + drafts.length,
          drafts.length
            ? node("div", "rows", ...drafts.map(row))
            : data.configured === false
              ? anchor("/settings/edit", "저장소 연결", "action solid")
              : anchor("/documents", "내 지식에서 문서 고르기"),
        ),
        panel(
          "확정본 · " + active.length,
          active.length ? node("div", "rows", ...active.map(row)) : empty("사용 중인 확정본이 없습니다."),
        ),
      ),
    );
    if (history.length)
      target.append(details("종료·철회·폐기 이력", node("div", "rows", ...history.map(row))));
  }
  $("new-draft").onclick = () => run($("new-draft"), () => draft());
  run(null, async () => {
    if (p.get("release")) return release(p.get("release"));
    if (p.get("draft")) return pending(p.get("draft"));
    await listing();
    if (p.get("path") && !$("new-draft").hidden) await draft();
  });
})();
