// Site-styled dropdowns. Every <select> that lands in the page is wrapped:
// the native select stays (hidden) as the source of truth, so page code keeps
// reading .value, listening for "change" and setting .value as before; a
// button shows the current option and opens a listbox drawn in the site's style.
// Skip a select with data-native, multiple or size > 1.

let open = null; // { wrap, close } of the list that is showing
let uid = 0;

export function enhance(sel) {
  if (sel.dataset.dd || sel.dataset.native !== undefined || sel.multiple || sel.size > 1) return;
  sel.dataset.dd = "1";
  const id = `dd${++uid}`;
  const wrap = document.createElement("span");
  wrap.className = `dd ${sel.className}`.trim();
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "dd-btn";
  btn.setAttribute("aria-haspopup", "listbox");
  btn.setAttribute("aria-expanded", "false");
  const value = document.createElement("span");
  value.className = "dd-value";
  btn.append(value);
  sel.before(wrap);
  wrap.append(btn, sel);
  sel.classList.add("dd-native");
  sel.tabIndex = -1;
  sel.setAttribute("aria-hidden", "true");

  const labelText = () => sel.getAttribute("aria-label")
    || sel.closest("label")?.querySelector(":scope > span")?.textContent || "";

  // The button is as wide as the longest option, like a native select: every
  // option's text sits in the same grid cell and only the current one shows.
  function refresh() {
    const opts = [...sel.options];
    if (value.childElementCount !== opts.length || opts.some((o, i) => value.children[i].textContent !== o.text)) {
      value.replaceChildren(...opts.map((o) => {
        const s = document.createElement("span");
        s.textContent = o.text;
        return s;
      }));
    }
    [...value.children].forEach((s, i) => s.classList.toggle("on", i === sel.selectedIndex));
    const text = sel.options[sel.selectedIndex]?.text ?? "";
    const label = labelText();
    btn.setAttribute("aria-label", label ? `${label}：${text}` : text);
    btn.disabled = sel.disabled;
  }

  // Page code sets .value / .selectedIndex directly (e.g. undoing a cancelled change).
  for (const prop of ["value", "selectedIndex"]) {
    const d = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, prop);
    Object.defineProperty(sel, prop, {
      configurable: true,
      get() { return d.get.call(this); },
      set(v) { d.set.call(this, v); refresh(); },
    });
  }
  new MutationObserver(refresh).observe(sel, { childList: true, subtree: true, characterData: true,
    attributes: true, attributeFilter: ["disabled", "selected", "label"] });
  sel.addEventListener("change", refresh);

  function choose(i) {
    if (i < 0 || sel.options[i]?.disabled) return;
    if (i !== sel.selectedIndex) {
      sel.selectedIndex = i;
      sel.dispatchEvent(new Event("input", { bubbles: true }));
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }

  function show() {
    if (open) open.close(false);
    const list = document.createElement("ul");
    list.className = `dd-list ${sel.classList.contains("small") ? "small" : ""}`.trim();
    list.id = `${id}-list`;
    list.setAttribute("role", "listbox");
    list.tabIndex = -1;
    const label = labelText();
    if (label) list.setAttribute("aria-label", label);
    const items = [...sel.options].map((o, i) => {
      const li = document.createElement("li");
      li.className = "dd-opt";
      li.id = `${id}-o${i}`;
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", String(i === sel.selectedIndex));
      if (o.disabled) li.setAttribute("aria-disabled", "true");
      li.textContent = o.text;
      li.addEventListener("pointermove", () => setActive(i, false));
      li.addEventListener("click", () => { choose(i); close(true); });
      return li;
    });
    list.append(...items);
    document.body.append(list);

    let active = -1;
    function setActive(i, scroll = true) {
      if (i < 0 || i >= items.length) return;
      items[active]?.classList.remove("active");
      active = i;
      items[i].classList.add("active");
      list.setAttribute("aria-activedescendant", items[i].id);
      if (scroll) items[i].scrollIntoView({ block: "nearest" });
    }
    const step = (from, dir) => {
      for (let i = from + dir; i >= 0 && i < items.length; i += dir) if (!sel.options[i].disabled) return i;
      return from;
    };

    function place() {
      if (!btn.isConnected) return close(false);
      const r = btn.getBoundingClientRect();
      list.style.minWidth = `${r.width}px`;
      const h = list.offsetHeight, w = list.offsetWidth;
      const below = innerHeight - r.bottom, above = r.top;
      const top = below < h + 8 && above > below ? r.top - h - 4 : r.bottom + 4;
      list.style.top = `${Math.max(4, top)}px`;
      list.style.left = `${Math.max(8, Math.min(r.left, innerWidth - w - 8))}px`;
    }

    let typed = "", typedAt = 0;
    function onKey(ev) {
      if (ev.key === "ArrowDown") setActive(step(active, 1));
      else if (ev.key === "ArrowUp") setActive(step(active, -1));
      else if (ev.key === "Home") setActive(step(-1, 1));
      else if (ev.key === "End") setActive(step(items.length, -1));
      else if (ev.key === "PageDown") setActive(Math.min(items.length - 1, active + 8));
      else if (ev.key === "PageUp") setActive(Math.max(0, active - 8));
      else if (ev.key === "Enter" || ev.key === " ") { choose(active); close(true); }
      else if (ev.key === "Escape") close(true);
      else if (ev.key === "Tab") { choose(active); close(false); return; }
      else if (ev.key.length === 1 && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
        typed = (Date.now() - typedAt > 700 ? "" : typed) + ev.key.toLowerCase();
        typedAt = Date.now();
        const hit = items.findIndex((li, i) => !sel.options[i].disabled && li.textContent.toLowerCase().startsWith(typed));
        if (hit >= 0) setActive(hit);
      } else return;
      ev.preventDefault();
    }
    function onDown(ev) { if (!list.contains(ev.target) && !btn.contains(ev.target)) close(false); }
    function onScroll(ev) { if (ev.target !== list) place(); }

    function close(focus) {
      if (open?.wrap !== wrap) return;
      open = null;
      list.remove();
      btn.setAttribute("aria-expanded", "false");
      btn.removeAttribute("aria-controls");
      document.removeEventListener("pointerdown", onDown, true);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", place);
      window.removeEventListener("hashchange", onHash);
      if (focus && btn.isConnected) btn.focus();
    }
    const onHash = () => close(false);

    list.addEventListener("keydown", onKey);
    list.addEventListener("focusout", (ev) => { if (!list.contains(ev.relatedTarget) && ev.relatedTarget !== btn) close(false); });
    document.addEventListener("pointerdown", onDown, true);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", place);
    window.addEventListener("hashchange", onHash);
    btn.setAttribute("aria-expanded", "true");
    btn.setAttribute("aria-controls", list.id);
    open = { wrap, close };
    place();
    setActive(Math.max(0, sel.selectedIndex));
    list.focus({ preventScroll: true });
  }

  btn.addEventListener("click", (ev) => {
    if (open?.wrap === wrap) open.close(true);
    else show();
  });
  btn.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp" || (ev.altKey && ev.key === "ArrowDown")) {
      ev.preventDefault();
      show();
    }
  });
  // Clicking a wrapping <label>'s text focuses the dropdown without opening it, like a native select.
  sel.closest("label")?.addEventListener("click", (ev) => {
    if (wrap.contains(ev.target)) return;
    ev.preventDefault();
    btn.focus();
  });
  refresh();
}

function scan(root) {
  if (root.nodeType !== 1) return;
  if (root.tagName === "SELECT") enhance(root);
  else root.querySelectorAll?.("select").forEach(enhance);
}

export function start() {
  scan(document.body);
  new MutationObserver((muts) => {
    for (const m of muts) for (const n of m.addedNodes) scan(n);
  }).observe(document.body, { childList: true, subtree: true });
}
