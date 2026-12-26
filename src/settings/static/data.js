(() => {
  const { $, node, action, anchor, url, badge, request, date, status, empty, details, run, input } = KB;
  const issues = {
    not_listed: "저장소 목록에서 누락",
    invalid: "원문 형식 오류",
    read_failed: "조회 실패",
    unspecified: "공개 범위 미지정 · 비공개 처리",
    public_review: "공유 본문 확인 필요",
    unindexed: "미색인",
    changed: "색인과 다름",
    catalog_changed: "목록과 다름",
    asset_missing: "참조 첨부 누락",
    visibility_changed: "색인 공개 범위 갱신 필요",
    system_match: "같은 경로·해시의 SYSTEM 자료 있음",
  };
  const result = $("impact");
  async function checking(target, message, fn) {
    target.replaceChildren(empty(message));
    try {
      return await fn();
    } catch (error) {
      target.replaceChildren(node("p", "notice error", error.message));
      target.scrollIntoView({ block: "center" });
      throw error;
    }
  }
  async function enqueue(paths) {
    const data = await request("reindex", { body: { paths } });
    status(data.queued.length + "개 문서를 목록과 색인 대기열에 추가했습니다.");
    await jobs();
  }
  async function jobs() {
    const data = await request("status");
    if (!data.configured) {
      $("readiness").replaceChildren(
        badge("저장소 연결 필요", "wait"),
        anchor("/settings/edit", "저장소 연결"),
      );
      $("inspect").closest("section").hidden = true;
      $("check-backup").closest("section").hidden = true;
      $("jobs").replaceChildren(empty("저장소를 연결하면 원문과 색인을 점검하고 백업할 수 있습니다."));
      return;
    }
    $("inspect").closest("section").hidden = false;
    $("check-backup").closest("section").hidden = false;
    $("readiness").replaceChildren(
      badge(data.configured ? "저장소 설정 있음" : "연결 필요", data.configured ? "good" : "bad"),
      badge("검색 모델 · " + data.provider),
      badge("색인 " + data.stats.indexed + " / " + (data.stats.total - data.stats.archived)),
      badge("보관 " + data.stats.archived),
      badge("대기열 " + data.jobs.length),
    );
    const state = { failed: "실패", pending: "대기", processing: "처리 중" };
    $("jobs").replaceChildren(
      ...data.jobs.map((row) =>
        node(
          "div",
          "spread row",
          node(
            "div",
            "",
            node(
              "div",
              "meta",
              badge(state[row.status], row.status === "failed" ? "bad" : "wait"),
              "시도 " + row.attempts + "회",
              row.reason,
            ),
            node("p", "", row.file_path),
            row.next_retry_at
              ? node(
                  "p",
                  "subtle",
                  row.attempts >= 5 ? "자동 재시도 종료" : "재시도 " + date(row.next_retry_at, true),
                )
              : null,
          ),
          row.status === "failed" ? action("재시도", () => enqueue([row.file_path]), "action small") : null,
        ),
      ),
    );
    if (!data.jobs.length) $("jobs").append(node("p", "subtle", "현재 처리 대기 중인 문서가 없습니다."));
  }
  async function inspect(after = "") {
    const data = await checking(result, "저장소 원문과 색인 목록을 비교하고 있습니다.", () =>
      request(url("inspect", { after })),
    );
    const picked = new Set();
    const controls = node("div", "actions");
    const rows = node("div", "rows");
    const send = action("선택한 문서 다시 색인", async () => {
      if (!picked.size) throw new Error("점검 목록에서 문서를 선택하세요.");
      if (
        !confirm(
          "내 저장소에서 확인한 " +
            picked.size +
            "개 원문을 내 지식과 검색 대기열에 추가할까요? 다른 계정의 자료는 바꾸지 않습니다.",
        )
      )
        return;
      await enqueue([...picked]);
      await inspect(after);
    });
    const boxes = [];
    data.rows.forEach((row) => {
      const box = input("selected", row.path, "checkbox");
      box.disabled = !row.can_index;
      box.onchange = () => {
        if (box.checked) picked.add(row.path);
        else picked.delete(row.path);
      };
      boxes.push([box, row]);
      const info = node(
        "div",
        "",
        node("strong", "", row.title || row.path),
        node("p", "subtle", row.path),
        node(
          "div",
          "meta",
          row.archived ? badge("보관") : null,
          ...(row.issues.length
            ? row.issues.map((i) => badge(issues[i], i === "unindexed" ? "wait" : "bad"))
            : [badge("일치", "good")]),
        ),
      );
      rows.append(
        node(
          "div",
          "row",
          node("label", "check", box, info),
          row.hash
            ? details(
                "해시와 원문",
                node("p", "subtle", "원문 · " + row.hash),
                node("p", "subtle", "색인 · " + (row.index_hash || "없음")),
                anchor(url("/documents", { path: row.path }), "열기", "action quiet small"),
              )
            : null,
        ),
      );
    });
    controls.append(
      action(
        "이 페이지의 미색인·변경 선택",
        () => {
          for (const [box, row] of boxes) {
            box.checked =
              !box.disabled &&
              row.issues.some((i) =>
                ["changed", "catalog_changed", "unindexed", "visibility_changed"].includes(i),
              );
            box.onchange();
          }
        },
        "action small",
      ),
      send,
    );
    if (data.next) controls.append(action("다음 문서 →", () => inspect(data.next), "action small"));
    result.replaceChildren(
      node("p", "subtle", "전체 " + data.total + "개 중 현재 " + data.rows.length + "개 점검"),
      node("div", "meta", ...Object.entries(data.counts).map(([k, n]) => badge(issues[k] + " " + n))),
      data.total ? controls : empty("현재 저장소에 자료가 없습니다."),
      rows,
    );
  }
  async function verify() {
    const data = await checking(result, "기준본의 목록과 파일, 검색 색인을 대조하고 있습니다.", () =>
      request("inspect/releases"),
    );
    result.replaceChildren(
      ...data.releases.map((item) =>
        node(
          "div",
          "actions",
          anchor(
            url("/baselines", { release: item.release_id }),
            item.name + " · " + item.version,
            "wiki-link",
          ),
          badge(item.verified ? "검증 완료" : item.error, item.verified ? "good" : "bad"),
        ),
      ),
    );
    if (!data.releases.length) result.append(empty("검증할 확정본이 없습니다."));
  }
  async function check() {
    const data = new FormData($("check-backup"));
    const display = $("checked");
    const report = await checking(display, "백업 파일을 검사하고 있습니다.", () =>
      request("backup/check", { body: data }),
    );
    display.replaceChildren(node("p", "subtle", "백업 생성 · " + date(report.created_at, true)));
    for (const [key, label] of [
      ["missing", "백업 파일 누락"],
      ["damaged", "해시 불일치"],
      ["extra", "불명 항목"],
      ["missing_at_export", "백업을 만들 때 이미 누락"],
    ]) {
      if (report[key]?.length)
        display.append(node("div", "notice error", label + "\n" + report[key].join("\n")));
    }
    if (!report.valid) return;
    const records = report.records.filter((r) => r.kind === "file"),
      history = report.records.filter((r) => r.kind === "history");
    const missing = records.filter((r) => r.status === "missing"),
      different = records.filter((r) => r.status === "different");
    display.append(
      node(
        "div",
        "actions",
        badge("ZIP 내부 해시 일치", "good"),
        badge("현재 원본 누락 " + missing.length, "wait"),
        badge("내용 변경 " + different.length, "wait"),
        badge("이력 변경 " + history.filter((r) => r.status !== "same").length),
      ),
      details(
        "DB 이력 비교",
        node(
          "div",
          "rows",
          ...history.map((r) =>
            node(
              "p",
              "row subtle",
              r.path + " · " + r.rows + "건 · " + (r.status === "same" ? "일치" : "차이 있음"),
            ),
          ),
        ),
      ),
    );
    if (different.length)
      display.append(
        details("덮어쓰지 않는 변경 원본", node("pre", "pre-block", different.map((r) => r.path).join("\n"))),
      );
    if (missing.length)
      display.append(
        details("전체 누락 목록", node("pre", "pre-block", missing.map((r) => r.path).join("\n"))),
      );
    const recover = missing.filter((r) => r.restorable);
    if (recover.length) {
      display.append(
        node("h3", "", "사라진 원문 복구"),
        node("p", "subtle", "선택한 Markdown과 참조 첨부만 복구합니다. 이미 있는 원문은 변경하지 않습니다."),
      );
      const chosen = new Set();
      for (const row of recover) {
        const tick = input("restore", row.path, "checkbox");
        tick.onchange = () => (tick.checked ? chosen.add(row) : chosen.delete(row));
        display.append(
          node(
            "label",
            "check",
            tick,
            row.title,
            badge(row.public ? "공유" : "나만 보기", row.public ? "wait" : ""),
          ),
          details(
            row.path,
            node("pre", "pre-block", row.preview),
            node("p", "subtle", "참조 첨부 " + row.assets.length + "개"),
          ),
        );
      }
      display.append(
        action(
          "선택한 누락 원문 복구",
          async () => {
            if (!chosen.size) throw new Error("복구할 문서를 먼저 선택하세요.");
            const shared = [...chosen].some((r) => r.public);
            if (
              !confirm(
                (shared ? "공유 토픽은 색인 후 사용자들에게 공개됩니다.\n" : "") +
                  chosen.size +
                  "개 문서와 참조 첨부를 복구할까요?",
              )
            )
              return;
            const restore = new FormData();
            restore.set("file", data.get("file"));
            restore.set("proof", report.proof);
            restore.set("allow_public", String(shared));
            chosen.forEach((row) => restore.append("paths", row.path));
            const result = await request("backup/restore", { body: restore });
            display.replaceChildren(
              node(
                "p",
                "notice",
                result.restored.length + "개 문서와 " + result.assets.length + "개 첨부를 복구했습니다.",
              ),
            );
            await jobs();
          },
          "action solid",
        ),
      );
    }
  }
  $("inspect").onclick = () => run($("inspect"), () => inspect());
  $("inspect-releases").onclick = () => run($("inspect-releases"), verify);
  $("refresh-jobs").onclick = () => run($("refresh-jobs"), jobs);
  $("check-backup").onsubmit = (e) => {
    e.preventDefault();
    run(e.submitter, check);
  };
  $("check-backup").onchange = () => $("checked").replaceChildren();
  run(null, jobs);
})();
