(() => {
  const {
    $,
    node,
    request,
    form,
    modal,
    action,
    anchor,
    url,
    badge,
    date,
    run,
    status,
    select,
    field,
    input,
    empty,
    details,
    uid,
  } = KB;
  const p = new URLSearchParams(location.search);
  const target = $("study");
  const dimensions = {
    retrieval: "인출",
    comprehension: "원리 이해",
    near_transfer: "유사 상황 적용",
    far_transfer: "새 상황 적용",
  };
  const conf = { low: "낮음", medium: "보통", high: "높음" };
  const grade = {
    mastered: "독립적으로 설명 가능",
    partial: "빠진 내용이 있음",
    misconception: "잘못 이해함",
    unknown: "모름",
    unverifiable: "확인하기 어려움",
  };
  const openSession = (id) => location.assign(url("/learning", { id }));
  const panel = (title, ...body) => node("section", "panel stack", node("h2", "", title), ...body);
  const list = (arr, fn, msg) => (arr.length ? node("div", "rows study-list", ...arr.map(fn)) : empty(msg));
  function diagnose() {
    const dlg = modal(
      "자기 진단",
      node("p", "subtle", "원문 확인 전의 생각을 기록합니다. 숙달도와 복습 일정에는 반영하지 않습니다."),
      form(
        "진단 기록",
        async (values) => {
          await request("study/diagnose", { body: { ...values, inbox_id: p.get("diagnose") } });
          dlg.close();
          location.assign("/learning");
        },
        field("주제", input("topic", (p.get("topic") || "").slice(0, 210), "text", true)),
        field("지금 아는 내용과 확인할 점", input("answer", "", "textarea", true)),
      ),
    );
  }
  async function begin() {
    const request_id = uid();
    const chosen = select("path", {});
    chosen.required = true;
    let title = "";
    const topic = input("topic");
    const fields = [];
    if (p.get("inbox")) {
      const source = await request("inbox/" + encodeURIComponent(p.get("inbox")));
      title = source.item.title;
      fields.push(node("p", "subtle", "수집함 미검증 자료 · " + title));
    } else {
      const query = input("query", "", "search");
      query.placeholder = "문서 제목 또는 태그";
      async function find() {
        const results = await request(url("search", { q: query.value, size: 50, include_total: false }));
        chosen.replaceChildren();
        if (p.get("path")) {
          const doc = await request(url("note", { path: p.get("path") }));
          chosen.add(new Option(doc.title, doc.path, true, true));
        }
        for (const r of results.items) if (r.path !== p.get("path")) chosen.add(new Option(r.title, r.path));
        if (!chosen.length) chosen.add(new Option("학습할 문서를 먼저 저장하세요.", ""));
        topic.placeholder = chosen.selectedOptions[0]?.text || "";
      }
      chosen.onchange = () => {
        topic.placeholder = chosen.selectedOptions[0]?.text || "";
      };
      fields.push(
        field("내 지식에서 찾기", query),
        action("문서 찾기", find, "action small"),
        field("학습할 문서", chosen),
      );
      query.onkeydown = (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          run(null, find);
        }
      };
      await find();
    }
    topic.placeholder = topic.placeholder || title;
    fields.push(
      field("학습 주제 · 비우면 자료 제목", topic),
      field("목표", input("goal", "스스로 설명하고 적용하기", "text", true)),
      node(
        "div",
        "columns",
        field(
          "수준",
          select("level", { beginner: "입문", practical: "실무", advanced: "심화" }, "practical"),
        ),
        field("계획 시간", select("duration", { 10: "10분", 20: "20분", 30: "30분", 60: "1시간" }, "20")),
      ),
    );
    modal(
      "자료로 학습 시작",
      node(
        "p",
        "subtle",
        "먼저 답하고 원문과 대조합니다. 네 가지 질문에 힌트 없이 답하면 완료할 수 있습니다.",
      ),
      form(
        "첫 질문 열기",
        async (v) => {
          delete v.query;
          const result = await request("study/start", {
            body: { ...v, request_id, inbox_id: p.get("inbox") },
          });
          openSession(result.session_id);
        },
        ...fields,
      ),
    );
  }
  function stage(session) {
    const request_id = uid();
    const dlg = modal(
      "지식 후보 작성",
      node("p", "subtle", "확인한 주장과 근거를 적어 주세요. 원문을 연결해 검토함으로 보냅니다."),
      form(
        "검토함에 추가",
        async (values) => {
          values.tags = values.tags
            .split(",")
            .map((t) => t.trim())
            .filter(Boolean);
          await request("study/" + session.session_id + "/stage", { body: { ...values, request_id } });
          dlg.close();
          location.assign("/review?type=candidates");
        },
        field(
          "종류",
          select("candidate_type", {
            learning_record: "학습 기록",
            knowledge_correction: "지식 정정 제안",
            inbox_promotion: "수집함 자료 정리",
            unresolved_question: "미해결 질문",
          }),
        ),
        field("제목", input("title", session.topic.slice(0, 210), "text", true)),
        field("한 줄 요약", input("description", "", "text", true)),
        field("결론과 근거", input("content", "", "textarea", true)),
        field("태그 · 쉼표로 구분", input("tags")),
      ),
    );
  }
  function answerBox(sessionId, q, review = false) {
    const box = panel(review ? "오늘의 복습" : "직접 답해 보기");
    const key = q.learning_dimension === "transfer" ? q.transfer_level + "_transfer" : q.learning_dimension;
    const answer = input("answer", "", "textarea", true);
    answer.maxLength = 20000;
    const confidence = select("confidence", conf, "medium");
    const answerId = uid();
    const support = select("support", {
      none: "도움 없이 답함",
      light: "힌트 참고",
      substantial: "원문이나 해설 참고",
    });
    const hint = node("div", "subtle");
    const hintBtn = action(
      "힌트 보기",
      () => {
        hint.textContent =
          key === "retrieval"
            ? "한 문장으로 결론을 쓰고, 예외를 덧붙여 보세요."
            : "조건이 바뀌기 전과 후에 무엇이 달라지는지 두 칸으로 나눠 보세요.";
        if (support.value === "none") support.value = "light";
        support.options[0].disabled = true;
      },
      "action quiet small",
    );
    const analyze = form(
      "원문과 내 답변 비교",
      async (values) => {
        if (!values.answer.trim()) throw new Error("먼저 답변을 입력하세요.");
        const data = await request("study/" + sessionId + "/evidence");
        const correction = input("correction");
        correction.placeholder = "빠진 내용이나 오해가 있다면 적어 주세요.";
        const options = select(
          "assessment",
          data.length ? grade : { unverifiable: grade.unverifiable },
          "unverifiable",
        );
        const evidence = node("div", "stack");
        for (const item of data) {
          evidence.append(
            node(
              "div",
              "actions",
              badge(item.type === "inbox" ? "수집함 · 미검증" : "학습 자료"),
              Reader.reference(item.type === "inbox" ? "inbox:" + item.ref : item.ref, item.title),
            ),
            node("pre", "pre-block evidence", item.excerpt),
            item.truncated
              ? node("p", "subtle", "학습을 시작할 때의 앞 12,000자입니다. 전체 내용은 원문에서 확인하세요.")
              : null,
          );
        }
        if (!data.length) evidence.append(empty("대조할 본문이 없어 근거 부족만 기록할 수 있습니다."));
        const assess = form(
          "자가 평가 저장",
          async (final) => {
            if (["partial", "misconception"].includes(final.assessment) && !final.correction.trim())
              throw new Error("다음에 고칠 점을 적어 주세요.");
            const result = await request("study/" + sessionId + "/answer", {
              body: {
                ...values,
                ...final,
                question_id: q.question_id,
                review_id: review ? q.review_id : null,
                request_id: answerId,
              },
            });
            const message =
              result.feedback.metacognitive_calibration.calibration_prompt ||
              "답변과 자가 평가를 남겼습니다.";
            if (review) {
              await overview();
              status(message + " 다음 복습은 " + result.next_interval_days + "일 뒤입니다.");
            } else {
              await session(sessionId);
              status(message);
            }
            window.scrollTo(0, 0);
            window.load?.();
          },
          field("방금 답변에 대한 자가 평가", options),
          field("고칠 점 또는 메모", correction),
        );
        box.replaceChildren(
          node("h2", "", "답변 대조"),
          node("p", "pre-block", values.answer),
          node("p", "subtle", "답변 전 확신 · " + conf[values.confidence]),
          evidence,
          assess,
        );
        box.scrollIntoView({ block: "start" });
      },
      node("div", "columns", field("답변 전 확신", confidence), field("도움 수준", support)),
      field("내 답변", answer),
      node("div", "actions", hintBtn, hint),
    );
    box.append(
      node("div", "meta", badge(dimensions[key], "good"), "자가 평가"),
      node("p", "question", q.prompt),
      analyze,
    );
    return box;
  }
  async function session(id) {
    const data = await request("study/" + id);
    const s = data.session,
      r = data.readiness,
      q = data.questions.at(-1);
    const complete = s.status === "completed";
    const actions = node(
      "div",
      "actions",
      anchor("/learning", "목록으로", "action small"),
      action("지식 후보 작성", () => stage(s), "action small"),
    );
    const info = panel(
      s.topic,
      node("p", "subtle", s.goal + " · " + s.duration_minutes + "분"),
      node(
        "div",
        "checklist",
        Object.entries(dimensions).map(([k, label]) =>
          badge((r.evidence[k].verified ? "✓ " : "") + label, r.evidence[k].verified ? "good" : ""),
        ),
      ),
      node("p", "subtle", "힌트와 도움 없이 ‘독립적으로 설명 가능’을 선택한 문항을 표시합니다."),
      actions,
    );
    target.replaceChildren(info);
    if (complete) info.append(badge("학습 완료", "good"), node("p", "prewrap", s.completion_summary));
    else if (r.ready_to_complete || (!r.completion_gate_enabled && q?.answer)) {
      info.append(
        form(
          "세션 완료",
          async (v) => {
            const result = await request("study/" + id + "/complete", { body: v });
            if (!result.completed) throw new Error("남은 질문에 먼저 답하세요.");
            await session(id);
            window.load?.();
          },
          field("이번에 배운 점", input("summary", "", "textarea")),
        ),
      );
    } else if (!q?.answer) target.append(answerBox(id, q));
    else
      info.append(
        action(
          "다음 질문 받기",
          async () => {
            await request("study/" + id + "/continue", { method: "POST" });
            await session(id);
          },
          "action solid",
        ),
      );
    const answers = data.questions.filter((q) => q.answer);
    if (answers.length)
      target.append(
        panel(
          "이전 답변",
          ...answers
            .reverse()
            .map((q) =>
              details(
                q.sequence_no + " · " + q.prompt,
                node("p", "pre-block", q.answer),
                node(
                  "p",
                  "subtle",
                  (q.feedback_plan?.assessment_source === "self" ? "자가 평가" : "튜터") +
                    " · " +
                    grade[q.assessment] +
                    " · 확신 " +
                    conf[q.confidence] +
                    (q.support_level === "none" ? " · 도움 없음" : " · 도움 사용"),
                ),
                node("p", "subtle", q.feedback_plan?.reflection || ""),
              ),
            ),
        ),
      );
  }
  async function overview() {
    const data = await request("study");
    const sessions = data.sessions.filter((s) => s.status === "active");
    const item = (title, sub, button) =>
      node("div", "study-item", node("div", "", node("h3", "", title), node("p", "subtle", sub)), button);
    const show = (s) =>
      item(
        s.topic,
        date(s.updated_at, true),
        anchor(
          url("/learning", { id: s.session_id }),
          s.status === "active" ? "이어하기" : "기록 보기",
          "action small",
        ),
      );
    target.replaceChildren(
      node(
        "div",
        "columns",
        panel(
          "오늘 복습 · " + data.due.length,
          list(
            data.due,
            (q) =>
              item(
                q.topic,
                dimensions[q.transfer_level + "_transfer"] + " · " + date(q.due_at),
                action(
                  "복습",
                  () => {
                    target.replaceChildren(
                      anchor("/learning", "목록으로", "action quiet"),
                      answerBox(q.session_id, q, true),
                    );
                    window.scrollTo(0, 0);
                  },
                  "action small",
                ),
              ),
            "오늘 예정된 복습이 없습니다.",
          ),
        ),
        panel("진행 중 · " + sessions.length, list(sessions, show, "자료를 선택해 첫 학습을 시작하세요.")),
      ),
      node(
        "div",
        "panel spread",
        node("h2", "", "검토할 학습 후보 · " + data.candidates.length),
        anchor("/review?type=candidates", "후보 검토 →", "action small"),
      ),
      details(
        "완료한 학습",
        list(
          data.sessions.filter((s) => s.status === "completed"),
          show,
          "완료된 세션이 없습니다.",
        ),
      ),
      details(
        "자기 진단 기록",
        list(
          data.diagnoses,
          (d) =>
            node("div", "row", node("p", "subtle", date(d.updated_at, true)), node("p", "prewrap", d.note)),
          "진단 기록이 없습니다.",
        ),
      ),
    );
  }
  $("start").onclick = () => run($("start"), begin);
  $("diagnose").onclick = diagnose;
  $("refresh").addEventListener("click", () =>
    run(null, () => (p.get("id") ? session(p.get("id")) : overview())),
  );
  run(null, async () => {
    if (p.get("id")) return session(p.get("id"));
    await overview();
    if (p.get("path") || p.get("inbox")) await begin();
    else if (p.get("diagnose")) diagnose();
  });
})();
