"use strict";

const get = (id) => document.getElementById(id);
const day = get("day");
const statusText = get("status");
const refresh = get("refresh");
const table = get("table-container");
const rows = get("reservation-rows");
const empty = get("empty");
const api = new URL(document.querySelector('meta[name="dashboard-api"]').content, window.location.href);
const link = new URLSearchParams(window.location.hash.slice(1));
const managementKey = link.get("manage");
const accessKey = managementKey || link.get("view");
const dailyCaption = new Intl.DateTimeFormat("zh-TW", { dateStyle: "full", timeZone: "UTC" });
const taipeiDate = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
});
const tableSizes = { 2: "2 人桌", 4: "4 人桌" };
const notifKindLabels = {
  reminder: "用餐提醒",
  hold_offer: "候補保留通知",
  hold_timeout: "保留逾時通知",
  hold_declined: "放棄保留通知",
};

const manualForm = get("manual-form");
const manualSplits = get("manual-splits");
const managementStatus = get("management-status");
const simStatus = get("sim-status");
const moveDialog = get("move-dialog");
const moveStatus = get("move-status");

let currentRequest = null;
let canManage = false;
let localOpenMode = false;
let writing = false;
let manualAttempt = null;
let moveAttempt = null;

function todayInTaipei() {
  const parts = Object.fromEntries(taipeiDate.formatToParts().map(({ type, value }) => [type, value]));
  return `${parts.year}-${parts.month}-${parts.day}`;
}

function addDays(value, offset) {
  const d = new Date(`${value}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() + offset);
  return d.toISOString().slice(0, 10);
}

function authHeaders(isManage = false) {
  const headers = {};
  const token = isManage ? managementKey : accessKey;
  if (token) headers.Authorization = `Bearer ${token}`;
  return headers;
}

function summarizeTables(tables) {
  const summary = { 2: { guests: 0, tables: 0 }, 4: { guests: 0, tables: 0 } };
  for (const t of tables || []) {
    summary[t.size].guests += t.people;
    summary[t.size].tables += 1;
  }
  return summary;
}

function showTableBreakdown(id, tables) {
  const list = get(id);
  list.replaceChildren();
  const summary = tables === null ? null : summarizeTables(tables);
  for (const [size, label] of Object.entries(tableSizes)) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = label;
    const amount = summary?.[size];
    li.append(name, amount ? `${amount.guests} 位 · ${amount.tables} 桌次` : "—");
    list.append(li);
  }
}

function showClock(result) {
  const badge = get("clock-badge");
  const detail = get("sim-current-detail");
  const modeLabel = result.is_simulated_time ? "模擬時間" : "真實時間";
  badge.textContent = `${modeLabel}：${result.current_time}`;
  badge.classList.toggle("simulated", Boolean(result.is_simulated_time));
  detail.textContent = `目前系統時間（${modeLabel}）：${result.current_time}`;
  if (result.simulated_time_iso) {
    get("sim-datetime").value = result.simulated_time_iso;
  }
}

function showCounts(result) {
  const reservations = result?.reservations ?? null;
  const counts = reservations === null ? null : {
    lunch: { guests: 0, bookings: 0, tables: [] },
    dinner: { guests: 0, bookings: 0, tables: [] },
  };
  for (const booking of reservations || []) {
    const group = counts[booking.period];
    group.guests += booking.people;
    group.bookings += 1;
    group.tables.push(...booking.tables);
  }
  for (const period of ["lunch", "dinner"]) {
    get(`${period}-guests`).textContent = counts?.[period].guests ?? "—";
    get(`${period}-bookings`).textContent = counts?.[period].bookings ?? "—";
    showTableBreakdown(`${period}-table-breakdown`, counts?.[period].tables ?? null);
  }
  get("total-guests").textContent = counts ? counts.lunch.guests + counts.dinner.guests : "—";
  get("total-bookings").textContent = counts ? counts.lunch.bookings + counts.dinner.bookings : "—";
  get("total-waitlists").textContent = result ? result.waitlists.length : "0";
  get("total-holds").textContent = result ? result.active_holds.length : "0";
  showTableBreakdown("total-table-breakdown", counts ? [...counts.lunch.tables, ...counts.dinner.tables] : null);
}

function showSlotOccupancy(slotSummary) {
  const container = get("slot-cards");
  const emptyEl = get("slots-empty");
  container.replaceChildren();
  if (!slotSummary || slotSummary.length === 0) {
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;
  for (const slot of slotSummary) {
    const card = document.createElement("div");
    card.className = "slot-card";

    const top = document.createElement("div");
    top.className = "slot-top";
    const timeEl = document.createElement("div");
    timeEl.className = "slot-time";
    timeEl.textContent = `${slot.time}–${slot.end}`;

    const ratios = document.createElement("div");
    ratios.className = "slot-ratios";

    const smallBadge = document.createElement("span");
    smallBadge.className = "ratio-badge";
    if (slot.small_held > 0) smallBadge.classList.add("has-hold");
    else if (slot.small_used >= slot.small_total) smallBadge.classList.add("full");
    smallBadge.textContent = slot.small_held > 0
      ? `2 人桌 ${slot.small_used}/${slot.small_total}（已訂 ${slot.small_confirmed} · 保留 ${slot.small_held}）`
      : `2 人桌 ${slot.small_used}/${slot.small_total}`;

    const largeBadge = document.createElement("span");
    largeBadge.className = "ratio-badge";
    if (slot.large_held > 0) largeBadge.classList.add("has-hold");
    else if (slot.large_used >= slot.large_total) largeBadge.classList.add("full");
    largeBadge.textContent = slot.large_held > 0
      ? `4 人桌 ${slot.large_used}/${slot.large_total}（已訂 ${slot.large_confirmed} · 保留 ${slot.large_held}）`
      : `4 人桌 ${slot.large_used}/${slot.large_total}`;

    ratios.append(smallBadge, largeBadge);
    top.append(timeEl, ratios);

    const grid = document.createElement("div");
    grid.className = "table-grid";
    for (const t of slot.tables) {
      const chip = document.createElement("div");
      chip.className = `table-chip state-${t.state}`;
      const head = document.createElement("div");
      head.className = "chip-head";
      head.textContent = `${t.size}人桌 #${t.table_id}`;
      const body = document.createElement("div");
      body.className = "chip-body";
      body.textContent = t.label;
      chip.append(head, body);
      grid.append(chip);
    }
    card.append(top, grid);
    container.append(card);
  }
}

function showActiveHolds(holds) {
  const list = get("holds-list");
  const emptyEl = get("holds-empty");
  list.replaceChildren();
  if (!holds || holds.length === 0) {
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;
  for (const h of holds) {
    const card = document.createElement("div");
    card.className = "item-card hold-card";
    const info = document.createElement("div");
    const title = document.createElement("div");
    title.className = "item-title";
    const badge = document.createElement("span");
    badge.className = "hold-badge";
    badge.textContent = "保留中";
    title.append(badge, `${h.table_size} 人桌 #${h.table_id} 保留給 ${h.display_name}`);
    const meta = document.createElement("div");
    meta.className = "item-meta";
    meta.textContent = `${h.waitlist_id} · ${h.start}–${h.end} · ${h.people} 位 · ${h.phone} · 期限 ${h.expires_at}（10 分鐘）`;
    info.append(title, meta);
    card.append(info);

    if (canManage) {
      const actions = document.createElement("div");
      actions.className = "row-actions";
      actions.append(
        actionButton("代確認", () => manageHold(h.waitlist_id, "confirm"), "primary-action"),
        actionButton("放棄", () => manageHold(h.waitlist_id, "decline"), "cancel-action"),
      );
      card.append(actions);
    }
    list.append(card);
  }
}

function showWaitlists(waitlists) {
  const list = get("waitlist-list");
  const emptyEl = get("waitlist-empty");
  list.replaceChildren();
  if (!waitlists || waitlists.length === 0) {
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;
  for (const w of waitlists) {
    const card = document.createElement("div");
    card.className = "item-card";
    const info = document.createElement("div");
    const title = document.createElement("div");
    title.className = "item-title";
    const badge = document.createElement("span");
    badge.className = "rank-badge";
    badge.textContent = `第 ${w.position} 位`;
    title.append(badge, `${w.waitlist_id} · ${w.display_name}（${w.table_size} 人桌佇列）`);
    const meta = document.createElement("div");
    meta.className = "item-meta";
    meta.textContent = `時段 ${w.start} · ${w.people} 位 · 電話 ${w.phone}`;
    info.append(title, meta);
    card.append(info);

    if (canManage) {
      const actions = document.createElement("div");
      actions.className = "row-actions";
      actions.append(actionButton("取消候補", () => cancelWaitlist(w.waitlist_id), "cancel-action"));
      card.append(actions);
    }
    list.append(card);
  }
}

function showReservations(reservations) {
  rows.replaceChildren();
  for (const booking of reservations) {
    const row = rows.insertRow();
    row.insertCell().textContent = `${booking.start}–${booking.end}`;
    row.insertCell().textContent = booking.reference;
    row.insertCell().textContent = booking.display_name;
    row.insertCell().textContent = booking.phone || "—";
    row.insertCell().textContent = `${booking.people} 位`;
    const tableDesc = booking.tables.map((t) => `${t.size}人桌 #${t.id}`).join("、");
    row.insertCell().textContent = tableDesc || `${booking.table_size}人桌`;

    const remCell = row.insertCell();
    const remTag = document.createElement("span");
    remTag.className = `tag ${booking.reminder_sent ? "tag-sent" : "tag-wait"}`;
    remTag.textContent = booking.reminder_sent ? "已發送" : `預定 ${booking.remind_at}`;
    remCell.append(remTag);

    if (canManage) {
      const cell = row.insertCell();
      const controls = document.createElement("div");
      controls.className = "row-actions";
      controls.append(
        actionButton("改期", () => openMove(booking)),
        actionButton("取消", () => cancelBooking(booking.reference), "cancel-action"),
      );
      cell.append(controls);
    }
  }
  table.hidden = reservations.length === 0;
  empty.hidden = reservations.length !== 0;
}

function showNotifications(notifications) {
  const list = get("notification-list");
  const emptyEl = get("notifications-empty");
  list.replaceChildren();
  if (!notifications || notifications.length === 0) {
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;
  for (const n of notifications) {
    const item = document.createElement("div");
    item.className = "notif-item";
    const head = document.createElement("div");
    head.className = "notif-head";

    const timeEl = document.createElement("span");
    timeEl.className = "notif-time";
    timeEl.textContent = n.time;

    const kindTag = document.createElement("span");
    kindTag.className = `tag tag-${n.kind}`;
    kindTag.textContent = notifKindLabels[n.kind] || n.kind;

    const chTag = document.createElement("span");
    chTag.className = `tag ${n.channel === "line_push" ? "tag-line" : "tag-log"}`;
    chTag.textContent = n.channel === "line_push" ? "LINE 推播" : "後台紀錄";

    const target = document.createElement("span");
    target.textContent = `${n.reference} · ${n.recipient}（${n.phone || "無電話"}）`;

    head.append(timeEl, kindTag, chTag, target);
    const body = document.createElement("div");
    body.className = "notif-body";
    body.textContent = n.message;
    item.append(head, body);
    list.append(item);
  }
}

function showDsStats(stats) {
  const grid = get("ds-stats");
  grid.replaceChildren();
  if (!stats) return;
  const items = [
    ["Hash Table 有效訂位", stats.hash_reservations],
    ["Hash Table 電話鍵數", stats.hash_phones],
    ["Queue 候補排隊中", stats.queue_waiting],
    ["Min-Heap 提醒堆積節點", stats.heap_reminders],
    ["Min-Heap 保留到期節點", stats.heap_holds],
    ["進行中 10 分鐘保留", stats.active_holds],
  ];
  for (const [label, val] of items) {
    const cell = document.createElement("div");
    cell.className = "ds-cell";
    const span = document.createElement("span");
    span.textContent = label;
    const strong = document.createElement("strong");
    strong.textContent = String(val);
    cell.append(span, strong);
    grid.append(cell);
  }
}

async function loadDay() {
  currentRequest?.abort();
  const controller = new AbortController();
  currentRequest = controller;
  rows.replaceChildren();
  table.hidden = true;
  empty.hidden = true;
  statusText.classList.remove("status-error");
  if (!day.value) {
    statusText.textContent = "請選擇營業日期。";
    refresh.disabled = false;
    return;
  }
  const selectedDay = day.value;
  get("date-caption").textContent = dailyCaption.format(new Date(`${selectedDay}T00:00:00Z`));
  statusText.textContent = "載入訂位中…";
  refresh.disabled = true;

  const url = new URL(api);
  url.searchParams.set("day", selectedDay);
  try {
    const response = await fetch(url, {
      cache: "no-store",
      credentials: "omit",
      signal: controller.signal,
      headers: authHeaders(false),
    });
    if (response.status === 401) {
      get("access-note").hidden = false;
      throw new Error("需要專屬檢視或管理連結。");
    }
    if (!response.ok) throw new Error("讀取訂位失敗，請重新整理。");
    const result = await response.json();
    if (currentRequest !== controller) return;

    get("access-note").hidden = true;
    localOpenMode = Boolean(result.local_open_mode);
    canManage = Boolean(result.can_manage);
    get("management-panel").hidden = !canManage;
    get("sim-panel").hidden = !canManage;
    get("manage-column").hidden = !canManage;

    showClock(result);
    showCounts(result);
    showSlotOccupancy(result.slot_summary);
    showActiveHolds(result.active_holds);
    showWaitlists(result.waitlists);
    showReservations(result.reservations);
    showNotifications(result.notifications);
    showDsStats(result.ds_stats);
    statusText.textContent = `已載入 ${result.reservations.length} 筆成立訂位、${result.waitlists.length} 筆候補、${result.active_holds.length} 筆保留中`;
  } catch (error) {
    if (currentRequest !== controller) return;
    statusText.classList.add("status-error");
    statusText.textContent = error instanceof TypeError ? "無法連上訂位伺服器，請重新整理。" : error.message;
  } finally {
    if (currentRequest === controller) refresh.disabled = false;
  }
}

function actionButton(label, onClick, className = "") {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.className = className;
  button.addEventListener("click", onClick);
  return button;
}

function showStatusMessage(target, message) {
  target.textContent = message;
  target.hidden = !message;
}

async function sendManagement(path, body, messageTarget) {
  if (!canManage || writing) return null;
  writing = true;
  showStatusMessage(messageTarget, "處理中…");
  try {
    const response = await fetch(new URL(`manage/${path}`, api), {
      method: "POST",
      credentials: "omit",
      cache: "no-store",
      headers: { ...authHeaders(true), "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (response.status === 403) throw new Error("沒有操作權限，請開啟店家管理連結。");
    if (response.status === 422) throw new Error("請確認輸入格式是否正確。");
    if (!response.ok) throw new Error("操作失敗，請稍後再試。");
    const result = await response.json();
    showStatusMessage(messageTarget, result.message || "完成");
    return result;
  } catch (error) {
    showStatusMessage(messageTarget, error instanceof TypeError ? "無法連上伺服器，請重試。" : error.message);
    return null;
  } finally {
    writing = false;
  }
}

function showManualResult(result, attempt) {
  if (!result || manualAttempt !== attempt) return;
  manualSplits.replaceChildren();
  manualSplits.hidden = !result.options;
  for (const groups of result.options || []) {
    manualSplits.append(actionButton(groups.join("＋"), async () => {
      const choice = await sendManagement(
        "manual/choose",
        { request_id: attempt.id, offer_id: result.offer_id, groups },
        managementStatus,
      );
      showManualResult(choice, attempt);
    }));
  }
  if (result.message.startsWith("訂位成功") || result.message.startsWith("這筆訂位已成立")) {
    manualForm.reset();
    manualAttempt = null;
    get("manual-day").value = attempt.day;
    get("manual-time").value = "18:00";
    get("manual-people").value = "2";
    day.value = attempt.day;
    loadDay();
  }
}

manualForm.addEventListener("input", () => {
  manualSplits.hidden = true;
  manualSplits.replaceChildren();
});

manualForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (writing) return;
  const details = {
    day: get("manual-day").value,
    time: get("manual-time").value,
    people: get("manual-people").valueAsNumber,
    name: get("manual-name").value.trim(),
    contact: get("manual-contact").value.trim(),
  };
  const signature = JSON.stringify(details);
  if (!manualAttempt || manualAttempt.signature !== signature) {
    manualAttempt = { signature, id: crypto.randomUUID(), day: details.day };
  }
  const attempt = manualAttempt;
  const result = await sendManagement("manual", { ...details, request_id: attempt.id }, managementStatus);
  showManualResult(result, attempt);
});

async function cancelBooking(reference) {
  if (writing || !window.confirm(`確定取消訂位 ${reference} 嗎？（若該時段有候補將自動觸發 10 分鐘保留通知）`)) return;
  const result = await sendManagement(`reservations/${encodeURIComponent(reference)}/cancel`, {}, simStatus);
  if (result) loadDay();
}

async function cancelWaitlist(waitlistId) {
  if (writing || !window.confirm(`確定取消候補 ${waitlistId} 嗎？`)) return;
  const result = await sendManagement(`waitlist/${encodeURIComponent(waitlistId)}/cancel`, {}, simStatus);
  if (result) loadDay();
}

async function manageHold(waitlistId, action) {
  const label = action === "confirm" ? "代為確認成立訂位" : "放棄保留並讓給下一位";
  if (writing || !window.confirm(`確定要對候補 ${waitlistId} 執行「${label}」嗎？`)) return;
  const result = await sendManagement(`holds/${encodeURIComponent(waitlistId)}/${action}`, {}, simStatus);
  if (result) loadDay();
}

function openMove(booking) {
  if (writing) return;
  moveAttempt = { reference: booking.reference };
  get("move-title").textContent = `訂位改期 ${booking.reference}`;
  get("move-day").value = day.value;
  get("move-time").value = booking.start;
  showStatusMessage(moveStatus, "");
  moveDialog.showModal();
}

get("move-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (writing || !moveAttempt) return;
  const details = { day: get("move-day").value, time: get("move-time").value };
  const signature = JSON.stringify(details);
  if (moveAttempt.signature !== signature) {
    moveAttempt.signature = signature;
    moveAttempt.id = crypto.randomUUID();
  }
  const result = await sendManagement(
    `reservations/${encodeURIComponent(moveAttempt.reference)}/reschedule`,
    { ...details, request_id: moveAttempt.id },
    moveStatus,
  );
  if (result?.message.startsWith("改期成功")) {
    day.value = details.day;
    moveDialog.close();
    showStatusMessage(simStatus, result.message);
    loadDay();
  }
});
get("close-move").addEventListener("click", () => moveDialog.close());

async function applySimulatedTime(isoValue) {
  const result = await sendManagement("sim-time", { datetime: isoValue }, simStatus);
  if (result) loadDay();
}

document.querySelectorAll(".preset-time").forEach((btn) => {
  btn.addEventListener("click", () => applySimulatedTime(btn.dataset.time));
});

get("sim-time-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const val = get("sim-datetime").value;
  if (!val) {
    showStatusMessage(simStatus, "請先選擇日期與時間。");
    return;
  }
  applySimulatedTime(val);
});

get("btn-reset-time").addEventListener("click", () => applySimulatedTime(null));

get("btn-seed-t04").addEventListener("click", async () => {
  const result = await sendManagement("seed-t04", {}, simStatus);
  if (result) {
    day.value = "2026-12-24";
    loadDay();
  }
});

get("btn-reset-all").addEventListener("click", async () => {
  if (!window.confirm("確定清空所有測試資料（訂位、候補、保留、提醒紀錄與模擬時間）嗎？")) return;
  const result = await sendManagement("reset", {}, simStatus);
  if (result) loadDay();
});

function changeDay(offset) {
  day.value = addDays(day.value || "2026-12-24", offset);
  loadDay();
}

get("previous").addEventListener("click", () => changeDay(-1));
get("next").addEventListener("click", () => changeDay(1));
get("jump-1224").addEventListener("click", () => { day.value = "2026-12-24"; loadDay(); });
get("jump-1225").addEventListener("click", () => { day.value = "2026-12-25"; loadDay(); });
get("today").addEventListener("click", () => { day.value = todayInTaipei(); loadDay(); });
refresh.addEventListener("click", loadDay);
day.addEventListener("change", loadDay);

// Default to assignment test date 2026-12-24
day.value = "2026-12-24";
get("manual-day").value = "2026-12-24";
get("sim-datetime").value = "2026-12-24T11:00";
loadDay();
