window.Reader = (() => {
  const { node, anchor, url, modal, input, field, action, form, request, badge, details, uid, select } = KB;
  const words = (s) =>
    s
      .split(/[,，\n]/)
      .map((t) => t.trim())
      .filter(Boolean);
  const lines = (s) =>
    s
      .split("\n")
      .map((t) => t.trim())
      .filter(Boolean);
  const join = (v, sep = ", ") => (Array.isArray(v) ? v.join(sep) : v || "");
  function state(value) {
    const statuses = {
      ready: ["검색 가능", "good"],
      pending: ["색인 대기", "wait"],
      processing: ["색인 중", "wait"],
      missing: ["색인 필요", "wait"],
      failed: ["색인 실패", "bad"],
      archived: ["보관됨", ""],
    };
    return badge(...(statuses[value] || ["상태 확인 중", ""]));
  }
  function icon(path) {
    const isTopic = path.startsWith("topics/");
    const el = node("span", "doc-icon" + (isTopic ? " topic" : ""));
    el.setAttribute("aria-hidden", "true");
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const p = document.createElementNS(svg.namespaceURI, "path");
    svg.setAttribute("viewBox", "0 0 24 24");
    p.setAttribute(
      "d",
      isTopic
        ? "M3 4q5-2 9 1 4-3 9-1v15q-5-2-9 1-4-3-9-1Zm9 1v15"
        : "M5 3h10l4 4v14H5ZM14 3v5h5M9 12h6M9 16h4",
    );
    svg.append(p);
    el.append(svg);
    return el;
  }
  function confirmSharing(values) {
    return new Promise((resolve) => {
      const labels = {
        title: "제목",
        body: "본문",
        tags: "태그",
        description: "요약",
        aliases: "별칭",
        conclusion: "결론",
        conditions: "적용 조건",
        exceptions: "예외",
        counter_evidence: "반대 근거",
        sources: "출처",
        reviewed_on: "검토일",
        expires_on: "검토 기한",
        supersedes: "대체 문서",
        references: "관련 작업과 테스트",
      };
      const check = input("acknowledge", "", "checkbox");
      const approve = action("공유 토픽으로 저장", () => preview.close("confirmed"), "action solid");
      approve.disabled = true;
      check.onchange = () => {
        approve.disabled = !check.checked;
      };
      const preview = modal(
        "공유 범위 확인",
        node(
          "p",
          "notice",
          "색인 후 로그인한 모든 사용자가 이 토픽을 검색할 수 있습니다. 본문 안의 개인정보와 출처를 확인하세요.",
        ),
        node(
          "div",
          "stack",
          ...Object.entries(labels)
            .filter(([key]) => values[key]?.length)
            .map(([key, label]) =>
              node(
                "div",
                "",
                node("strong", "", label),
                node(
                  "p",
                  key === "body" ? "pre-block" : "prewrap",
                  Array.isArray(values[key]) ? values[key].join("\n") : values[key],
                ),
              ),
            ),
          node("label", "check", check, "모든 사용자에게 공유할 내용을 확인했습니다."),
          approve,
        ),
      );
      preview.addEventListener("close", () => resolve(preview.returnValue === "confirmed"), { once: true });
    });
  }
  function editor(doc = null, seed = {}, onSaved = null) {
    const fm = doc?.metadata || seed;
    const title = input("title", doc?.title || seed.title, "text", true);
    title.placeholder = "나중에 찾기 쉬운 제목";
    title.maxLength = 210;
    const source = doc?.body || seed.body || "";
    const heading = source.match(/^\s*# ([^\r\n]+)(?:\r?\n)+/);
    const prefix = doc && heading?.[1] === doc.title ? heading[0] : "";
    const body = input("body", source.slice(prefix.length), "textarea", true);
    body.placeholder = "무엇을 알게 됐나요?  Markdown과 [[문서 제목]]을 쓸 수 있어요.";
    body.rows = 7;
    const tags = input("tags", join(fm.tags));
    tags.placeholder = "결제, 설계, 운영";
    const optional = (label, name, type = "text", value = fm[name]) => field(label, input(name, value, type));
    const extended = details(
      "결론과 근거 · 적용 조건 · 검토일",
      node(
        "div",
        "stack",
        optional("현재 결론", "conclusion", "textarea"),
        optional("적용 조건", "conditions"),
        optional("예외", "exceptions"),
        optional("반대 근거", "counter_evidence"),
        optional("출처 · 한 줄에 하나씩", "sources", "textarea", join(fm.sources, "\n")),
        node(
          "div",
          "columns",
          optional("내가 검토한 날", "reviewed_on", "date"),
          optional("다음 검토 기한", "expires_on", "date"),
        ),
        optional("대체한 문서 경로 · 한 줄에 하나씩", "supersedes", "textarea", join(fm.supersedes, "\n")),
        optional("관련 작업·테스트 · 한 줄에 하나씩", "references", "textarea", join(fm.references, "\n")),
      ),
    );
    const other = details(
      "요약과 별칭",
      node(
        "div",
        "stack",
        optional("요약", "description"),
        optional("별칭 · 쉼표로 구분", "aliases", "text", join(fm.aliases)),
      ),
    );
    const extras = [];
    if (doc?.path.startsWith("topics/")) {
      extras.push(
        field(
          "공개 범위",
          select(
            "visibility",
            { private: "나만 보기", public: "공유 · 로그인한 모든 사용자" },
            doc.visibility,
          ),
        ),
      );
    } else {
      extras.push(node("div", "meta", badge("나만 보기", "good"), "개인 저널로 저장합니다."));
      if (!doc && !seed.inbox_id)
        extras.push(
          details(
            "비공개 토픽에도 정리",
            node(
              "div",
              "stack",
              optional("토픽 이름", "topic_name"),
              optional("토픽에 덧붙일 내용", "topic_update_text", "textarea"),
              node("p", "subtle", "공유 중인 토픽에는 자동으로 추가하지 않습니다."),
            ),
          ),
        );
    }
    let dialog,
      requestId = uid(),
      prior = null;
    const editorForm = form(
      doc ? "변경 저장" : "기록 저장",
      async (values) => {
        values.tags = words(values.tags);
        values.aliases = words(values.aliases);
        for (const key of ["sources", "supersedes", "references"]) values[key] = lines(values[key]);
        for (const key of ["reviewed_on", "expires_on", "topic_name", "topic_update_text"]) {
          if (values[key] === "") values[key] = null;
        }
        if (values.visibility === "public") {
          if (!(await confirmSharing(values))) return;
          values.confirm_public = true;
        }
        if (doc) {
          values.body = prefix + values.body;
          values.path = doc.path;
          values.expected = doc.content_hash;
        } else {
          const fingerprint = JSON.stringify(values);
          if (prior && prior !== fingerprint) {
            if (!confirm("직전 요청이 이미 저장됐다면 새 기록이 생깁니다. 수정한 내용으로 새로 저장할까요?"))
              return;
            requestId = uid();
          }
          prior = fingerprint;
          values.request_id = requestId;
        }
        let endpoint = "note";
        if (seed.inbox_id) {
          endpoint = "inbox/promote";
          values.inbox_id = seed.inbox_id;
          values.inbox_sha256 = seed.inbox_sha256;
        }
        const result = await request(endpoint, { method: doc ? "PUT" : "POST", body: values });
        dialog.close();
        if (onSaved) return onSaved(result);
        if (result.details) sessionStorage.setItem("knowledge.saved", result.details);
        location.assign(url("/documents", { path: result.path }));
      },
      field("제목", title),
      field("본문", body),
      field("태그 · 쉼표로 구분", tags),
      extended,
      other,
      ...extras,
    );
    dialog = modal(doc ? "문서 편집" : "빠른 기록", editorForm);
    const initial = JSON.stringify([...new FormData(editorForm)]);
    const dirty = () => JSON.stringify([...new FormData(editorForm)]) !== initial;
    const leaving = (e) => {
      if (dialog.open && dirty()) {
        e.preventDefault();
        e.returnValue = true;
      }
    };
    window.addEventListener("beforeunload", leaving);
    dialog.addEventListener("close", () => window.removeEventListener("beforeunload", leaving));
    dialog.addEventListener("cancel", (event) => {
      if (
        editorForm.querySelector("button[type=submit]").disabled ||
        (dirty() && !confirm("저장하지 않은 변경을 버리고 닫을까요?"))
      )
        event.preventDefault();
    });
    dialog.classList.add("editor");
    title.focus();
  }
  function external(value, label) {
    if (!/^https?:\/\/[^\s]+$/i.test(value)) return node("span", "", label || value);
    const el = anchor(value, label || value, "outbound");
    el.target = "_blank";
    el.rel = "noopener noreferrer";
    return el;
  }
  function reference(value, label) {
    if (/^https?:\/\//i.test(value)) return external(value, label);
    if (/^(qa|topics)\/.+\.md$/.test(value)) {
      const name = value
        .split("/")
        .at(-1)
        .slice(0, -3)
        .replace(/^\d{4}-(.*)-[a-f0-9]{32}$/, "$1");
      const link = anchor(url("/documents", { path: value }), label || name, "wiki-link");
      link.title = value;
      return link;
    }
    if (/^inbox:[a-f0-9]{32}$/.test(value))
      return anchor(url("/inbox", { id: value.slice(6) }), label || "수집함 원문", "wiki-link");
    if (/^session:[a-f0-9-]{36}$/.test(value))
      return anchor(url("/learning", { id: value.slice(8) }), label || "학습 세션", "wiki-link");
    return node("span", "", label || value);
  }
  function highlight(target, text, terms) {
    if (!terms.length) {
      target.append(text);
      return;
    }
    const re = new RegExp(
      "(" + terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")",
      "gi",
    );
    text.split(re).forEach((part, i) => target.append(i % 2 ? node("mark", "", part) : part));
  }
  function attached(doc, name, image) {
    if (!doc.attachments?.includes(name)) return node("span", "subtle", "첨부 · " + name);
    const link = url("/api/library/asset", { path: doc.path, name });
    const a = anchor(link, name, "wiki-link");
    if (image && /\.(png|webp|jpe?g|gif|avif)$/i.test(name)) {
      const img = node("img");
      img.alt = name;
      img.loading = "lazy";
      img.src = link + "&preview=true";
      a.replaceChildren(img);
    }
    return a;
  }
  function inline(target, text, doc, terms) {
    const pattern =
      /(!?\[\[[^\]\n]+\]\]|!?\[[^\]\n]*\]\([^\n)]+\)|`[^`\n]+`|\*\*[^*\n]+\*\*|~~[^~\n]+~~|\*[^*\n]+\*)/g;
    text.split(pattern).forEach((part, i) => {
      if (!(i % 2)) {
        highlight(target, part, terms);
        return;
      }
      if (part.includes("[[")) {
        const [name, label] = part.slice(part.indexOf("[[") + 2, -2).split("|");
        if (name.startsWith("assets/")) target.append(attached(doc, name.slice(7), part.startsWith("!")));
        else
          target.append(
            anchor(
              url("/documents", /^(qa|topics)\/.+\.md$/.test(name) ? { path: name } : { q: name }),
              label || name,
              "wiki-link",
            ),
          );
      } else if (part.includes("](")) {
        const [label, href] = part.slice(part.indexOf("[") + 1, -1).split("](");
        if (/^(\.\/)?assets\//.test(href))
          target.append(attached(doc, href.split("/").at(-1), part.startsWith("!")));
        else target.append(external(href, label || href));
      } else {
        const n = part.startsWith("**") || part.startsWith("~~") ? 2 : 1;
        const tag = part.startsWith("`") ? "code" : part[0] === "~" ? "del" : n === 2 ? "strong" : "em";
        const el = node(tag);
        highlight(el, part.slice(n, -n), terms);
        target.append(el);
      }
    });
    return target;
  }
  function diagram(code) {
    const box = node("div", "diagram");
    box.append(
      action(
        "Mermaid 다이어그램 보기",
        () => {
          const frame = node("iframe");
          frame.title = "Mermaid 다이어그램";
          frame.sandbox = "allow-scripts";
          frame.referrerPolicy = "no-referrer";
          frame.srcdoc =
            "<!doctype html><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none';script-src 'unsafe-inline' https://cdn.jsdelivr.net;style-src 'unsafe-inline';img-src data:\">" +
            '<script src="https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js"></script><pre class="mermaid"></pre>' +
            '<script>if(window.mermaid) mermaid.initialize({startOnLoad:false,securityLevel:"strict"});' +
            'window.onmessage=async e=>{if(e.source!==parent)return;const p=document.querySelector("pre");p.textContent=e.data;' +
            'try{await mermaid.run({nodes:[p]})}catch{p.textContent="그림을 불러오지 못했습니다."}}</script>';
          frame.onload = () => frame.contentWindow.postMessage(code, "*");
          box.replaceChildren(frame);
        },
        "action small",
      ),
      node("span", "subtle", " 선택 시 별도 프레임에서 Mermaid 라이브러리를 불러옵니다."),
    );
    return box;
  }
  function markdown(doc, query = "") {
    const container = node("div", "prose");
    const terms = query.trim().split(/\s+/).filter(Boolean).slice(0, 18);
    const rows = doc.body.trim().split(/\r?\n/);
    if (rows[0]?.replace(/^#\s+/, "") === doc.title && rows[0].startsWith("# ")) rows.shift();
    let list = null;
    for (let i = 0; i < rows.length; i++) {
      const raw = rows[i];
      const match = raw.match(/^\s*(?:([-*+])|\d+\.)\s+(.+)/);
      if (match) {
        const tag = match[1] ? "ul" : "ol";
        if (!list || list.localName !== tag) {
          list = node(tag);
          container.append(list);
        }
        list.append(inline(node("li"), match[2], doc, terms));
        continue;
      }
      list = null;
      if (!raw.trim()) continue;
      if (/^\s*```/.test(raw)) {
        const lang = raw.trim().slice(3).trim();
        const code = [];
        while (++i < rows.length && !/^\s*```/.test(rows[i])) code.push(rows[i]);
        const text = code.join("\n");
        container.append(node("pre", "", node("code", "", text)));
        if (lang === "mermaid") container.append(diagram(text));
        continue;
      }
      if (raw.includes("|") && /^\s*\|?[\s:|-]*---[\s:|-]*$/.test(rows[i + 1] || "")) {
        const table = node("table");
        const line = (row, cell) =>
          node(
            "tr",
            "",
            ...row
              .trim()
              .replace(/^\||\|$/g, "")
              .split("|")
              .map((text) => inline(node(cell), text.trim(), doc, terms)),
          );
        table.append(node("thead", "", line(raw, "th")));
        const body = node("tbody");
        i++;
        while (i + 1 < rows.length && rows[i + 1].includes("|")) body.append(line(rows[++i], "td"));
        table.append(body);
        container.append(node("div", "table-scroll", table));
        continue;
      }
      if (/^(-{3,}|\*{3,})\s*$/.test(raw)) {
        container.append(node("hr"));
        continue;
      }
      const head = raw.match(/^(#{1,6})\s+(.+)/);
      const tag = head
        ? "h" + Math.min(6, Math.max(2, head[1].length))
        : raw.startsWith(">")
          ? "blockquote"
          : "p";
      container.append(inline(node(tag), head ? head[2] : raw.replace(/^>\s?/, ""), doc, terms));
    }
    return container;
  }
  return { editor, markdown, highlight, reference, state, icon };
})();
