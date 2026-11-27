import { api, auth } from "../api.js";
import { clear, errorBox, field, h } from "../ui.js";
import { renderNav } from "../app.js";

export function render(root, _params, view) {
  const isLogin = view === "login";
  const email = h("input", { type: "email", required: true, autocomplete: "username" });
  const password = h("input", { type: "password", required: true, minlength: isLogin ? null : 8,
    autocomplete: isLogin ? "current-password" : "new-password" });
  const name = h("input", { type: "text", maxlength: 100 });
  const msg = h("div");
  const button = h("button", { type: "submit", class: "primary" }, isLogin ? "登入" : "註冊");

  async function submit(ev) {
    ev.preventDefault();
    button.disabled = true;
    clear(msg);
    try {
      if (!isLogin) {
        await api("POST", "/api/v1/auth/register",
          { body: { email: email.value, password: password.value, display_name: name.value } });
      }
      const { data } = await api("POST", "/api/v1/auth/login",
        { body: { email: email.value, password: password.value } });
      auth.set(data.access_token, data.user);
      renderNav();
      location.hash = data.user.role === "admin" ? "#/admin/monitor" : "#/events";
    } catch (e) {
      clear(msg, errorBox(e));
    } finally {
      button.disabled = false;
    }
  }

  clear(root,
    h("section", { class: "card narrow" },
      h("h1", {}, isLogin ? "登入" : "註冊新帳號"),
      h("form", { onsubmit: submit },
        field("Email", email),
        field("密碼", password, isLogin ? null : "至少 8 個字元"),
        isLogin ? null : field("顯示名稱（選填）", name),
        msg, button),
      h("p", { class: "muted" }, isLogin
        ? ["還沒有帳號？", h("a", { href: "#/register" }, "註冊")]
        : ["已經有帳號？", h("a", { href: "#/login" }, "登入")]),
      isLogin ? h("details", { class: "muted" }, h("summary", {}, "測試帳號"),
        h("ul", {},
          h("li", {}, "admin@hctm.local / Admin#2026（管理者）"),
          h("li", {}, "user@hctm.local / User#2026（使用者）"),
          h("li", {}, "viewer@hctm.local / Viewer#2026（檢視者）"))) : null));
  email.focus();
}
