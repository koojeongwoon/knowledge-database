/* Shared controls use DOM text nodes for all user and storage content. */
window.KB = (() => {
  const $ = (id) => document.getElementById(id);
  const rail = document.querySelector(".rail");
  const menu = $("menu-toggle");
  function toggle(open) {
    rail.classList.toggle("expanded", open);
    menu.setAttribute("aria-expanded", String(open));
  }
  menu.onclick = () => toggle(!rail.classList.contains("expanded"));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && rail.classList.contains("expanded")) {
      event.preventDefault();
      toggle(false);
      menu.focus();
    }
  });
  document.addEventListener("click", (event) => {
    if (!rail.contains(event.target)) toggle(false);
  });
  rail.addEventListener("focusout", (event) => {
    if (event.relatedTarget && !rail.contains(event.relatedTarget)) toggle(false);
  });

  const node = (tag, cls = "", ...children) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    el.append(...children.flat().filter((c) => c != null));
    return el;
  };
  function anchor(href, label, cls = "action") {
    const a = node("a", cls, label);
    a.href = href;
    return a;
  }
  const url = (base, params = {}) => {
    const query = new URLSearchParams();
    for (const [key, val] of Object.entries(params)) {
      if (val !== null && val !== undefined && val !== "") query.set(key, val);
    }
    return base + (query.size ? "?" + query.toString() : "");
  };
  function action(label, fn, cls = "action") {
    const b = node("button", cls, label);
    b.type = "button";
    b.onclick = (e) => run(b, () => fn(e));
    return b;
  }
  function status(message = "", error = false, target) {
    const el = target || Array.from(document.querySelectorAll("dialog[open] .notice")).at(-1) || $("notice");
    if (!el) {
      if (message) window.alert(message);
      return;
    }
    el.classList.toggle("error", error);
    el.textContent = message;
    if (
      error &&
      (el.getBoundingClientRect().top < 0 ||
        el.getBoundingClientRect().bottom > innerHeight ||
        el.closest("dialog"))
    )
      el.scrollIntoView({ block: "center" });
    return el;
  }
  async function run(button, fn, target) {
    if (button?.disabled) return;
    if (button) button.disabled = true;
    try {
      await fn();
    } catch (error) {
      if (error.name === "AbortError") return;
      const notice = status(error.message, true, target);
      if (error.setup) notice?.append(" ", anchor("/settings/edit", "저장소 연결", "action small"));
    } finally {
      if (button) button.disabled = false;
    }
  }
  async function request(path, { method, body, signal, binary } = {}) {
    const isUpload = body instanceof FormData;
    const response = await fetch(path.startsWith("/") ? path : "/api/library/" + path, {
      method: method || (body === undefined ? "GET" : "POST"),
      headers: body === undefined || isUpload ? {} : { "Content-Type": "application/json" },
      body: isUpload ? body : JSON.stringify(body),
      cache: "no-store",
      signal,
    });
    if (response.ok && binary) return response.blob();
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = typeof data.detail === "string" ? data.detail : null;
      const error = new Error(
        detail ||
          (response.status === 422
            ? "필수 입력과 길이를 확인해 주세요."
            : "요청에 실패했습니다. 잠시 후 다시 시도해 주세요."),
      );
      error.code = response.status;
      error.setup = response.headers.get("X-Knowledge-Setup") === "storage";
      if (error.code === 401) {
        const login = anchor("/login", "다시 로그인", "action solid login-again");
        const parent = Array.from(document.querySelectorAll("dialog[open]")).at(-1) || document.body;
        if (!parent.querySelector(".login-again")) parent.append(login);
      }
      throw error;
    }
    return data;
  }
  $("logout-button").onclick = (e) =>
    run(e.currentTarget, async () => {
      const result = await request("/logout", { method: "POST" });
      location.assign(result.logout_url || "/logged-out");
    });
  const save = (blob, name) => {
    const link = anchor(URL.createObjectURL(blob), "");
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
  };
  const date = (v, time = false) =>
    v
      ? new Date(v).toLocaleString("ko-KR", {
          year: "numeric",
          month: "short",
          day: "numeric",
          ...(time ? { hour: "2-digit", minute: "2-digit" } : {}),
        })
      : "기록 없음";
  const badge = (text, cls = "") => node("span", "tag " + cls, text);
  const empty = (text) => node("p", "blank", text);
  const details = (label, ...content) => node("details", "fold", node("summary", "", label), ...content);
  const field = (label, input) => node("label", "field", node("span", "", label), input);
  function input(name, value = "", type = "text", required = false) {
    const el = node(type === "textarea" ? "textarea" : "input");
    if (type !== "textarea") el.type = type;
    el.name = name;
    el.value = value || "";
    el.required = required;
    return el;
  }
  function select(name, options, selected) {
    const el = node("select");
    el.name = name;
    for (const [v, label] of Object.entries(options)) el.add(new Option(label, v, false, v === selected));
    return el;
  }
  function modal(title, ...content) {
    const dlg = node("dialog", "sheet");
    dlg.setAttribute("aria-label", title);
    const close = action(
      "닫기",
      () => {
        if (dlg.dispatchEvent(new Event("cancel", { cancelable: true }))) dlg.close();
      },
      "action quiet",
    );
    const notice = node("div", "notice");
    notice.setAttribute("role", "status");
    dlg.append(node("div", "spread", node("h2", "", title), close), notice, ...content);
    document.body.append(dlg);
    dlg.addEventListener("close", () => dlg.remove());
    dlg.showModal();
    return dlg;
  }
  function form(label, handler, ...children) {
    const submit = node("button", "action solid", label);
    submit.type = "submit";
    const form = node("form", "form-stack", ...children, submit);
    form.onsubmit = (event) => {
      event.preventDefault();
      run(submit, () => handler(Object.fromEntries(new FormData(form)), form));
    };
    return form;
  }
  function diff(lines) {
    const pre = node("pre", "diff");
    for (const line of lines || []) {
      pre.append(
        node("span", line.startsWith("+") ? "added" : line.startsWith("-") ? "removed" : "", line + "\n"),
      );
    }
    return pre;
  }
  const uid = () =>
    crypto.randomUUID?.() ||
    Array.from(crypto.getRandomValues(new Uint8Array(20)), (n) => n.toString(16).padStart(2, "0")).join("");
  return {
    $,
    node,
    anchor,
    url,
    action,
    status,
    run,
    request,
    save,
    date,
    badge,
    empty,
    details,
    field,
    input,
    select,
    modal,
    form,
    diff,
    uid,
  };
})();
