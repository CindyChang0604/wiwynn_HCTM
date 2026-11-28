// Event management: my events (admins: every event), create / edit with
// optimistic locking (If-Match), publish, delete, seat import with live
// progress, error report, sales report.

import { api, download, get, qs } from "../api.js";
import { isAdmin } from "../app.js";
import { appendRichText, badge, clear, errorBox, errorMessage, field, fmtTime, h, hydrateEventImage,
  hydrateRichImages, isoToLocalInput, richTextHtml,
  localInputToIso, statusText, toast, CATEGORIES } from "../ui.js";

export function render(root, params, view) {
  if (view === "list") return list(root);
  return form(root, view === "edit" ? Number(params.id) : null);
}

const n = (v) => Number(v || 0).toLocaleString("zh-TW");

// Sold / total as a thin bar plus the figures; held seats are not sold yet.
function soldCell(sold, total) {
  const pct = total ? Math.round((sold / total) * 100) : 0;
  return h("div", { class: "sell" },
    h("div", { class: "sell-bar", role: "img", "aria-label": `已售 ${pct}%` },
      h("span", { style: { width: `${pct}%` } })),
    h("span", { class: "small muted" }, total ? `${n(sold)} / ${n(total)}・${pct}%` : "尚無座位"));
}

async function list(root) {
  const table = h("tbody");
  const more = h("button", { onclick: () => load(false) }, "載入更多");
  const msg = h("div");
  let cursor = null;
  const mineOnly = !isAdmin();

  async function load(reset) {
    if (reset) { cursor = null; clear(table); }
    try {
      const page = await get(`/api/v1/events${qs({ mine: mineOnly || null, sort: "-created_at",
        seat_stats: true, limit: 20, cursor })}`);
      for (const e of page.items) {
        const st = e.seat_stats || { available: 0, held: 0, sold: 0 };
        table.append(h("tr", {},
          h("td", {}, h("a", { href: `#/manage/${e.id}` }, e.title)),
          h("td", {}, badge(statusText(e.status), e.status)),
          h("td", { class: "num" }, n(e.seat_count)),
          h("td", { class: "num" }, n(st.available)),
          h("td", { class: "num" }, n(st.held)),
          h("td", {}, soldCell(st.sold, e.seat_count)),
          h("td", {}, fmtTime(e.sale_start_at)),
          h("td", {}, h("a", { href: `#/events/${e.id}` }, "座位圖"))));
      }
      if (!table.children.length) table.append(h("tr", {}, h("td", { colspan: 8, class: "muted" }, "還沒有活動")));
      cursor = page.next_cursor;
      more.hidden = !page.has_more;
    } catch (e) { clear(msg, errorBox(e)); }
  }

  clear(root,
    h("div", { class: "row between wrap" }, h("h1", {}, mineOnly ? "我的活動" : "活動管理（全部）"),
      h("a", { class: "button primary", href: "#/manage/new" }, "＋ 建立活動")),
    msg,
    h("div", { class: "table-wrap" }, h("table", { class: "table" }, h("thead", {}, h("tr", {},
      ["活動", "狀態", "座位數", "可售", "保留中", "售出進度", "開賣時間", ""]
        .map((t) => h("th", {}, t)))), table)),
    h("div", { class: "center" }, more));
  await load(true);
}

async function form(root, eventId) {
  let event = null;
  let etag = null;
  if (eventId) {
    const r = await api("GET", `/api/v1/events/${eventId}`);
    event = r.data;
    etag = r.etag;
  }
  const draft = !event || event.status === "draft";
  const inp = (name, value, attrs = {}) => h("input", { name, value: value ?? "", ...attrs });
  const title = inp("title", event?.title, { required: true, maxlength: 200 });
  // An event saved before the list existed keeps its old value as an extra option.
  const legacy = event?.category && !CATEGORIES.some(([c]) => c === event.category);
  const category = h("select", { name: "category", required: true },
    h("option", { value: "", disabled: true, selected: !event }, "請選擇類別"),
    CATEGORIES.map(([c, name]) => h("option", { value: c, selected: c === event?.category }, name)),
    legacy ? h("option", { value: event.category, selected: true }, event.category) : null);
  const venue = inp("venue", event?.venue, { required: true, maxlength: 200 });
  const description = h("div", { class: "rich-editor-body", contenteditable: "true", role: "textbox",
    "aria-multiline": "true", "aria-label": "活動說明" });
  if (event) appendRichText(description, event.description, event.id);
  await hydrateRichImages(description);
  const richToolbar = h("div", { class: "rich-toolbar", role: "toolbar", "aria-label": "說明文字格式" },
    [["bold", "粗體"], ["italic", "斜體"], ["underline", "底線"],
      ["insertUnorderedList", "項目清單"], ["insertOrderedList", "編號清單"]].map(([command, label]) =>
      h("button", { type: "button", class: "small", title: label, onmousedown: (ev) => ev.preventDefault(), onclick: () => {
        description.focus(); document.execCommand(command);
      } }, label)));
  const inlineImage = h("input", { type: "file", accept: "image/jpeg,image/png,image/gif,image/webp", hidden: true,
    onchange: async () => {
      const file = inlineImage.files?.[0];
      if (!file || !event) return;
      const fd = new FormData(); fd.append("file", file);
      try {
        const { data } = await api("POST", `/api/v1/events/${event.id}/images`, { form: fd });
        description.focus();
        document.execCommand("insertHTML", false, `<img src="${data.url}" alt="">`);
        await hydrateRichImages(description);
        inlineImage.value = "";
      } catch (e) { clear(msg, errorBox(e)); }
    } });
  richToolbar.append(h("button", { type: "button", class: "small", disabled: !event,
    onmousedown: (ev) => ev.preventDefault(),
    onclick: () => inlineImage.click() }, "插入圖片"));
  const richText = h("div", { class: "rich-editor" }, richToolbar, description, inlineImage,
    !event ? h("small", { class: "muted" }, "建立活動後即可插入說明圖片。") : null);
  const coverPreview = event?.cover_image_url
    ? h("img", { class: "cover-preview", alt: "活動主圖預覽" })
    : h("p", { class: "muted small" }, "尚未設定主圖");
  if (event?.cover_image_url) await hydrateEventImage(coverPreview, event.cover_image_url);
  const coverFile = h("input", { type: "file", accept: "image/jpeg,image/png,image/gif,image/webp", disabled: !event,
    onchange: async () => {
      const file = coverFile.files?.[0];
      if (!file || !event) return;
      const fd = new FormData(); fd.append("file", file);
      try {
        const r = await api("POST", `/api/v1/events/${event.id}/images?kind=cover`, { form: fd });
        event.cover_image_url = r.data.cover_image_url;
        etag = r.etag || etag;
        await hydrateEventImage(coverPreview, event.cover_image_url);
        toast("主圖已更新", "success");
      } catch (e) { clear(msg, errorBox(e)); }
    } });
  const cover = h("div", { class: "cover-editor" }, field("活動主圖（JPEG、PNG、GIF 或 WebP，最大 5 MB）", coverFile), coverPreview,
    !event ? h("small", { class: "muted" }, "建立活動後即可上傳主圖。") : null);
  const start = inp("start", isoToLocalInput(event?.sale_start_at), { type: "datetime-local", required: true });
  const end = inp("end", isoToLocalInput(event?.sale_end_at), { type: "datetime-local", required: true });
  const zonesBody = h("tbody");
  const addZone = (z = {}) => zonesBody.append(h("tr", {},
    h("td", {}, h("input", { value: z.zone_code || "", placeholder: "A", required: true, size: 6,
      pattern: "[A-Za-z0-9_-]+", disabled: !!event && !!z.zone_code })),
    h("td", {}, h("input", { value: z.name || "", placeholder: "看台 A 區" })),
    h("td", {}, h("input", { type: "number", min: 0, max: 1000000, value: z.price ?? "", required: true }))));
  for (const z of event?.zones || [{}]) addZone(z);
  const msg = h("div");

  function zones() {
    return [...zonesBody.rows].map((tr) => {
      const [code, name, price] = tr.querySelectorAll("input");
      return { zone_code: code.value.trim(), name: name.value.trim(), price: Number(price.value) };
    });
  }

  async function save(ev) {
    ev.preventDefault();
    clear(msg);
    const body = { title: title.value, category: category.value, venue: venue.value,
      description: richTextHtml(description), sale_start_at: localInputToIso(start.value),
      sale_end_at: localInputToIso(end.value) };
    if (draft) body.zones = zones();
    try {
      if (!event) {
        const { data } = await api("POST", "/api/v1/events", { body });
        toast("活動已建立（草稿）", "success");
        location.hash = `#/manage/${data.id}`;
      } else {
        const r = await api("PATCH", `/api/v1/events/${eventId}`, { body, headers: { "If-Match": etag } });
        event = r.data;
        etag = r.etag;
        toast("已儲存", "success");
        location.hash = `#/manage/${eventId}`;
      }
    } catch (e) {
      if (e.status === 412) {
        clear(msg, h("div", { class: "error-box" },
          "這個活動在你編輯期間已被其他人修改，為避免覆蓋對方的變更，這次儲存沒有生效。",
          h("button", { class: "small", onclick: () => form(root, eventId) }, "重新載入最新內容")));
      } else clear(msg, errorBox(e));
    }
  }

  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  clear(root,
    h("p", {}, h("a", { href: "#/manage" }, "← 活動清單")),
    h("div", { class: "manage-event-heading" },
      h("h1", {}, event ? `編輯：${event.title} ` : "建立活動", event ? badge(statusText(event.status), event.status) : null),
      event ? actions() : null),
    h("div", { class: "layout-2" },
      h("form", { class: "card", onsubmit: save },
        field("標題", title), field("類別", category), field("場地", venue),
        h("div", { class: "field" }, h("span", {}, "說明（可加粗、斜體、底線、清單與圖片）"), richText),
        h("div", { class: "row fields" }, field(`開賣時間（${tz}）`, start), field(`截止時間（${tz}）`, end)),
        h("h3", {}, "區域與票價"),
        draft ? null : h("p", { class: "muted small" }, "活動發布後，區域與票價不能再修改（DESIGN.md A5）。"),
        h("div", { class: "table-wrap" }, h("table", { class: "table compact zones" },
          h("thead", {}, h("tr", {}, h("th", {}, "代碼"), h("th", {}, "名稱"), h("th", {}, "票價（元）"))),
          zonesBody)),
        draft ? h("button", { type: "button", class: "small add-zone", onclick: () => addZone() }, "＋ 新增區域") : null,
        msg,
        h("div", { class: "form-actions" },
          h("button", { type: "submit", class: "primary" }, event ? "儲存變更" : "建立草稿"))),
      event ? h("div", {}, cover, importPanel(event)) : h("section", { class: "card muted" }, "建立後即可上傳座位檔。")));
  if (!draft) for (const i of zonesBody.querySelectorAll("input")) i.disabled = true;

  function actions() {
    const box = h("div", { class: "row manage-event-actions" });
    if (event.status === "draft") {
      box.append(h("button", { class: "primary", onclick: async () => {
        try {
          await api("POST", `/api/v1/events/${eventId}/publish`);
          toast("已發布，開賣時間到了就能購票", "success");
          form(root, eventId);
        } catch (e) { toast(errorMessage(e), "error", 6000); }
      } }, "發布"));
    }
    box.append(h("button", { onclick: () => reportDownload(eventId) }, "下載銷售報表"),
      h("button", { class: "danger", onclick: async () => {
        if (!confirm(`刪除「${event.title}」？已有訂單的活動無法刪除。`)) return;
        try {
          await api("DELETE", `/api/v1/events/${eventId}`, { headers: { "If-Match": etag } });
          toast("已刪除");
          location.hash = "#/manage";
        } catch (e) { toast(errorMessage(e), "error", 6000); }
      } }, "刪除"));
    return box;
  }
}

async function reportDownload(eventId) {
  try {
    toast("報表產生中…");
    await download(`/api/v1/events/${eventId}/reports/sales.xlsx`, `sales-event-${eventId}.xlsx`);
  } catch (e) { toast(errorMessage(e), "error", 6000); }
}

function importPanel(event) {
  const file = h("input", { type: "file", accept: ".csv,.json,text/csv,application/json", required: true });
  const mode = h("select", {},
    h("option", { value: "all_or_nothing" }, "全有或全無（有任何錯誤就整批不匯入）"),
    h("option", { value: "skip_invalid" }, "略過錯誤列（合格的照常匯入）"));
  const status = h("div");
  const panel = h("section", { class: "card seat-import-panel" },
    h("h2", {}, "座位匯入"),
    event.status !== "draft" ? h("p", { class: "muted" }, "活動已發布，不能再匯入座位。") : h("form", {
      class: "seat-import-form",
      onsubmit: async (ev) => {
        ev.preventDefault();
        if (!file.files[0]) return;
        const fd = new FormData();
        fd.append("file", file.files[0]);
        fd.append("mode", mode.value);
        try {
          const { data, res } = await api("POST", `/api/v1/events/${event.id}/seat-imports`, { form: fd });
          if (res.status === 200) toast("這個檔案之前上傳過，顯示當時的匯入結果", "info");
          track(data.id);
        } catch (e) { clear(status, errorBox(e)); }
      },
    }, field("座位檔（CSV 或 JSON，最大 20 MB / 10 萬列）", file,
      "欄位：zone_code,row_label,seat_number"), field("模式", mode),
      h("div", { class: "seat-import-samples" },
        h("span", {}, "下載範例："),
        h("a", { class: "button small", href: "/samples/seats_small.csv", download: "seats_small.csv" }, "少量座位 CSV"),
        h("a", { class: "button small", href: "/samples/seats_10k.csv", download: "seats_10k.csv" }, "10,000 座位 CSV"),
        h("small", { class: "muted" }, "範例區域代碼為 VIP、A、B，匯入前請先在活動中建立這些區域。")),
      h("button", { type: "submit", class: "primary" }, "上傳並匯入")),
    status,
    h("p", { class: "muted small" }, `目前座位數：${event.seat_count}`));

  let timer = 0;
  async function track(jobId) {
    clearInterval(timer);
    const tick = async () => {
      let job;
      try { job = await get(`/api/v1/seat-imports/${jobId}`); } catch (e) { clear(status, errorBox(e)); return; }
      const done = ["succeeded", "failed", "cancelled"].includes(job.status);
      clear(status,
        h("p", {}, `${job.file_name}：`, badge(statusText(job.status), job.status)),
        h("progress", { max: 1, value: job.progress }),
        h("p", { class: "small" }, `已處理 ${job.processed_rows}${job.total_rows ? ` / ${job.total_rows}` : ""} 列・`
          + `新增 ${job.inserted_rows}・錯誤 ${job.error_rows}`),
        job.error_message ? h("p", { class: "warn" }, job.error_message) : null,
        done && job.error_rows ? errorsView(jobId) : null);
      if (done) {
        clearInterval(timer);
        if (job.status === "succeeded") toast(`匯入完成：新增 ${job.inserted_rows} 個座位`, "success");
      }
    };
    await tick();
    timer = setInterval(tick, 1000);
  }
  window.addEventListener("hashchange", () => clearInterval(timer), { once: true });
  return panel;
}

function errorsView(jobId) {
  const box = h("div", {}, h("p", { class: "muted" }, "載入錯誤報告…"));
  get(`/api/v1/seat-imports/${jobId}/errors${qs({ limit: 50 })}`).then((page) => {
    clear(box,
      h("div", { class: "table-wrap" }, h("table", { class: "table compact" },
        h("thead", {}, h("tr", {}, h("th", {}, "列號"), h("th", {}, "原因"), h("th", {}, "原始內容"))),
        h("tbody", {}, page.items.map((e) => h("tr", {},
          h("td", { class: "num" }, e.row_number), h("td", {}, e.reason), h("td", { class: "mono" }, e.raw ?? "")))))),
      page.has_more ? h("p", { class: "muted small" }, "只顯示前 50 筆。") : null,
      h("button", { class: "small", onclick: () => download(`/api/v1/seat-imports/${jobId}/errors.csv`,
        `import-${jobId}-errors.csv`).catch((e) => toast(errorMessage(e), "error")) }, "下載完整錯誤報告（CSV）"));
  }).catch((e) => clear(box, errorBox(e)));
  return box;
}

