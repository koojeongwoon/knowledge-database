const byId = (id) => document.getElementById(id),
  jsonHeaders = { "Content-Type": "application/json" };
const formatDate = (value) => (value ? new Date(value).toLocaleDateString("ko-KR") : "—");
function setMessage(id, text, error = false) {
  const el = byId(id);
  el.textContent = text;
  el.className = `message${error ? " error" : ""}`;
}
function node(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}
async function api(url, options = {}) {
  const response = await fetch(url, options);
  if (response.status === 401) {
    location.replace("/login");
    throw new Error("로그인이 필요합니다.");
  }
  if (response.status === 204) return null;
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || "요청을 처리하지 못했습니다.");
  return data;
}
function renderKeys(keys) {
  const root = byId("key-list");
  root.replaceChildren();
  byId("key-count").textContent = String(keys.length);
  if (!keys.length) {
    root.append(node("div", "empty-state", "아직 발급한 API 키가 없습니다."));
    return;
  }
  keys.forEach((key) => {
    const item = node("article", "key-item"),
      info = node("div", "key-info");
    info.append(
      node("strong", "", key.key_name),
      node("code", "key-prefix", `${key.key_prefix}…`),
      node("span", "key-dates", `발급 ${formatDate(key.created_at)} · 만료 ${formatDate(key.expires_at)}`),
    );
    const revoke = node("button", "danger-button", "폐기");
    revoke.type = "button";
    revoke.addEventListener("click", () => revokeKey(key, revoke));
    item.append(info, revoke);
    root.append(item);
  });
}
async function loadKeys() {
  setMessage("key-message", "불러오는 중…");
  try {
    renderKeys(await api("/api/keys"));
    setMessage("key-message", "");
  } catch (error) {
    setMessage("key-message", error.message, true);
  }
}
async function revokeKey(key, button) {
  if (!confirm(`'${key.key_name}' 키를 폐기할까요? 이 작업은 되돌릴 수 없습니다.`)) return;
  button.disabled = true;
  try {
    await api(`/api/keys/${encodeURIComponent(key.key_id)}`, { method: "DELETE" });
    await loadKeys();
  } catch (error) {
    setMessage("key-message", error.message, true);
    button.disabled = false;
  }
}
byId("open-create").addEventListener("click", () => {
  byId("create-form").reset();
  setMessage("create-message", "");
  byId("create-dialog").showModal();
  byId("key-name").focus();
});
byId("close-create").addEventListener("click", () => byId("create-dialog").close());
byId("create-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = byId("create-button");
  button.disabled = true;
  setMessage("create-message", "발급 중…");
  try {
    const result = await api("/api/keys", {
      method: "POST",
      headers: jsonHeaders,
      body: JSON.stringify({
        key_name: byId("key-name").value.trim(),
        validity_days: Number(byId("validity-days").value),
      }),
    });
    byId("create-dialog").close();
    byId("plain-key").textContent = result.plain_key;
    setMessage("copy-message", "");
    byId("secret-dialog").showModal();
    await loadKeys();
  } catch (error) {
    setMessage("create-message", error.message, true);
  } finally {
    button.disabled = false;
  }
});
byId("copy-key").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(byId("plain-key").textContent);
    setMessage("copy-message", "클립보드에 복사했습니다.");
  } catch {
    setMessage("copy-message", "자동 복사에 실패했습니다. 직접 복사해 주세요.", true);
  }
});
byId("close-secret").addEventListener("click", () => {
  byId("plain-key").textContent = "";
  byId("secret-dialog").close();
});
byId("secret-dialog").addEventListener("close", () => {
  byId("plain-key").textContent = "";
});
loadKeys();
