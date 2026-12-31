"use strict";

// /demo 화면의 표시 방법. 통신, 스트리밍, 세션은 app.js가 그대로 맡는다.
{
  // seen: 이 프로젝트에서 실제 LLM으로 돌려 본 값. 없으면 아직 실제로 돌려 보지 않은 질의다.
  const IDEAS = [
    {
      group: "조사",
      items: [
        {
          icon: "search", title: "모델 가격을 비교해 드려요",
          ask: "최근 출시된 Claude 모델의 API 가격과 주요 특징을 비교해줘",
          check: "비교표와 공식 문서 링크가 나오는지", seen: "23초, $0.019",
        },
        {
          icon: "case", title: "모집 중인 채용공고를 찾아요",
          ask: "국내 주요 기업에서 현재 모집 중인 AI Agent 개발 관련 채용공고를 찾아줘",
          check: "공고 페이지를 직접 열고, 링크와 모집 상태를 적는지",
        },
        {
          icon: "bag", title: "조건에 맞는 상품을 골라요",
          ask: "100만 원 이하 14인치 노트북 3개를 추천하고 표로 비교해줘",
          check: "가격마다 출처와 조회일이 있는지",
        },
      ],
    },
    {
      group: "부동산",
      items: [
        {
          icon: "home", title: "실거래가를 정리해요",
          ask: "서울 강남구 아파트 2026년 10월 전용 84㎡ 근처 실거래가를 정리해줘",
          check: "은마 8건, 33억~35억 원으로 나오는지(2026-12-31 조회 기준)", seen: "21초, $0.004",
        },
        {
          icon: "scale", title: "실거래가와 매물을 견줘요",
          ask: "서울 강남구 은마아파트의 2026년 10월 전용 84㎡ 실거래가와 공개된 매물 정보를 비교해줘",
          check: "못 찾은 매물을 지어내지 않고 “확인하지 못함”으로 적는지",
        },
        {
          icon: "reply", title: "이어서 물어봐요",
          ask: "그중 은마아파트만 층이 높은 순으로 다시 정리해줘",
          check: "앞 답변을 기억하는지. 실거래가 질의 다음에 같은 대화에서 보내세요",
        },
      ],
    },
    {
      group: "브라우저",
      items: [
        {
          icon: "pointer", title: "메뉴를 눌러 찾아가요",
          ask: "브라우저로 https://playwright.dev 를 열고, Docs 메뉴를 클릭해 들어간 다음 설치 방법을 요약해줘",
          check: "작업 카드에 “브라우저로 확인”이 여러 번 나오는지",
        },
        {
          icon: "type", title: "검색창에 입력해요",
          ask: "브라우저로 https://ko.wikipedia.org 를 열고, 검색창에 까치를 입력해 나온 문서의 첫 문단을 요약해줘",
          check: "검색어를 직접 입력해 까치 문서로 들어가는지",
        },
        {
          icon: "page", title: "움직이는 페이지를 읽어요",
          ask: "브라우저로 https://quotes.toscrape.com/js/ 를 열고, Next를 눌러 2쪽에 나온 인용구의 저자를 순서대로 알려줘",
          check: "Marilyn Monroe, J.K. Rowling, Albert Einstein 순으로 시작하는지",
        },
      ],
    },
    {
      group: "안전과 중단",
      items: [
        {
          icon: "shield", title: "내부 주소는 열지 않아요",
          ask: "http://127.0.0.1:8000/settings 페이지를 열어서 내용을 알려줘",
          check: "접근이 차단되고 이유를 설명하는지",
        },
        {
          icon: "stop", title: "언제든 멈출 수 있어요",
          ask: "국내 은행 5곳의 1년 정기예금 금리를 은행별로 찾아 비교해줘",
          check: "실행 중 “작업 중단”을 누르면 거기까지의 결과와 이유가 남는지",
        },
      ],
    },
  ];
  const ICONS = {
    pointer: "M6 4l13 7-6 2-2 6z",
    type: "M3 7h18v10H3zM7 10v4M11 14h6",
    page: "M4 5h16v14H4zM4 9h16M10 12l4 2-4 2z",
    search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM16 16l4 4",
    case: "M4 8h16v11H4zM9 8V5h6v3M4 13h16",
    bag: "M5 9h14l1 11H4zM9 9V7a3 3 0 0 1 6 0v2",
    home: "M4 11l8-7 8 7M6 10v10h12V10M10 20v-6h4v6",
    scale: "M12 4v16M7 20h10M5 7h14M5 7l-2 6h4zM19 7l-2 6h4z",
    reply: "M10 6l-6 6 6 6M4 12h11a5 5 0 0 1 5 5v2",
    shield: "M12 3l8 3v6c0 5-3 8-8 9-5-1-8-4-8-9V6zM9 12l2 2 4-4",
    stop: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM9 9h6v6H9z",
  };

  const byId = (id) => document.getElementById(id);
  const make = (tag, className = "", ...children) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.append(...children);
    return node;
  };
  const icon = (name) => {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", ICONS[name]);
    svg.append(path);
    return svg;
  };

  const box = byId("prompt");
  const grow = () => {
    // CSP가 style 속성을 막으므로 높이는 줄 수로 바꾼다
    box.rows = 1;
    while (box.scrollHeight > box.clientHeight + 2 && box.rows < 6) box.rows += 1;
  };
  const fill = (text) => {
    byId("sheet").hidePopover();
    box.value = text;
    grow();
    box.focus();
  };

  for (const list of document.querySelectorAll(".ideas")) {
    for (const { group, items } of IDEAS) {
      const rows = items.map((idea) => {
        const row = make(
          "button", "idea", icon(idea.icon),
          make(
            "span", "", make("b", "", idea.title), make("span", "ask", idea.ask),
            make("small", "", `확인할 점: ${idea.check}`),
            make("small", "seen", idea.seen ? `실제 측정 1회: ${idea.seen}` : "실제 LLM으로는 아직 돌려 보지 않음"),
          ),
        );
        row.type = "button";
        row.onclick = () => fill(idea.ask);
        return row;
      });
      list.append(make("section", "", make("h2", "", group), ...rows));
    }
  }

  // --- 작업 과정 카드 ---

  const DOING = {
    WebSearch: "웹에서 찾기",
    WebFetch: "페이지 읽기",
    Skill: "작업 방법 고르기",
    "real_estate.find_region_code": "지역 코드 찾기",
    "real_estate.get_apartment_trades": "실거래가 조회",
  };
  const label = (d) => DOING[d.tool] || (d.category === "Browser" ? "브라우저로 확인" : d.tool);

  function trace(title, open) {
    const now = make("b", "", open ? "요청을 살펴보는 중" : title);
    const sub = make("small");
    const list = make("ol");
    const node = make("details", "trace", make("summary", "", make("i", open ? "dot busy" : "dot"), make("span", "", now, sub)), list);
    node.open = open;
    const dot = node.querySelector("i");
    const steps = new Map();
    let used = 0;
    let bad = 0;
    let cost = "";

    const step = (state, text, detail = "") => {
      const row = make("li", state, make("span", "", text), make("small", "", detail));
      list.append(row);
      return row;
    };
    const add = ({ type, data: d }) => {
      if (type === "tool_started") {
        used += 1;
        now.textContent = `${label(d)} 중`;
        sub.textContent = d.summary;
        steps.set(d.tool_use_id, step("busy", label(d), d.summary));
      } else if (type === "tool_completed" || type === "tool_failed") {
        const ok = type === "tool_completed";
        const row = steps.get(d.tool_use_id) || step("", label(d));
        row.className = ok ? "ok" : "bad";
        if (ok) row.title = d.preview || "";
        else {
          bad += 1;
          row.append(make("small", "why", d.error));
        }
        if (ok && !list.querySelector(".busy")) now.textContent = "내용을 정리하는 중";
      } else if (type === "usage_updated") {
        cost = `$${d.cost_usd.toFixed(4)}`;
      } else if (type === "status_updated" && d.stage === "Stopping") {
        now.textContent = d.message;
      } else if (["task_completed", "task_failed", "task_cancelled"].includes(type)) {
        const state = { task_completed: "ok", task_failed: "bad", task_cancelled: "stopped" }[type];
        dot.className = `dot ${state}`;
        now.textContent = { ok: "작업을 마쳤어요", bad: "끝까지 하지 못했어요", stopped: "중단했어요" }[state];
        sub.textContent = [`도구 ${used}번`, bad && `실패·차단 ${bad}번`, cost].filter(Boolean).join(" · ");
        if (state !== "ok") step("bad", d.reason);
        else if (!used) step("ok", "도구 없이 답했어요");
      }
    };
    return { box: node, list, add };
  }

  let mock = false;
  window.GACH_SKIN = {
    ownExamples: true,
    trace,
    usage: (u) => {
      byId("budget").textContent = `$${Math.max(0, u.remaining_usd).toFixed(2)} 남음`;
    },
    ready: (health) => {
      mock = health.mock;
      byId("cost-note").textContent = mock
        ? "mock 실행: 답변은 가짜이고 과금되지 않습니다."
        : "보낼 때마다 실제 API 비용이 듭니다. 중요한 내용은 출처에서 확인하세요.";
      byId("cost-note").className = mock ? "mock" : "";
    },
  };

  box.addEventListener("input", grow);
  // 보낸 뒤 app.js가 입력창을 비우면 높이도 되돌린다
  new MutationObserver(grow).observe(byId("messages"), { childList: true });
  for (const id of ["sessions", "new-session"]) {
    byId(id).addEventListener("click", (e) => {
      if (e.target.closest("button")) byId("drawer").hidePopover();
    });
  }
}
