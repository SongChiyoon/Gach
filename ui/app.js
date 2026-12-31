"use strict";

const API = window.BACKEND_URL;
const $ = (id) => document.getElementById(id);
// 다른 모양의 화면(/demo)이 표시 방법만 바꿔 끼우는 자리. 기본 화면에서는 비어 있다.
const SKIN = window.GACH_SKIN || {};
const EVENT_TYPES = [
  "task_started", "status_updated", "assistant_delta", "tool_started", "tool_completed",
  "tool_failed", "usage_updated", "task_completed", "task_failed", "task_cancelled",
];
const TERMINAL = { task_completed: "Complete", task_failed: "Failed", task_cancelled: "Cancelled" };
const EXAMPLES = [
  "최근 출시된 Claude 모델의 API 가격과 주요 특징을 비교해줘",
  "국내 주요 기업에서 현재 모집 중인 AI Agent 개발 관련 채용공고를 찾아줘",
  "서울 강남구 아파트 2026년 10월 전용 84㎡ 근처 실거래가를 정리해줘",
];

let current = null;   // 화면에 보이는 세션 ID
let live = null;      // 실행 중인 작업에 붙은 스트림 {taskId, close}
let generation = 0;   // 늦게 도착한 이전 세션의 응답을 버리기 위한 번호

class Offline extends Error {}

async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch(API + path, {
      method,
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new Offline("백엔드에 연결할 수 없습니다.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `요청이 실패했습니다 (HTTP ${response.status}).`);
  return data;
}

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

// --- 답변 표시 ---

// "80~88㎡ … 9~10월"의 물결표가 취소선으로 바뀌지 않게 취소선 문법을 끈다 (FR-UI-8)
marked.use({ gfm: true, breaks: true, tokenizer: { del: () => undefined } });
DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName === "A") {
    node.target = "_blank";
    node.rel = "noopener noreferrer";
  }
});

function renderAnswer(node, text) {
  // 이미지를 막는다. 답변에 섞인 외부 이미지 주소가 정보를 밖으로 보낼 수 있다.
  node.innerHTML = DOMPurify.sanitize(marked.parse(text), {
    USE_PROFILES: { html: true },
    FORBID_TAGS: ["img", "picture", "video", "audio", "style", "form", "input", "button"],
    FORBID_ATTR: ["style"],
  });
}

function traceLine({ type, data: d }) {
  switch (type) {
    case "task_started":
      return `[Start] 모델 ${d.model}${d.resume ? " · 이전 대화 이어가기" : ""}`;
    case "status_updated": {
      if (d.stage !== "Planning") return `[${d.stage}] ${d.message}`;
      const servers = d.mcp_servers.map((s) => `${s.name}(${s.status})`).join(", ");
      return `[${d.stage}] ${d.message} (도구 ${d.tools.length}개, skill ${d.skills.length}개, 서버: ${servers || "없음"})`;
    }
    case "tool_started":
      return `[${d.category}] ${d.tool} 실행 — ${d.summary}`;
    case "tool_completed":
      return `✅ ${d.tool} 완료 (${d.duration_ms} ms)`;
    case "tool_failed":
      return `❌ ${d.tool} 실패 — ${d.error}`;
    case "usage_updated":
      return `💰 비용 $${d.cost_usd.toFixed(4)} · turns ${d.num_turns} · in ${d.usage.input_tokens ?? 0} / out ${d.usage.output_tokens ?? 0} tokens`;
    default:
      return TERMINAL[type] ? `[${TERMINAL[type]}] ${d.reason}` : null;
  }
}

function newTrace(label, open) {
  if (SKIN.trace) return SKIN.trace(label, open);
  const list = el("ol");
  const box = el("details", { className: "trace", open }, el("summary", { textContent: label }), list);
  const add = (event) => {
    const line = traceLine(event);
    if (line) list.append(el("li", { textContent: line, title: event.data.preview || "" }));
  };
  return { box, list, add };
}

/** 이벤트 스트림에 붙는다. 끊기면 EventSource가 마지막 순번부터 이어 받는다. */
function openStream(taskId, { onEvent, onDrop = () => {} }) {
  const source = new EventSource(`${API}/tasks/${taskId}/events`);
  let seen = 0;
  for (const type of EVENT_TYPES) {
    source.addEventListener(type, (message) => {
      const event = JSON.parse(message.data);
      if (event.seq <= seen) return;
      seen = event.seq;
      if (TERMINAL[type]) source.close();
      onEvent(event);
    });
  }
  source.onerror = () => onDrop(source.readyState === EventSource.CLOSED);
  return () => source.close();
}

// --- 메시지 ---

function pastTrace(taskId) {
  const trace = newTrace("작업 과정 보기", false);
  let loaded = false;
  trace.box.addEventListener("toggle", () => {
    if (!trace.box.open || loaded) return;
    loaded = true;
    const close = openStream(taskId, {
      onEvent: trace.add,
      onDrop: () => {
        close();
        if (!trace.list.children.length) {
          loaded = false;
          trace.box.open = false;
          showError("작업 과정을 불러오지 못했습니다.");
        }
      },
    });
  });
  return trace.box;
}

function messageNode(message) {
  if (message.role === "user") return el("div", { className: "user", textContent: message.content });
  const answer = el("div", { className: "answer" });
  renderAnswer(answer, message.content);
  return el("article", {}, ...(message.task_id ? [pastTrace(message.task_id)] : []), answer);
}

function scrollDown(force) {
  const box = $("messages");
  if (force || box.scrollHeight - box.scrollTop - box.clientHeight < 160) box.scrollTop = box.scrollHeight;
}

function attach(task) {
  detach();
  const trace = newTrace("작업 과정", true);
  const answer = el("div", { className: "answer" });
  const clock = el("span");
  const stop = el("button", { textContent: "작업 중단", type: "button" });
  const bar = el("div", { className: "running" }, clock, stop);
  $("messages").append(el("article", {}, trace.box, answer, bar));

  let text = "";
  let dropped = false;
  let frame = 0;
  const tick = () => {
    const seconds = Math.max(0, Math.floor(Date.now() / 1000 - task.created_at));
    clock.textContent = dropped
      ? `⚠️ 서버와 연결이 끊겨 다시 연결하고 있습니다… ${seconds}초`
      : `⏳ 실행 중… ${seconds}초`;
  };
  tick();
  const timer = setInterval(tick, 500);

  stop.onclick = async () => {
    stop.disabled = true;
    stop.textContent = "중단 요청 중…";
    try {
      await api(`/tasks/${task.id}/cancel`, "POST");
    } catch (e) {
      showError(e.message);
      stop.disabled = false;
      stop.textContent = "작업 중단";
    }
  };

  const finish = async (event) => {
    detach();
    bar.remove();
    trace.box.open = false;
    const { text: final, reason } = event.data;
    renderAnswer(answer, event.type === "task_completed" ? final : `⚠️ ${reason}\n\n${final}`);
    setBusy(false);
    scrollDown(false);
    await Promise.all([loadSessions(), loadUsage(), loadHeader()]).catch(report);
  };

  const closeStream = openStream(task.id, {
    onEvent: (event) => {
      dropped = false;
      trace.add(event);
      if (event.type === "assistant_delta") {
        text += event.data.text;
        // 글자마다 전체를 다시 그리지 않고 화면 갱신마다 한 번만 그린다
        frame ||= requestAnimationFrame(() => {
          frame = 0;
          if (live) renderAnswer(answer, text);
          scrollDown(false);
        });
      } else if (TERMINAL[event.type]) {
        finish(event);
      }
      scrollDown(false);
    },
    onDrop: (closed) => {
      dropped = true;
      tick();
      if (closed && live) {
        detach();
        openSession(current).catch(report);
      }
    },
  });
  live = {
    taskId: task.id,
    close() {
      closeStream();
      clearInterval(timer);
      cancelAnimationFrame(frame);
    },
  };
  setBusy(true);
  scrollDown(true);
}

function detach() {
  live?.close();
  live = null;
}

// --- 화면 상태 ---

function showError(message) {
  $("error").textContent = message;
  $("error").hidden = !message;
}

function report(error) {
  if (error instanceof Offline) return showOffline();
  showError(error.message);
}

function showOffline() {
  detach();
  $("app").hidden = true;
  $("offline-url").textContent = API;
  $("offline").hidden = false;
}

function setBusy(busy) {
  $("send").disabled = busy;
}

function setTitle(session) {
  $("title").value = session.title;
  $("title").dataset.saved = session.title;
  $("engine-id").textContent = session.sdk_session_id ? session.sdk_session_id.slice(0, 13) : "";
  document.title = `${session.title} · Gach`;
}

async function loadHeader() {
  const id = current;
  const session = await api(`/sessions/${id}`);
  if (id === current && document.activeElement !== $("title")) setTitle(session);
}

async function loadSessions() {
  const sessions = await api("/sessions");
  $("sessions").replaceChildren(
    ...sessions.map((s) => {
      const button = el("button", { textContent: s.title, title: s.title, type: "button" });
      if (s.id === current) button.setAttribute("aria-current", "true");
      button.onclick = () => openSession(s.id).catch(report);
      return button;
    }),
  );
  return sessions;
}

async function openSession(id) {
  const mine = ++generation;
  detach();
  showError("");
  const session = await api(`/sessions/${id}`);
  if (mine !== generation) return;
  current = id;
  history.replaceState(null, "", `#${id}`);
  setTitle(session);
  $("messages").replaceChildren(...session.messages.map(messageNode));
  $("examples").hidden = session.messages.length > 0;
  setBusy(false);
  scrollDown(true);
  const running = session.tasks.find((t) => t.id === session.running_task_id);
  if (running) attach(running);
  await loadSessions();
}

async function newSession() {
  await openSession((await api("/sessions", "POST", {})).id);
}

async function send(prompt) {
  if (!prompt.trim() || live) return;
  showError("");
  setBusy(true);
  const id = current;
  try {
    const task = await api(`/sessions/${id}/tasks`, "POST", { prompt });
    if ($("prompt").value === prompt) $("prompt").value = "";
    if (id === current) {
      $("examples").hidden = true;
      $("messages").append(messageNode({ role: "user", content: task.prompt }));
      attach(task);
    }
    await Promise.all([loadSessions(), loadHeader()]);
  } catch (e) {
    if (!live) setBusy(false);
    report(e);
  }
}

// --- 사이드바 ---

async function loadUsage() {
  const u = await api("/usage");
  SKIN.usage?.(u);
  const money = (v) => `${v < 0 ? "-" : ""}$${Math.abs(v).toFixed(4)}`;
  $("usage").replaceChildren(
    ...[
      ["누적 API 비용", money(u.total_cost_usd)],
      ["프로젝트 예산", money(u.project_budget_usd)],
      ["잔여 예산", money(u.remaining_usd)],
    ].flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", { textContent: v })]),
  );
}

async function saveSettings(values, done) {
  try {
    showSettings(await api("/settings", "PATCH", values));
    $("side-status").textContent = done;
    showError("");
  } catch (e) {
    report(e);
    await loadSettings().catch(report);
  }
}

function showSettings(s) {
  $("model").replaceChildren(
    ...s.models.map((m) => el("option", { value: m.id, textContent: m.label, selected: m.id === s.model })),
  );
  $("max-turns").value = s.max_turns;
  $("max-budget").value = s.max_budget_usd;
  $("timeout").textContent = s.timeout_seconds;
}

async function loadSettings() {
  showSettings(await api("/settings"));
}

async function loadTools() {
  const [tools, skills] = await Promise.all([api("/tools"), api("/skills")]);
  $("builtin").replaceChildren(...tools.builtin_tools.map((t) => el("li", { textContent: t })));
  $("servers").replaceChildren(
    ...tools.mcp_servers.map((server) => {
      const box = el("input", {
        type: "checkbox", checked: server.enabled, disabled: !server.configured_enabled, name: server.name,
      });
      box.onchange = async () => {
        const off = [...$("servers").querySelectorAll("input:not(:disabled):not(:checked)")].map((i) => i.name);
        await saveSettings({ disabled_mcp: off }, `${server.name}: 다음 작업부터 ${box.checked ? "켜짐" : "꺼짐"}`);
        await loadTools().catch(report);
      };
      const note = server.configured_enabled ? "" : " (설정 파일에서 꺼짐)";
      return el("label", {}, box, server.name + note);
    }),
  );
  $("skills").replaceChildren(
    ...skills.map((s) => {
      const short = s.description.length > 45 ? `${s.description.slice(0, 45)}…` : s.description;
      const text = s.exists ? short : "문서 파일이 없습니다";
      return el("li", { title: s.description }, s.name, el("br"), el("small", { textContent: text }));
    }),
  );
}

// --- 이벤트 연결 ---

$("retry").onclick = () => start();
$("new-session").onclick = () => newSession().catch(report);
$("model").onchange = () => saveSettings({ model: $("model").value }, "모델을 저장했습니다.");
$("settings").onsubmit = (e) => {
  e.preventDefault();
  saveSettings(
    { max_turns: Number($("max-turns").value), max_budget_usd: Number($("max-budget").value) },
    "설정을 저장했습니다. 다음 작업부터 적용됩니다.",
  );
};
$("title").onkeydown = (e) => {
  if (e.key === "Enter" && !e.isComposing) $("title").blur();
};
$("title").onchange = async () => {
  try {
    setTitle(await api(`/sessions/${current}`, "PATCH", { title: $("title").value }));
    await loadSessions();
  } catch (e) {
    $("title").value = $("title").dataset.saved;
    report(e);
  }
};
$("delete-session").onclick = async () => {
  if (!confirm("이 대화를 삭제할까요? 메시지와 작업 기록이 함께 지워집니다.")) return;
  try {
    await api(`/sessions/${current}`, "DELETE");
    const [next] = await api("/sessions");
    await (next ? openSession(next.id) : newSession());
  } catch (e) {
    report(e);
  }
};
$("composer").onsubmit = (e) => {
  e.preventDefault();
  send($("prompt").value);
};
$("prompt").onkeydown = (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    send($("prompt").value);
  }
};
if (!SKIN.ownExamples) $("examples").replaceChildren(
  ...EXAMPLES.map((text) => el("button", { textContent: text, type: "button", onclick: () => send(text) })),
);

async function start() {
  try {
    const health = await api("/health");
    $("mock-warning").hidden = !health.mock;
    $("key-error").hidden = health.mock || health.api_key_set;
    SKIN.ready?.(health);
    $("offline").hidden = true;
    $("app").hidden = false;
    const [sessions] = await Promise.all([api("/sessions"), loadSettings(), loadUsage(), loadTools()]);
    const wanted = sessions.find((s) => s.id === location.hash.slice(1)) || sessions[0];
    await (wanted ? openSession(wanted.id) : newSession());
  } catch (e) {
    report(e);
  }
}

start();
