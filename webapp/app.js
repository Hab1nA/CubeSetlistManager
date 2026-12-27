/* 新前端：导航 + /state 轮询渲染 + 各页功能。组件类名见 app.css。 */
const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));

// JS 错误取证：截图脚本从 window.__errs 读走
window.__errs = [];
addEventListener("error", e => window.__errs.push(
    e.message + "@" + (e.filename || "").split("/").pop() + ":" + e.lineno));
addEventListener("unhandledrejection",
                e => window.__errs.push("rejection: "
                    + String(e.reason && e.reason.stack || e.reason)
                      .split("\n").slice(0, 2).join(" ⏎ ")));

let stState = null, plCache = null, stCur = null;
let plSelFromPl = false;    // 详情面板选中来源：pl=播放列表行（行为卡仅此显示）

// ---- 启用类绿钮（.tgl）：点文字即启停，启用=绿 ----
function setTgl(btn, on) {
  btn.classList.toggle("on", !!on);
  btn.setAttribute("aria-pressed", String(!!on));
}

// ---- toast（替代全部 alert；err 档 5 秒+可手动点关）----
function toast(msg, kind) {
  const box = $("#toasts");
  while (box.children.length >= 4) box.firstChild.remove();
  const t = document.createElement("div");
  t.className = "toast" + (kind === "err" ? " err" : "");
  t.textContent = msg;
  t.addEventListener("click", () => t.remove());   // 手动关（err 长驻）
  box.appendChild(t);
  setTimeout(() => {
    t.classList.add("out");
    setTimeout(() => t.remove(), 200);
  }, kind === "err" ? 5000 : 2600);
}

// ---- 两段式确认（替代 confirm）：首点变「确认…？」3s 回弹，再点执行 ----
function armConfirm(btn, fn, confirmText) {
  const disarm = () => {
    if (!btn.dataset.armed) return;
    clearTimeout(+btn.dataset.t);
    delete btn.dataset.armed;
    btn.classList.remove("armed");
    btn.textContent = btn.dataset.orig;
    document.removeEventListener("keydown", btn._armEsc, true);
    delete btn._armEsc;
  };
  if (btn.dataset.armed) {
    disarm();
    fn();
    return;
  }
  btn.dataset.orig = btn.textContent;
  btn.textContent = confirmText || "确认移除？";
  btn.classList.add("armed");
  btn.dataset.armed = "1";
  btn._armEsc = e => {          // Esc=撤武装（键盘流可取消危险操作）
    if (e.key !== "Escape") return;
    e.preventDefault();
    e.stopPropagation();
    disarm();
    btn.focus();
  };
  document.addEventListener("keydown", btn._armEsc, true);
  btn.dataset.t = setTimeout(disarm, 3000);
}

// ---- popover（替代 prompt 链 / ⋯ 菜单）：锚定面板，外点/ESC 关闭 ----
let popEl = null, popAnchor = null;
function _popOut(e) { if (popEl && !popEl.contains(e.target)) closePop(); }
function _popEsc(e) {
  if (e.key === "Escape") {
    e.stopPropagation();   // 弹层收口后不再落到全局 Esc（演出退出等）
    closePop();
  }
}
function closePop() {
  if (!popEl) return;
  popEl.remove();
  popEl = null;
  document.removeEventListener("pointerdown", _popOut, true);
  document.removeEventListener("keydown", _popEsc, true);
  if (popAnchor && popAnchor.isConnected)   // 焦点还回锚点（键盘流不丢）
    popAnchor.focus();
  popAnchor = null;
}
function popover(anchor, build) {
  closePop();
  popAnchor = anchor;
  popEl = document.createElement("div");
  popEl.className = "pop";
  build(popEl, closePop);
  document.body.appendChild(popEl);
  const r = anchor.getBoundingClientRect();
  let x = Math.max(10, Math.min(r.left, innerWidth - popEl.offsetWidth - 10));
  let y = r.bottom + 8;
  if (y + popEl.offsetHeight > innerHeight - 10)
    y = Math.max(10, r.top - popEl.offsetHeight - 8);
  popEl.style.left = x + "px";
  popEl.style.top = y + "px";
  document.addEventListener("pointerdown", _popOut, true);
  document.addEventListener("keydown", _popEsc, true);
  // 菜单 ↑↓=相邻菜单项移焦（表单弹层内输入框让位原生光标移动）
  popEl.addEventListener("keydown", e => {
    if ((e.key === "ArrowUp" || e.key === "ArrowDown")
        && e.target.classList.contains("menu-item")) {
      e.preventDefault();
      const items = $$(".menu-item", popEl);
      const t = items[items.indexOf(e.target)
          + (e.key === "ArrowUp" ? -1 : 1)];
      if (t) t.focus();
    }
  });
}
function menuItem(box, text, cls, fn) {
  const b = document.createElement("button");
  b.className = "menu-item" + (cls ? " " + cls : "");
  b.textContent = text;
  b.addEventListener("click", () => fn(b));
  box.appendChild(b);
  return b;
}

// ---- 行类元素键盘统一（元素层契约）：Tab 可达（tabIndex=0）；↑↓=容器内
// 相邻可聚焦行移焦；Alt+↑↓=数据移位（move）；Enter=主操作；触发类行
// （space=true）Space 同 Enter。行内按钮聚焦时放行原生，不劫持 ----
function kbdRow(el, act, move, space) {
  el.tabIndex = 0;
  el.addEventListener("keydown", e => {
    if (e.target !== el) return;
    if (e.key === "Enter" || (space && e.key === " ")) {
      e.preventDefault();
      act();
    } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      if (e.altKey && move) {
        e.preventDefault();
        move(e.key === "ArrowUp" ? -1 : 1);
        return;
      }
      // 可聚焦行=直接子级里 tabIndex=0 的元素（黑板格/隐藏页不在其列）
      const sibs = [...el.parentElement.children].filter(
          c => c.tabIndex === 0);
      const t = sibs[sibs.indexOf(el) + (e.key === "ArrowUp" ? -1 : 1)];
      if (t) {
        e.preventDefault();
        t.focus();
      }
    }
  });
}

// ---- 表单组键盘：组内 input Enter=主钮（disabled 放行），Esc=失焦让
// 全局键回归。select/checkbox 让位原生 ----
function formKeys(root, submit) {
  $$("input", root).forEach(el => el.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      e.preventDefault();
      el.blur();
    } else if (e.key === "Enter" && submit && !submit.disabled) {
      e.preventDefault();
      submit.click();
    }
  }));
}

// ---- 列表重建保焦：焦点在列表内时记键（attr 行识别键），重建后回同键
// 行；键没了=让位（删行场景由 removeRowNav 接管邻行）----
function kbdKeep(el, attr) {
  const ae = document.activeElement;
  const k = ae && el.contains(ae) && ae.dataset[attr] !== undefined
      ? ae.dataset[attr] : null;
  if (k === null || k === "") return null;
  return () => {
    const t = [...el.children].find(c => c.dataset[attr] === k
        && c.tabIndex >= 0);
    if (t) t.focus();
  };
}

// ---- 删行焦点归还：按删除前下标回落上一行（首行回落首行）；失败不动 ----
async function removeRowNav(sel, key, div) {
  const i = $$(sel + " .row").indexOf(div);
  const j = await plcmd2("remove", key);
  if (!j || !j.ok) return;
  const after = $$(sel + " .row");
  const t = after[Math.max(0, i - 1)];
  if (t) t.focus();
}

// ---- 长文本跑马灯（歌名/音色名/视频名）：溢出才启用，与 #now 同源 ----
// 测量守卫：隐藏页宽 0 不缓存（进页补测，防「溢出」误判为不溢出）；
// resize 后缓存失效统一重测。#now 保留专属探针（基态 break-all 折行）。
function marquee(el) {
  if (!el) return;
  const txt = el.textContent;
  const w = el.clientWidth;
  if (!w) {
    // 离屏节点（调用方建好行才 append）宽=0：不缓存、不判「不溢出」，
    // 登记到挂载后补测——否则这些跑马灯永远不会滚（VJ 格每 5 秒重建时
    // 也不在进页 rAF 覆盖范围）
    el.classList.remove("marq");
    el.dataset.txt = txt;
    delete el.dataset.mw;
    if (!el.isConnected) {
      if (!mqPending.includes(el))
        mqPending.push(el);
      scheduleMqPending();
    }
    return;
  }
  if (el.dataset.txt === txt && el.dataset.mw === String(w)) return;
  el.dataset.txt = txt;
  el.dataset.mw = String(w);
  el.classList.remove("marq");
  el.style.removeProperty("--marq");
  // 文字宽用 scrollWidth（布局溢出宽度）：与位移/动画无关（transform 平移
  // 和 text-indent 都不影响 layout overflow，实测两者恒等），也不受祖先
  // 变换缩放影响——Range 包围盒会带上 #main 的 show-in scale(.985)，演出
  // 模式下重测会把文字量短 1.5%，尾部裁掉一截
  const cs = getComputedStyle(el);
  const pad = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight);
  const inner = w - pad;
  const full = el.scrollWidth - pad;
  if (full > inner + 2) {
    el.style.setProperty("--marq", (inner - full) + "px");
    el.classList.add("marq");
  }
}
function marqueePage(root) {
  $$(".mq", root || document).forEach(marquee);
}
// 离屏补测队列：建行时 marquee() 拿不到宽（未挂载），挂载后统一补一次。
// rAF 负责「下一帧就补」（探针/首屏采样不会取到未测态），辅以 timeout
// 兜底——页面隐藏时 rAF 不派发，只靠它会把队列永久挂住
const mqPending = [];
let mqPendingT = null;
function marqueePending() {
  mqPendingT = null;
  for (let i = mqPending.length - 1; i >= 0; i--) {
    const el = mqPending[i];
    if (!el.isConnected) continue;      // 还没挂上：留着下轮
    mqPending.splice(i, 1);
    marquee(el);
  }
  if (mqPending.length) scheduleMqPending();
}
function scheduleMqPending() {
  if (mqPendingT) return;
  const once = () => {
    if (!mqPendingT) return;
    mqPendingT = null;
    marqueePending();
  };
  requestAnimationFrame(once);
  mqPendingT = setTimeout(once, 120);
}
window.__marq = marquee;   // 测试钩子（探针/控制台校验用，同 __qr 先例）
let mqResizeT = null;
addEventListener("resize", () => {
  clearTimeout(mqResizeT);
  mqResizeT = setTimeout(() => {
    $$(".mq").forEach(el => delete el.dataset.mw);
    marqueePage();
  }, 150);
});

// ---- 导航 ----
let curPage = "console", booted = false;
// 页面注册（可扩展性）：页面集与「进页/刷新」拉取面均由下表派生；新增页
// 三步清单见 docs/前端设计评审与改进方案.md 第五轮 X1
const PAGES = $$(".nav").filter(b => b.dataset.page).map(b => b.dataset.page);
const PAGE_REFRESH = {
  console: () => { refreshPlaylist(); refreshLog(); },
  setlist: () => {
    refreshPlaylist().then(() => { if (!endBehDirty) refreshEndBeh(); });
    refreshPoints();
    refreshKbdDetail();
  },
  pedal: () => { refreshPedal(true); refreshPedalDevices(); },
  kbd: () => { refreshKbd(); refreshInstCards(); },
  vj: () => refreshVj(true),
  settings: () => { refreshSettings(); refreshMr(); },
};
function pageRefresh(page) {
  const fn = PAGE_REFRESH[page];
  if (fn && booted) fn();
}
// 页面历史（侧栏顶部 后退/前进）：nav 入栈去重分叉截断；栈内跳转不回填
let navHist = ["console"], navIdx = 0, navFromHist = false;
function navCtlSync() {
  $("#nav-back").disabled = navIdx === 0;
  $("#nav-fwd").disabled = navIdx >= navHist.length - 1;
}
function navHistGo(delta) {
  const i = navIdx + delta;
  if (i < 0 || i >= navHist.length) return;
  navIdx = i;
  navFromHist = true;
  nav(navHist[i]);
}
function nav(page) {
  // 演出模式下点「去编排加入曲目」等跨页导航：先退出演出模式
  // （侧栏/状态栏被藏的非预期状态，时序红队 P2）
  if (page !== "console" && document.body.classList.contains("show"))
    setShow(false);
  if (booted && page !== curPage) {
    if (popEl) closePop();   // 换页收口弹层
    if (curPage === "setlist" && (recInst || recPend)) stopRecord();
    // 踩钉页进出 = 页面级静音开关（调绑/学习不误触发演出动作）；
    // 学习会话同录制会话：离页收口（音色映射卡片行为统一）
    if (curPage === "pedal") { pedalMute(false); learnCancel(); }
    if (page === "pedal") pedalMute(true);   // 数据拉取统一走 pageRefresh
  }
  curPage = page;
  if (navFromHist) navFromHist = false;
  else if (navHist[navIdx] !== page) {
    navHist = navHist.slice(0, navIdx + 1);
    navHist.push(page);
    navIdx = navHist.length - 1;
  }
  navCtlSync();
  // 底栏右侧提示词=当前页的页脚注（原正文区页脚注已移入底栏）
  sbNote();
  // 回主控台强制重测跑马灯：隐藏页期间 render 的 0 宽测量会把「溢出」
  // 误判为不溢出（dataset.txt 已更新不再复测）；进/出演出模式字号切换
  // 同理（时序红队 P2）
  if (page === "console") {
    const n = $("#now");
    if (n) delete n.dataset.txt;
  }
  $$(".nav").forEach(b => b.classList.toggle("on", b.dataset.page === page));
  $$(".page").forEach(p => p.classList.toggle("on", p.id === "p-" + page));
  // 隐藏页建行时宽 0 的跑马灯：进页补测（含差量守卫跳过重绘的行）
  requestAnimationFrame(() => marqueePage($("#p-" + page)));
  // 切页即时拉数据（不等轮询节拍；boot 前各页状态量尚未初始化）。
  // settings/VJ 无周期轮询：进页必拉（启动失败自愈——否则表单空白且
  // 保存钮灰死；VJ 映射同时强制重扫视频目录，兑现「即放即扫」）
  if (booted) pageRefresh(page);
}
// 侧栏顶部导航控件：后退/前进走历史栈；刷新=当前页同一拉取面
$("#nav-back").addEventListener("click", () => navHistGo(-1));
$("#nav-fwd").addEventListener("click", () => navHistGo(1));
$("#nav-ref").addEventListener("click", () => pageRefresh(curPage));
navCtlSync();
// 刷新/关闭兜底：踩钉页打开时页面卸载，静音与学习会话必须撤（否则踩钉
// 永久哑火 / 学习器占口）；录制会话同理停口（否则 winmm 输入口被无限期占用）
addEventListener("pagehide", () => {
  const post = (body) => fetch("/pedal/mute", {method: "POST",
      keepalive: true, headers: {"Content-Type": "application/json"},
      body}).catch(() => {});
  if (curPage === "pedal") {
    post(JSON.stringify({on: false}));
    fetch("/pedal/learn", {method: "POST", keepalive: true,
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({cancel: true})}).catch(() => {});
  }
  if (recInst || recPend)
    fetch("/kbdrecord", {method: "POST", keepalive: true,
                         headers: {"Content-Type": "application/json"},
                         body: JSON.stringify({inst: recInst || recPend,
                                               stop: true})}).catch(() => {});
});
$$(".nav").forEach(b => b.addEventListener("click", () => nav(b.dataset.page)));
document.addEventListener("click", ev => {
  const b = ev.target.closest("[data-nav]");
  if (b) nav(b.dataset.nav);
});
nav("console");
const pageOn = (...ids) => ids.some(id => curPage === id);
// 底栏右侧提示词：当前页 .page-note 的内容（正文区不占位）；
// 折叠源码换行成单空格（保留中西文间空格，不做整体去空格）
function sbNote() {
  const el = $("#sb-note");
  if (!el) return;
  el.classList.remove("err");   // 断连标识只在 poll 失败路径挂：正常轮询即摘
  const note = document.querySelector("#p-" + curPage + " .page-note");
  el.textContent = note ? note.textContent.replace(/\s+/g, " ").trim() : "";
}

// ---- 演出模式：进出动效 + ESC/F11 + 走带行「退出演出」钮 ----
const reduceMotion = () =>
    matchMedia("(prefers-reduced-motion: reduce)").matches;
// 意图态：退出动画窗（200ms 摘类）内 body.show 仍是旧值，键序按意图
// 判定——动画窗内 F11 = 取消退出（时序红队：按键被早退吞掉）
let showOn = false;
let showTimer = null;
// 演出模式窗口置顶（旧前端 topMost 迁移）：pywebview 壳 js_api 桥，
// 网页/平板端无此桥自动跳过；桥注入晚于首次切换时 ready 事件补投
function shellTopmost(on) {
  const api = window.pywebview && window.pywebview.api;
  if (api && api.set_topmost) api.set_topmost(!!on);
}
addEventListener("pywebviewready", () => shellTopmost(showOn));
function setShow(on) {
  on = !!on;
  if (on === showOn) return;
  showOn = on;
  shellTopmost(on);
  clearTimeout(showTimer);       // 动画窗内反向请求：撤销挂起的摘类定时器
  const body = document.body;
  const nowEl = $("#now");
  if (nowEl) delete nowEl.dataset.txt;   // 字号 42↔72 切换：强制重测滚动距
  if (on) {
    $("#main").classList.remove("leaving");
    nav("console");
    body.classList.add("show");
    refreshShowVjData();      // 演出模式 VJ 手动栏：进模式即刷新映射
  } else if (reduceMotion()) {
    body.classList.remove("show");
  } else {
    $("#main").classList.add("leaving");
    showTimer = setTimeout(() => {
      $("#main").classList.remove("leaving");
      body.classList.remove("show");
    }, 200);
  }
}
$("#btn-show").addEventListener("click", () => setShow(!showOn));
$("#show-exit").addEventListener("click", () => setShow(false));
// F11=进出切换；ESC 仅退出（popover 的 ESC 收口在各自监听里）
document.addEventListener("keydown", e => {
  if (e.key === "F11") {
    e.preventDefault();
    setShow(!showOn);
  } else if (e.key === "Escape" && showOn) {
    e.preventDefault();
    setShow(false);
  }
});
// 快捷键（审计 #24 默认键位表）：←→ 上下曲 / R 回零 / Shift+Space 全停
// （双键防误触）/ Ctrl+1..6 切页；输入框与弹层内不劫持（与空格同守卫）
document.addEventListener("keydown", e => {
  // Shift+空格归下方 panic 分支；此处放行会与全停同拍双触发（先起播再全停）
  if (e.key !== " " || e.repeat || e.shiftKey) return;
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "SELECT"
            || t.tagName === "TEXTAREA" || t.tagName === "BUTTON"
            || t.isContentEditable)) return;
  if (popEl) return;
  if (!pageOn("console")) return;
  e.preventDefault();
  const a = (!stState || !stState.tstate || stState.tstate === "stopped")
      ? "play" : $("#smart").dataset.action;
  if (a) cmd(a);
});
document.addEventListener("keydown", e => {
  if (e.repeat || popEl) return;
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "SELECT"
            || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
  if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
    if (!stState) return;
    e.preventDefault();
    // →=下一首（后端 nextIdx 单一来源，与 NEXT 卡/按钮同口径：置空态回
    // 打开工程首个条目）；←=上一首（cur 未定归一 -1→第一首）
    const cur = typeof stCur === "number" ? stCur : -1;
    const rows = stState.songs || [];
    const i = e.key === "ArrowRight"
        ? (typeof stState.nextIdx === "number" ? stState.nextIdx : -1)
        : Math.min(rows.length - 1, Math.max(0, cur - 1));
    const s = rows[i];
    if (s && i !== cur) switchTo(i, null, false, s.key);
  } else if (e.key === "r" || e.key === "R") {
    if (!pageOn("console")) return;
    e.preventDefault();
    cmd("rewind");
  } else if (e.key === " " && e.shiftKey) {
    if (!pageOn("console")) return;
    e.preventDefault();
    cmd("panic");
  } else if (e.ctrlKey && e.key >= "1" && e.key <= "9"
             && Number(e.key) <= PAGES.length) {
    e.preventDefault();
    nav(PAGES[Number(e.key) - 1]);
  }
});

// ---- HTTP（失败可见，不静默）----
// switch 带 key：后端在执行前一刻按 key 反查列表（多端重排后下标会
// 漂移到邻曲——红队 P0）；其它动作忽略 key
async function cmd(action, index, key) {
  const body = index === undefined ? {action}
      : key === undefined ? {action, index} : {action, index, key};
  try {
    const r = await fetch("/cmd", {method: "POST",
                                   headers: {"Content-Type": "application/json"},
                                   body: JSON.stringify(body)});
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      toast(j.error || "命令发送失败", "err");
      return false;
    }
    return true;
  } catch {
    toast("命令发送失败：网络异常", "err");
    return false;
  }
}
async function post(path, body) {
  try {
    const r = await fetch(path, {method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body)});
    const j = await r.json().catch(() => ({}));
    if (j && typeof j === "object") j._st = r.status;
    if (!r.ok) toast(j.error || "操作失败", "err");
    return j;
  } catch {
    toast("操作失败：网络异常", "err");
    return {ok: false};
  }
}

// ---- 走带 ----
$$("#transport [data-cmd]").forEach(b =>
  b.addEventListener("click", () => cmd(b.dataset.cmd)));
// 暂停⇄继续一键切换（对齐原 UI 的分开按钮：开始=独立钮从零起播，
// 暂停⇄继续按走带态切换；停止态无意义=禁用，起播只走「开始」）。
// 图标随态换 path（内联 SVG 与文字同字号同基线，替代旧 ⏸/▷ 字形）
const SMART = {playing: ["pause", "暂停"], paused: ["resume", "继续"]};
const SMART_ICON = {pause: "M5.7 4v8M10.3 4v8", resume: "M6 3.6v8.8L13 8z"};
$("#smart").addEventListener("click", () => {
  const a = $("#smart").dataset.action;
  if (a) cmd(a);
});
// 切歌统一入口（全部 switch 命令经此）：设置开了「切歌确认」且当前有
// 打开工程时走两段式（首点武装按钮，3 秒内再操作执行），否则直发。
// dbl=双击行场景：按钮是 hover 才现的行内「切歌」，武装时补 toast 提示；
// 双击的第二击已执行发包，随后的 dblclick 事件用 swLastFire 挡掉不重复武装。
let swLastFire = 0;
function switchTo(i, btn, dbl, key) {
  const st = stState;
  const fire = () => {
    // 确认窗 3s 内列表可能被重排（多端操作）：按 key 实时重解析。
    // key 已不在列表=条目被移除：中止并提示，绝不发武装时刻的旧下标
    // （红队 P0：陈旧索引切错歌）
    if (key && plCache && plCache.pl) {
      const j = plCache.pl.findIndex(x => x.key === key);
      if (j < 0) {
        toast("该曲目已不在播放列表", "err");
        refreshPlaylist();
        return;
      }
      i = j;
    }
    swLastFire = Date.now();
    cmd("switch", i, key);
  };
  if (dbl && Date.now() - swLastFire < 400) return;
  // 非双击的单发去重窗须盖过 busy 传播（执行+快照 400ms+/state 500ms）：
  // 400ms 窗内 t 与 t+0.45s 两击可双发，第二发对同曲再来一次完整关开
  // 工程（结论攻击实证）
  if (!dbl && Date.now() - swLastFire < 900) return;
  if (btn && st && st.confirm && st.open && typeof st.cur === "number"
      && i !== st.cur) {
    if (dbl && btn && !btn.dataset.armed)
      toast("再操作一次确认切换");
    armConfirm(btn, fire, "确认切换？");
    return;
  }
  fire();
}
$("#next-go").addEventListener("click", () => {
  // 目标全部取自 /state 单一来源 nextIdx（后端 _next 同口径：指针置空态
  // 回当前打开工程的首个条目，不再是本地 cur+1→第一首）。无 key 时走
  // index，不借 plCache
  const i = stState && typeof stState.nextIdx === "number"
      ? stState.nextIdx : null;
  const s = (i != null && stState && stState.songs)
      ? stState.songs[i] : null;
  if (!s) return;   // 目标行已不在（它端删空 NEXT）：不发裸下标（key 防线
                    // 会被 undefined 跳过），等 ≤500ms 轮询重绘卡面
  switchTo(i, $("#next-go"), false, s.key);
});

// 走带三态词表：与 ui_text.FOLLOW 同源；off=VJ 走带跟随未启用专用
const FOLLOW_TXT = {playing: "播放中", paused: "已暂停",
                    stopped: "未在播放", off: "未跟随"};
const fmt = s => {
  s = Math.max(0, Math.round(s || 0));
  return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
};

// ---- 主控台渲染 ----
let pedalPrevAge = null;
function render(st) {
  if (!$("#p-console")) return;
  if (!st.busy)   // 切歌期保持切歌前歌名不动（与移动页同口径），启动期明示
    $("#now").textContent = st.open ? st.projName
        : (st.ready ? "未打开工程" : "启动中…");
  // 超长歌名跑马灯：文本变化才重测重挂（每 500ms remove/add 会把
  // 14s 动画永远打回 0）；测量时临时 nowrap 拿单行宽（平时 break-all
  // 折行恒不溢出）。宽度用 scrollWidth（布局溢出宽，同 marquee()）：
  // Range 会被 #main 的演出模式入场缩放带偏，量短后尾部裁掉一截
  const nowEl = $("#now");
  if (nowEl.dataset.txt !== nowEl.textContent) {
    nowEl.dataset.txt = nowEl.textContent;
    nowEl.classList.remove("marq");
    nowEl.style.whiteSpace = "nowrap";
    const cs = getComputedStyle(nowEl);
    const pad = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight);
    const innerW = nowEl.clientWidth - pad;
    const fullW = nowEl.scrollWidth - pad;
    nowEl.style.whiteSpace = "";
    if (fullW > innerW + 2) {
      nowEl.style.setProperty("--marq", (innerW - fullW) + "px");
      nowEl.classList.add("marq");
    }
  }
  // 状态 chip + 时钟
  const chip = $("#tchip");
  chip.className = "chip " + (st.tstate || "stopped");
  // DAW 失联判别（审计 #2）：进程消失时不再假显「已暂停」。
  // 三态词表与 ui_text.FOLLOW 同源（VJ follow 另有 off 态，见 FOLLOW_TXT）
  chip.textContent = st.dawAlive === false ? "DAW 未运行" :
      st.busy ? "切换中…" :
      (FOLLOW_TXT[st.tstate] || "未在播放");
  const live = st.tstate === "playing" || st.tstate === "paused";
  const pos = live ? st.pos : 0;
  $("#clock").textContent = !live && pos <= 0 && !(st.dur > 0)
      ? "时长未知" : "已播 " + fmt(pos) + " · "
        + (st.dur > 0 ? "剩余 " + fmt(Math.max(0, st.dur - pos))
           : "时长未知");
  $("#clock").classList.toggle("dim", !live);
  $("#clock").classList.toggle("playing", live);
  $("#barfill").style.width =
      st.dur > 0 ? Math.min(100, st.pos / st.dur * 100) + "%" : "0";
  // 暂停⇄继续切换钮（busy 或停止态禁用；开始钮由 data-cmd 循环管 busy）
  const m = SMART[st.tstate] || ["", "暂停"];
  const smart = $("#smart");
  $("#smart-t").textContent = m[1];
  $("#smart-ic").setAttribute("d", SMART_ICON[m[0]] || SMART_ICON.pause);
  smart.dataset.action = st.busy ? "" : m[0];
  smart.disabled = !!st.busy || !m[0];
  smart.classList.toggle("pulse", !!st.busy);   // busy 脉动（F 批）
  // 全停是切换卡死时的安全阀（后端 busy 放行），其余走带键 busy 期禁用；
  // 行内切歌/定位点快跳同禁——关闭确认时的双击=两次完整工程切换
  // （时序红队 P2）
  $$("#transport [data-cmd]").forEach(b =>
      b.disabled = !!st.busy && b.dataset.cmd !== "panic");
  $$("#console-list .go-switch, #chips .chip-btn").forEach(b =>
      b.disabled = !!st.busy);
  // NEXT 卡（与 PC 横幅同口径：指针置空=（无），末尾=末尾；按钮目标走
  // 后端 nextIdx 单一来源——置空态它仍可点「回打开工程首个条目」）
  const rows = st.songs || [];
  const cur = typeof st.cur === "number" ? st.cur : -1;
  const nx = cur >= 0 ? rows[cur + 1] : null;
  $("#next").textContent = nx ? nx.name
      : (cur >= 0 ? (rows.length ? "末尾" : "—") : "（无）");
  $("#next").classList.toggle("has", !!nx);
  marquee($("#next"));
  $("#next-go").disabled = !(typeof st.nextIdx === "number") || !!st.busy;
  // 曲目列表（三态；签名不变不动 DOM，悬停态不被轮询冲掉）。
  // 签名必须含 plCache 键列：行上的 dataset.k（switch 防 P0 漂移的凭据）
  // 取自建行时刻的 plCache——若 /playlist 后到而签名不含键，行永不重建、
  // key 恒空，防线静默失效
  const list = $("#console-list");
  const sig = rows.length + ":" + cur + ":"
      + rows.map(r => (r.key || "") + r.name + r.dur).join("|");
  if (list.dataset.sig !== sig) {
    const keep = kbdKeep(list, "k");
    list.dataset.sig = sig;
    list.innerHTML = "";
    rows.forEach((s, i) => list.appendChild(consoleRow(s, i, cur)));
    if (keep) keep();     // 切歌/轮询重建不丢键盘焦点
  }
  $("#console-empty").hidden = rows.length > 0;
  $("#console-list").hidden = rows.length === 0;
  const cln = $("#cl-n");
  if (cln && cln.textContent !== rows.length + " 首")
    cln.textContent = rows.length + " 首";
  lamps(st);
  drawChips(st, cur);
  pedalLive(st);
  renderVjState();
  renderAppAddr();
  if (st.ver) $("#side-ver").textContent = st.ver;   // 版本号（git describe）
}
function consoleRow(s, i, cur) {
  const div = document.createElement("div");
  div.className = "row" + (i === cur ? " cur" : "")
      + (i < cur ? " played" : "");
  div.dataset.i = i;
  // key 直取 /state 行数据（同源同拍）；旧版从 plCache[i] 借键——两缓存
  // 节拍不同（500ms vs 1.5s），借键错位曾把切歌按钮指向错曲（红队 P1）
  div.dataset.k = s.key || ((plCache && plCache.pl && plCache.pl[i])
      ? plCache.pl[i].key : "");
  const no = document.createElement("span");
  no.className = "no";
  no.textContent = (i + 1) + ".";
  const eq = document.createElement("span");
  eq.className = "eq";
  eq.innerHTML = "<i></i><i></i><i></i>";
  const nm = document.createElement("span");
  nm.className = "nm mq";
  nm.textContent = s.name;
  nm.title = s.name;              // 截断时悬停可见全名
  marquee(nm);
  const go = document.createElement("button");
  go.className = "btn ghost xs go-switch";
  go.textContent = "切歌";
  go.addEventListener("click", ev => {
    ev.stopPropagation();
    switchTo(i, go, false, div.dataset.k);
  });
  const dur = document.createElement("span");
  dur.className = "dur";
  dur.textContent = s.dur;
  div.append(no, eq, nm, go, dur);
  div.addEventListener("dblclick", () => switchTo(i, go, true, div.dataset.k));
  kbdRow(div, () => switchTo(i, go, false, div.dataset.k));
  return div;
}

// ---- 状态灯（真实状态 + tooltip + 点击跳页）----
function lamps(st) {
  const set = (id, cls, tip) => {
    const el = $("#" + id);
    el.classList.remove("ok", "warn", "err");
    if (cls) el.classList.add(cls);
    el.dataset.tip = tip || "";
  };
  set("l-daw", st.dawAlive === false ? "err"
      : st.open ? "ok" : "err",
      st.dawAlive === false ? "DAW 进程未运行（已崩溃或被关闭）——"
          + "重启本软件可按设置自动拉起，或手动打开被控软件"
      : st.open ? "工程已打开：" + (st.projName || "") : "未打开工程");
  set("l-obs", st.obs ? "ok" : "warn",
      st.obs ? "obs-websocket 已连接"
      : (st.vj && st.vj.obsErr ? "OBS 未连接：" + st.vj.obsErr
         : "OBS 未连接"));
  set("l-loop", st.loop ? "ok" : "warn",
      st.loop ? "loopMIDI 运行中" : "loopMIDI 未运行");
  const pr = st.pedalRemote;
  set("l-pedal", !pr ? "" : (pr.link === "ok" && !pr.muted) ? "ok" : "warn",
      !pr ? "踩钉桥未就绪" : pr.muted
      ? "踩钉静音中：踩钉页打开期间的有意静音；已离开页面仍静音=关窗清理丢失，进一次踩钉页即恢复"
      : (pr.link === "ok"
      ? "转发链路健康：15s 内有信号" : pr.link === "stale"
      ? "转发链路超时：15s 内无信号" : (pr.enabled
      ? "未收到转发信号" : "未启用转发")));
  set("l-hot", st.webIp ? "ok" : "",
      st.webIp ? "服务地址 " + st.webIp : "移动端遥控服务未启动");
  set("l-remote", st.ready ? "ok" : "err",
      st.ready ? "遥控服务就绪" : "遥控服务未就绪");
}
$$(".lamp").forEach(el => el.addEventListener("click",
  () => nav(el.dataset.pageNav)));
// 侧栏退出钮：两段式确认（误触代价=整场演出中断）
$("#btn-exit").addEventListener("click", ev =>
    armConfirm(ev.currentTarget, () => {
      post("/exit", {}).then(() => toast("正在退出…"));
    }, "确认退出？"));

// ---- 定位点快跳 chips（当前曲目的定位点 → /cmd switch 即 GOTO）----
function drawChips(st, cur) {
  const box = $("#chips");
  const off = () => {          // 隐藏时清残留（含签名：同数据回来要重建）
    box.hidden = true;
    box.innerHTML = "";
    delete box.dataset.sig;
  };
  if (!plCache || !plCache.pl || cur < 0 || !plCache.pl[cur]) {
    off();
    return;
  }
  const baseKey = plCache.pl[cur].key.startsWith("pt:")
      ? ptBaseOf(plCache.pl[cur].key) : plCache.pl[cur].key;
  const items = [];
  plCache.pl.forEach((it, i) => {
    if (it.pt && it.key.startsWith("pt:")
        && ptBaseOf(it.key) === baseKey)
      items.push({i, key: it.key,
                  name: it.name.split(" · ").pop(), cur: i === cur});
  });
  if (!items.length) {
    off();
    return;
  }
  const sig = baseKey + ":" + items.map(x => x.name + x.cur).join("|");
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  box.hidden = false;
  box.innerHTML = "";
  const lbl = document.createElement("span");
  lbl.className = "lbl";
  lbl.textContent = "定位点快跳";
  box.appendChild(lbl);
  items.forEach(x => {
    const b = document.createElement("button");
    b.className = "chip-btn" + (x.cur ? " cur" : "");
    b.textContent = x.name;
    b.title = "点击切到该定位点，同工程免重开";
    b.addEventListener("click", () => switchTo(x.i, b, false, x.key));
    box.appendChild(b);
  });
}

// ---- 踩钉事件闪灯（lastEventAge 回落=新事件）----
function setKv(id, text, on) {
  const el = $("#" + id);
  el.textContent = text;
  el.className = "v " + (on ? "on" : "off");
}
// 最近踩钉事件框：lastEventAge 回落（/state 500ms 轮询沿）= 新事件，逐行追加
function pedalEvtLog() {
  const box = $("#pedal-evts");
  if (!box) return;
  const div = document.createElement("div");
  div.className = "ln";
  const t = document.createElement("span");
  t.className = "t";
  t.textContent = new Date().toTimeString().slice(0, 8);
  const m = document.createElement("span");
  m.className = "m";
  m.textContent = "踩钉信号";
  div.append(t, m);
  box.appendChild(div);
  while (box.children.length > 50) box.firstChild.remove();
  box.scrollTop = box.scrollHeight;
}

function pedalLive(st) {
  const pr = st.pedalRemote;
  const link = $("#pedal-link");
  if (pr) {
    const off = !pr.enabled && pr.link !== "ok" && pr.link !== "stale";
    link.textContent = pr.link === "ok" ? "健康"
        : pr.link === "stale" ? "超时" : (off ? "未启用" : "无信号");
    link.className = "stat-big " +
        (pr.link === "ok" ? "ok" : pr.link === "stale" ? "warn"
         : off ? "" : "err");
    const hb = $("#pedal-kv-hb"), unk = $("#pedal-kv-unknown");
    hb.textContent = pr.unknown > 0 ? "未识别 " + pr.unknown
        : (pr.enabled ? "正常" : "未启用");
    hb.className = "v " + (pr.unknown > 0 ? "warn"
        : (!pr.enabled ? "off" : "on"));
    unk.textContent = pr.unknown + " 个";
    unk.className = "v " + (pr.unknown > 0 ? "warn" : "off");
  } else {
    link.textContent = "—";
    link.className = "stat-big";
    setKv("pedal-kv-hb", "—", false);
    setKv("pedal-kv-unknown", "—", false);
  }
  const age = pr && pr.lastEventAge;
  if (typeof age === "number") {
    if (pedalPrevAge !== null && age < pedalPrevAge) pedalEvtLog();
    pedalPrevAge = age;
  }
}

let pollFails = 0;
async function poll() {
  try {
    // 5s 超时：进程活着但 HTTP 挂起时也走断连指示（挂起的 fetch
    // 不再永远 pending）；旧内核无 AbortSignal.timeout 则退化为原行为
    const opt = window.AbortSignal && AbortSignal.timeout
        ? {signal: AbortSignal.timeout(5000)} : {};
    const r = await fetch("/state", opt);
    if (r.ok) {
      if (pollFails >= 3) toast("连接已恢复");
      pollFails = 0;
      stState = await r.json();
      render(stState);
      stCur = stState.cur;
      sbNote();
    } else if (r.status === 401) {
      // 401 是可解释态（忘带配对令牌），与真断网区分——原被吞进「连接
      // 中断…重试中」，现场排障分不清
      const b = await r.json().catch(() => ({}));
      const el = $("#sb-note");
      el.textContent = b.needToken
          ? "需要配对令牌：用设置页扫码/链接（带 ?t=）打开本页"
          : "需要认证（401）";
      el.classList.add("err");
    } else {
      throw new Error(r.status);
    }
  } catch {
    pollFails++;
    if (pollFails >= 3) {          // 连续失败：底栏右侧常驻断连标识
      const el = $("#sb-note");
      el.textContent = "连接中断…重试中";
      el.classList.add("err");
    }
    /* 热点瞬断：下轮再取 */
  }
}

// ================= 编排页 =================
let plSel = null, selRowKey = null, ptSelPending = null;
let slQ = "", dragKey = null;

// ---- 编排时长三态（自动绿/手动黄/未知红「未知」；pt=段长按绿显示）----
// pt 键解析与后端 points.parse_pt_key 同口径（rpartition "#"）：
// 工程路径含 # 时按首个 # 切会把 base 与 id 全解错（红队 P2）
const ptBaseOf = k => k.slice(3, k.lastIndexOf("#"));
const ptIdOf = k => Number(k.slice(k.lastIndexOf("#") + 1));
// 行键 → 歌身份：裸键原样、pt 键归一宿主（勿用 ptBaseOf(k)||k——裸键
// 经 slice(3,-1) 产出非空垃圾串，两首不同歌可能撞成同块）
const songBaseOf = k => k.startsWith("pt:") ? ptBaseOf(k) : k;
const durCls = src => src === "manual" ? "dur-manual"
    : src === "unknown" ? "dur-unknown" : "dur-auto";
const durText = it => it.durSrc === "unknown" ? "未知" : (it.dur || "未知");

function libRow(s, inPl) {
  const div = document.createElement("div");
  div.className = "row";
  div.dataset.k = s.key;
  const tag = document.createElement("span");
  tag.className = "tag";
  tag.textContent = s.team;
  const nm = document.createElement("span");
  nm.className = "nm mq";
  nm.textContent = s.name;
  nm.title = s.name;              // 截断时悬停可见全名
  marquee(nm);
  const dur = document.createElement("span");
  dur.className = "dur " + durCls(s.durSrc);
  dur.textContent = durText(s);
  // 已加入=与播放列表行同款 ✕（确认后移出）；未加入=＋ 加入
  let tail;
  if (inPl) {
    tail = document.createElement("span");
    tail.className = "ops";
    const del = document.createElement("button");
    del.className = "danger";
    del.textContent = "✕";
    del.title = "移出播放列表";
    del.addEventListener("click", ev => {
      ev.stopPropagation();
      armConfirm(del, () => removeRowNav("#lib", s.key, div), "确认移除？");
    });
    tail.appendChild(del);
  } else {
    tail = document.createElement("button");
    tail.className = "lib-add";
    tail.textContent = "＋";
    tail.addEventListener("click", ev => {
      ev.stopPropagation();
      plcmd2("add", s.key);
    });
  }
  div.append(tag, nm, dur, tail);
  const pick = () => {
    // 行单击=选中该行；pt 条目选中该定位点（详情面板直接进编辑）；
    // ＋ 为唯一加入入口（防误触）
    const k = s.key;
    if (k.startsWith("pt:")) {
      const base = ptBaseOf(k);
      selectSong(k, base, ptIdOf(k), "lib");
    } else selectSong(k, k, null, "lib");
  };
  div.addEventListener("click", pick);
  kbdRow(div, pick);
  return div;
}
function drawLib() {
  if (!plCache || !plCache.lib || !plCache.pl) return;
  const lib = $("#lib");
  // 精确键匹配：素材库视图（含展开的 pt 条目）与播放列表同一键空间，
  // 部分移除的点条目要能单独加回（宿主归一会把它们全标「已加入」）
  const inPl = new Set(plCache.pl.map(it => it.key));
  const sig = plCache.lib.map(s => s.key + (inPl.has(s.key) ? 1 : 0)
      + (s.durSrc || "") + (s.dur || "")).join("|") + "#" + slQ
      + "#" + (selRowKey || "");
  if (lib.dataset.sig === sig) return;
  const keep = kbdKeep(lib, "k");
  lib.dataset.sig = sig;
  lib.innerHTML = "";
  const shown = [];
  plCache.lib.forEach(s => {
    const hit = !slQ || (s.name + " " + s.team).toLowerCase().includes(slQ);
    if (hit) shown.push(s);
  });
  const emptyEl = $("#lib-empty");
  emptyEl.hidden = shown.length > 0;
  // 场景区分：真空库引导设根；搜索无果提示清词（文本独立节点，
  // 不覆盖容器——按钮是静态子节点）
  if (!shown.length) {
    const btn = emptyEl.querySelector("button");
    let txt = emptyEl.querySelector(".empty-txt");
    if (!txt) {
      txt = document.createElement("div");
      txt.className = "empty-txt";
      emptyEl.insertBefore(txt, btn);
    }
    const libEmpty = !plCache.lib.length;
    txt.textContent = libEmpty ? "素材库为空"
        : "没有匹配「" + (slQ || "") + "」的曲目";
    btn.style.display = libEmpty ? "" : "none";
  }
  $("#lib-n").textContent = plCache.lib.length + " 首";
  $("#lib").hidden = shown.length === 0;   // 空态充满列表区（U2）
  shown.forEach(s => {
    const row = libRow(s, inPl.has(s.key));
    if (s.key === selRowKey) row.classList.add("sel");
    lib.appendChild(row);
  });
  if (keep) keep();     // 选中/删除后重建不丢键盘焦点
}
// 播放列表行 ⋯ 菜单：写入时长（手动，B5）/重新识别（回工程内原值）
function plMoreMenu(anchor, it) {
  popover(anchor, (box, close) => {
    menuItem(box, "写入时长…", "", () => {
      close();
      durPopover(anchor, it);
    });
    menuItem(box, "重新识别时长", "", () => {
      plcmd2("redict", it.key);
      close();
    });
  });
}
// 时长输入严格版（与后端 parse_mmss 对齐：拒 0/空段/科学计数/inf/nan/超界）
const parseDur = t => {
  const m = String(t || "").trim().match(/^(\d+)(?::(\d{1,2}))?$/);
  if (!m) return null;
  const v = m[2] !== undefined ? Number(m[1]) * 60 + Number(m[2])
      : Number(m[1]);
  return v > 0 && v < 1e7 ? v : null;
};
function durPopover(anchor, it) {
  popover(anchor, (box, close) => {
    const h = document.createElement("h4");
    h.textContent = "写入时长";
    box.appendChild(h);
    const sub = document.createElement("div");
    sub.className = "dim sm-txt";
    sub.textContent = it.name;
    box.appendChild(sub);
    const l = document.createElement("label");
    l.textContent = "秒数或 分:秒";
    const inp = document.createElement("input");
    inp.placeholder = "如 213 或 3:33";
    inp.inputMode = "numeric";
    if (it.durSrc !== "unknown" && it.dur) inp.value = it.dur;
    l.appendChild(inp);
    box.appendChild(l);
    const err = document.createElement("div");
    err.className = "field-err";
    box.appendChild(err);
    const btns = document.createElement("div");
    btns.className = "btns";
    const cancel = document.createElement("button");
    cancel.textContent = "取消";
    cancel.addEventListener("click", close);
    const okBtn = document.createElement("button");
    okBtn.className = "primary";
    okBtn.textContent = "写入";
    inp.addEventListener("keydown", e => {
      if (e.key === "Enter") { e.preventDefault(); okBtn.click(); }
    });
    okBtn.addEventListener("click", () => {
      if (parseDur(inp.value) === null) {
        err.textContent = "格式应为 秒数 或 分:秒，如 3:33";
        return;
      }
      plcmd2("setdur", it.key, {dur: inp.value.trim()});
      close();
    });
    btns.append(cancel, okBtn);
    box.appendChild(btns);
    setTimeout(() => { inp.focus(); inp.select(); });
  });
}
function plRow(i, it) {
  const div = document.createElement("div");
  div.className = "row";
  div.dataset.k = it.key;
  const handle = document.createElement("span");
  handle.className = "drag";
  handle.title = "拖拽排序";
  handle.textContent = "⠿";
  const no = document.createElement("span");
  no.className = "no";
  const nm = document.createElement("span");
  nm.className = "nm mq";
  const dur = document.createElement("span");
  dur.className = "dur " + durCls(it.durSrc);
  dur.textContent = durText(it);
  if (it.durSrc === "manual")
    dur.title = "手动时长，⋯ 菜单可重新识别";
  const ops = document.createElement("span");
  ops.className = "ops";
  const mk = (txt, title, cls) => {
    const b = document.createElement("button");
    b.textContent = txt;
    b.title = title;
    if (cls) b.className = cls;
    ops.appendChild(b);
    return b;
  };
  const go = mk("切歌", "");
  go.addEventListener("click", ev => {
    ev.stopPropagation();
    switchTo(i, go, false, it.key);
  });
  const up = mk("↑", "上移");
  up.addEventListener("click", ev => {
    ev.stopPropagation();
    movePlKey(it.key, -1);
  });
  const down = mk("↓", "下移");
  down.addEventListener("click", ev => {
    ev.stopPropagation();
    movePlKey(it.key, 1);
  });
  if (!it.pt) {           // pt 条目时长由起止点决定，后端必拒：不出菜单
    const more = mk("⋯", "写入时长 / 重新识别");
    more.addEventListener("click", ev => {
      ev.stopPropagation();
      plMoreMenu(more, it);
    });
  }
  const del = mk("✕", "移出播放列表", "danger");
  del.addEventListener("click", ev => {
    ev.stopPropagation();
    armConfirm(del, () => removeRowNav("#pl", it.key, div), "确认移除？");
  });
  div.append(handle, no, nm, dur, ops);
  const pick = () => {
    const k = it.key;
    if (k.startsWith("pt:")) {
      const base = ptBaseOf(k);
      selectSong(k, base, ptIdOf(k), "pl");
    } else selectSong(k, k, null, "pl");
  };
  div.addEventListener("click", pick);
  kbdRow(div, pick, d => movePlKey(it.key, d));
  // 拖拽排序：手柄按下才允许拖（不挡文本选择/点击）；pointerup 未进
  // dragstart 的复位（F 批：拖拽细节）
  handle.addEventListener("pointerdown", () => div.draggable = true);
  handle.addEventListener("pointerup", () => div.draggable = false);
  handle.addEventListener("pointercancel", () => div.draggable = false);
  div.addEventListener("dragstart", ev => {
    dragKey = it.key;
    div.classList.add("dragging");
    ev.dataTransfer.effectAllowed = "move";
    ev.dataTransfer.setData("text/plain", it.key);
  });
  div.addEventListener("dragend", () => {
    div.draggable = false;
    div.classList.remove("dragging");
    $$("#pl .row").forEach(r =>
        r.classList.remove("drop-above", "drop-below"));
    dragKey = null;
  });
  div.addEventListener("dragover", ev => {
    if (!dragKey || dragKey === it.key) return;
    ev.preventDefault();
    ev.dataTransfer.dropEffect = "move";
    const r = div.getBoundingClientRect();
    const before = ev.clientY < r.top + r.height / 2;
    div.classList.toggle("drop-above", before);
    div.classList.toggle("drop-below", !before);
  });
  div.addEventListener("dragleave", () =>
      div.classList.remove("drop-above", "drop-below"));
  div.addEventListener("drop", ev => {
    if (!dragKey || dragKey === it.key) return;
    ev.preventDefault();
    const r = div.getBoundingClientRect();
    const before = ev.clientY < r.top + r.height / 2;
    const tIdx = plCache.pl.findIndex(x => x.key === it.key)
        + (before ? 0 : 1);
    const from = plCache.pl.findIndex(x => x.key === dragKey);
    div.classList.remove("drop-above", "drop-below");
    movePl(from, from < tIdx ? tIdx - 1 : tIdx);
  });
  no.textContent = (i + 1) + ".";
  nm.textContent = it.name;
  nm.title = it.name;             // 截断时悬停可见全名
  marquee(nm);
  return div;
}
let movePend = false;    // move 在途门：回显未落地前放行=下一次 move 按
                         // 旧快照解析，会移错行/反向压回（结论攻击二/三轮
                         // /plcmd move 的漏放路径实证）
let moveStuck = false;   // 门保持态：POST 已落地但回显两拉皆败（断网）——
                         // 靠 1.5s 轮询 refreshPlaylist 落地后自动放门
async function movePl(from, to) {
  if (movePend) return;               // 在途门（含拖拽 drop 路径）
  if (from === to || from < 0 || to < 0 || !plCache
      || to >= plCache.pl.length) return;
  const item = plCache.pl[from];
  dragKey = null;                      // 拖拽收尾：恢复轮询重绘
  movePend = true;
  // key 随发：服务端执行时刻校验身份，快照窗口内它端增删时拒绝而非错移
  const j = await post("/plcmd",
      {op: "move", payload: {from, to, key: item.key}});
  if (j.ok) toast("已移动《" + item.name + "》");
  // 回显必须落地才放门：null（被在途调用取代）不算失败——再等一拉；
  // 两拉皆 false=真断网——保门+提示，任何调用方落地即自动放门
  const r = (await refreshPlaylist()) ?? (await refreshPlaylist());
  if (r === true) {
    movePend = false;
  } else {
    moveStuck = true;
    if (r === false)
      toast("网络不稳，列表未刷新；排序暂缓，恢复后自动继续", "err");
  }
}
// 点击时刻按键重解析再发 move：连点 ↑/拖拽落在在途刷新上时，建行下标
// 已过期（时序红队 P1：移错行）
function movePlKey(key, delta) {
  if (!plCache || !plCache.pl) return;
  const from = plCache.pl.findIndex(x => x.key === key);
  if (from < 0) return;
  movePl(from, from + delta);
}
function drawPl() {
  if (!plCache || !plCache.pl || dragKey) return;  // 拖拽中不重绘（防行从指针下消失）
  const el = $("#pl");
  const want = plCache.pl.map(it => it.key).join("|");
  const curIdx = typeof stCur === "number" ? stCur : -1;
  const sel = selRowKey;
  const sig = want + "#" + curIdx + "#" + sel + "#" + slQ
      + "#" + plCache.pl.map(x => x.name + x.dur + (x.durSrc || ""))
          .join("~");
  if (el.dataset.sig === sig) return;
  const keep = kbdKeep(el, "k");
  el.dataset.sig = sig;
  el.innerHTML = "";
  // 团队匹配与素材库同口径：pt 条目自带 team（_lib_view 原位展开），
  // 未启用定位点的曲才需回落宿主 key 查
  const teamOf = it => {
    const lib = plCache.lib.find(x => x.key === it.key)
        || (it.key.startsWith("pt:")
            ? plCache.lib.find(x => x.key === ptBaseOf(it.key)) : null);
    return lib ? (lib.team || "").toLowerCase() : "";
  };
  let rendered = 0;
  plCache.pl.forEach((it, i) => {
    if (!slQ || it.name.toLowerCase().includes(slQ)
        || teamOf(it).includes(slQ)) {
      rendered++;
      const r = plRow(i, it);
      if (i === curIdx) r.classList.add("cur");
      if (it.key === sel) r.classList.add("sel");
      el.appendChild(r);
    }
  });
  $("#pl-n").textContent = plCache.pl.length + " 首";
  if (keep) keep();     // 选中/移行/删除后重建不丢键盘焦点
  // 空态充满列表区（U2）；真空表引导加曲、搜索无果提示清词
  $("#pl").hidden = rendered === 0;
  $("#pl-empty").hidden = rendered > 0;
  $("#pl-empty").textContent = plCache.pl.length
      ? "没有匹配「" + slQ + "」的曲目，试试清空搜索词"
      : "从上方素材库点 ＋ 加入曲目";
}
function markPlSel() {
  $$("#pl .row").forEach(r =>
      r.classList.toggle("sel", r.dataset.k === selRowKey));
  $$("#lib .row").forEach(r =>
      r.classList.toggle("sel", r.dataset.k === selRowKey));
}
// 选中曲（素材库/播放列表行点击，pt 条目归一到宿主工程）：
// 详情面板（定位点+音色映射）跟随；换曲清定位点选择防串编辑
function selectSong(rowKey, base, ptId, src) {
  selRowKey = rowKey;
  plSelFromPl = src === "pl";   // 播完行为绑定播放列表条目：素材库
                                // 选中不显示行为卡
  ptSelPending = ptId || null;
  if (recInst) stopRecord();     // 录制目标定格在开始时的曲，换选即弃
  if (plSel !== base) {
    plSel = base;
    dtLoadingSince = 0;            // 新目标：快速自拉从 90ms 重新起步
    // 点行选中即落目标：首个 /kbd 直接查点段。旧路先查宿主段=白跑一轮
    // 装载，且旧响应晚到会闪「映射不可用」。点数据未到/点已删由
    // editKey 的存活校验回落宿主（refreshPoints 随后仍会校正）
    ptProj = ptId ? base : null;
    ptSel = ptId || null;
    // 数据在途时先清面板；dataset.sig 必须一并清：否则差量守卫见
    // 「签名同」跳过重绘（探针 p1 实证）
    dtKbd = null;
    dtPtN = null;
    updateDtBadge();
    $("#dt-kbd-stat").textContent = "映射装载中…";
    $("#dt-title").textContent = "曲目详情 · 装载中…";
    clearDtSlots();
    const pl = $("#pt-list");
    pl.innerHTML = "";
    delete pl.dataset.sig;
    $("#pt-form").hidden = true;
    $("#pt-none").hidden = true;   // 数据在途：空态/表单都不显，防误交互
    $("#pt-mmc").hidden = true;
    $("#pt-on").disabled = true;   // 数据未到不可拨（防回弹诱发双击）
    markPlSel();
    refreshPoints();
    refreshKbdDetail();
  } else {
    markPlSel();
    if (ptSelPending !== null) {   // 同曲换点：进编辑
      dtLoadingSince = 0;          // 新点映射首次装载：快速自拉重新起步
      refreshPoints();
    }
  }
  // 播完行为卡随选中装载：即时读现缓存 + 拉最新（编辑中的未保存改动
  // 由 endBehDirty 拦下回填，防静默重置）
  endBehDirty = false;
  refreshEndBeh();
  refreshPlaylist().then(() => { if (!endBehDirty) refreshEndBeh(); });
  // 窄窗（页签可见）选中后切到详情列，给可见反馈
  if (getComputedStyle($("#sl-tabs")).display !== "none")
    $('#sl-tabs [data-col="dt"]').click();
}
$("#sl-search").addEventListener("input", e => {
  slQ = e.target.value.trim().toLowerCase();
  drawLib();
  drawPl();
});
$("#pl-more").addEventListener("click", ev => {
  popover(ev.currentTarget, (box, close) => {
    menuItem(box, "导出歌单文件…", "", async () => {
      close();
      const j = await post("/plexport", {});
      if (j.canceled) return;               // 用户关掉对话框：静默
      if (j.error && j._st === 200) { toast(j.error, "err"); return; }
      if (j.ok) toast(`已导出 ${j.count} 首`);
    });
    menuItem(box, "导入歌单文件…", "", async b => {
      const run = async () => {
        close();
        const j = await post("/plimport", {});
        // 非 2xx（400/403/504）的 error 已由 post() toast，这里只补
        // 200 载荷里的业务 error（_st 标记区分）；网络异常时 post 返回
        // {ok:false} 无 error/canceled——!j.ok 挡住假成功 toast
        if (j.error && j._st === 200) { toast(j.error, "err"); return; }
        if (j.canceled || !j.ok) return;
        toast(`已导入 ${j.loaded} 首` +
              (j.skipped?.length
                  ? `，跳过失效条目 ${j.skipped.length} 个：` +
                    j.skipped.slice(0, 3).join("、") +
                    (j.skipped.length > 3 ? ` 等 ${j.skipped.length} 个` : "")
                  : ""), j.skipped?.length ? "err" : "");
        refreshPlaylist();
      };
      // 空播放列表直接执行：没有可被覆盖的内容，二次确认徒增一步。
      // 免确认以一次新鲜拉取为准——plCache 可能是他端（桌面 GUI/另一
      // 客户端）填充前的陈旧空表且刷新失败不写缓存，盲信旧值会静默
      // 覆盖真歌单（审计 P1）；拉取失败/被取代按非空处理走确认（
      // 安全方向误伤）
      const fresh = await refreshPlaylist();
      if (fresh && !(plCache?.pl || []).length) { run(); return; }
      armConfirm(b, run, plCache
          ? `将覆盖当前 ${(plCache.pl || []).length} 首？`
          : "播放列表状态未知，确认覆盖？");
    });
    menuItem(box, "清空播放列表", "danger", b =>
        armConfirm(b, () => { plcmd2("clear", ""); close(); }, "确认清空？"));
  });
});
// 落地判定三态：true=本次落地（plCache 已更新）；false=fetch 失败/
// 非 2xx（真断网）；null=被更高 seq 的在途调用取代（它落地时会更新
// plCache——不是断网，调用方不得按失败处理谎报）
async function refreshPlaylist() {
  try {
    const seq = refreshPlaylist.seq = (refreshPlaylist.seq || 0) + 1;
    const r = await fetch("/playlist");
    if (!r.ok) return false;
    const d = await r.json();
    if (seq !== refreshPlaylist.seq) return null;  // 旧响应不覆盖新请求
    plCache = d;
    stCur = d.cur;
    drawLib();
    drawPl();
    // 弹层锚点被差量重建拿掉（他端改列表）：菜单悬空坐标即刻收口
    if (popEl && popAnchor && !popAnchor.isConnected) closePop();
    // moveStuck 放门下沉到落地处：任何调用方（轮询/nav/plcmd2）落地
    // 即恢复排序能力，不再多等下一拍
    if (moveStuck) { moveStuck = false; movePend = false; }
    return true;
  } catch { return false; /* 瞬断：调用方（movePl 门）据此重试 */ }
}
async function plcmd2(op, key, payload) {
  const j = await post("/plcmd", {op, key, payload: payload || {}});
  if (j.ok && op === "add") toast("已加入播放列表");
  if (j.ok && op === "setdur") toast("时长已写入");
  if (j.ok && op === "redict") toast("重新识别中…");
  await refreshPlaylist();
  return j;
}

// ================= 定位点页 =================
let ptProj = null, ptData = null, ptSel = null, ptCap = null;
// 槽位编辑目标 key：选中定位点=该点（pt:宿主#id，读/录/存/测同源），
// 否则=宿主工程级；ptSel 悬空（点被删）自动回落宿主
function editKey() {
  if (ptSel !== null && ptProj === plSel) {
    const dd = ptData && ptData[ptProj];   // 选中瞬间点数据未到：回落宿主
    if (dd && dd.points.some(p => p.id === ptSel))
      return "pt:" + plSel + "#" + ptSel;
  }
  return plSel;
}
const parseTC = (t, isEnd) => {
  const raw = String(t || "").trim().replace(/：/g, ":");
  if (!raw || !/^(\d+)(\.\d+)?(:\d{1,2}(\.\d+)?)?(:\d{1,2}(\.\d+)?)?$/.test(raw))
    return null;
  const p = raw.split(":").map(Number);
  // 秒/分上界只比整数部分：59.902（Cubase 每分钟最后一秒）是合法输入
  if (p.length > 1 && Math.floor(p[1]) > 59) return null;
  if (p.length > 2 && Math.floor(p[2]) > 59) return null;
  while (p.length < 3) p.unshift(0);
  const s = p[0] * 3600 + p[1] * 60 + p[2];
  // Cubase 粘贴格式（h:mm:ss.mmm）整取秒；进入点向下取整、结束点向上取整
  // （用户口径：不必精确到毫秒，进点不迟于源、出点不早于源）
  return isEnd ? Math.ceil(s) : Math.floor(s);
};
const fmtTC = s => {
  s = Math.max(0, Math.round(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  return h ? h + ":" + String(m).padStart(2, "0") + ":" +
             String(x).padStart(2, "0")
           : m + ":" + String(x).padStart(2, "0");
};
// 时码即时校验：红框+原因文案，保存随校验禁用（根治静默失败）；
// <3 秒段软提示（黄色）不禁保存（停止重试窗可能吃掉自动推进）
function validatePt() {
  if (ptSel === null) return false;
  const s = parseTC($("#pt-s").value, false), e = parseTC($("#pt-e").value, true);
  let msg = "";
  if (s === null) msg = "开始时码应为 分:秒 / 时:分:秒 或 秒数，如 3:33 或 0:25:23.9";
  else if (e === null) msg = "结束时码应为 分:秒 / 时:分:秒 或 秒数，如 4:05 或 0:25:23.9";
  else if (e === 0) msg = "结束点未定，工程末尾未知：请补填后保存";
  else if (e <= s) msg = "结束必须晚于开始";
  $("#pt-s").classList.toggle("invalid", s === null);
  $("#pt-e").classList.toggle("invalid", e === null || (s !== null && e <= s));
  $("#pt-save").disabled = !!msg;
  $("#pt-save").title = msg;
  const hint = $("#pt-hint");
  if (msg) {
    hint.textContent = msg;
    hint.className = "field-err";
  } else if (s !== null && e - s < 3) {
    hint.textContent = "段长不足 3 秒：停止重试窗可能吃掉自动推进";
    hint.className = "field-err warn-txt";
  } else {
    hint.textContent = "";
    hint.className = "field-err";   // 清空时重置类，防 warn 残留
  }
  return !msg;
}
["pt-s", "pt-e"].forEach(id =>
    $("#" + id).addEventListener("input", validatePt));

async function refreshPoints() {
  try {
    const seq = refreshPoints.seq = (refreshPoints.seq || 0) + 1;
    const r = await fetch("/points");
    if (!r.ok) return;
    const d = await r.json();
    if (seq !== refreshPoints.seq) return;     // 旧响应不覆盖新请求
    ptData = d.projects;
    ptCap = {cubase: d.cubase !== false, mmcReady: d.mmcReady !== false};
    // 能力位：非 Cubase 底座禁用开关；MMC 未就绪常驻提示（定位不可用）
    const on = $("#pt-on");
    on.disabled = !ptCap.cubase;
    on.title = ptCap.cubase
        ? "启用后该工程条目展开为定位点播放" : "定位点仅 Cubase 支持";
    $("#pt-mmc").hidden = ptCap.mmcReady || !ptCap.cubase;
    // 详情面板跟随选中曲（未选=引导空态）；定位点数据缺席按空表渲染
    const hasSel = !!plSel;
    $("#dt-none").hidden = hasSel;
    $("#dt-body").hidden = !hasSel;
    if (!hasSel) return;
    ptProj = plSel;
    const dd = ptData[ptProj] || {enabled: false, points: []};
    if (!ptOnPending) setTgl($("#pt-on"), dd.enabled);
    if (ptSelPending !== null) {   // 点行点击：选中该点并填编辑表单
      const pp = dd.points.find(x => x.id === ptSelPending);
      ptSelPending = null;
      if (pp) {
        ptSel = pp.id;
        $("#pt-name").value = pp.name;
        $("#pt-s").value = fmtTC(pp.start);
        $("#pt-e").value = fmtTC(pp.end);
        refreshKbdDetail();   // 编辑目标换点：映射面板随点重载
      }
    }
    const song = plCache && (plCache.lib.find(x => x.key === plSel)
                              || (plCache.pl || []).find(x => x.key === plSel));
    const selP = ptSel !== null ? dd.points.find(x => x.id === ptSel) : null;
    // 标题同播放列表/NOW 口径：选中点行=「歌 · 点名」（display_name 同源
    // ——/points 的 name 是裸工程名，点名单独拼），未选点=裸工程名
    $("#dt-title").textContent = "曲目详情 · "
        + ((song ? song.name.split(" · ")[0] : "")
           || (ptData[plSel] || {}).name || plSel)
        + (selP ? " · " + selP.name : "");
    marquee($("#dt-title"));
    dtPtN = dd.points.length;
    updateDtBadge();
    // 主列表（差量：签名不变不动 DOM）
    const el = $("#pt-list");
    const lsig = ptProj + ":" + dd.points.map(
        p => p.id + p.name + p.start + p.end).join("|") + ":" + ptSel;
    if (el.dataset.sig !== lsig) {
      const keep = kbdKeep(el, "id");
      el.dataset.sig = lsig;
      el.innerHTML = "";
      dd.points.forEach(p => {
        const div = document.createElement("div");
        div.className = "row" + (ptSel === p.id ? " cur" : "");
        div.dataset.id = p.id;
        const nm = document.createElement("span");
        nm.className = "nm";
        nm.textContent = p.name;
        const dur = document.createElement("span");
        dur.className = "dur";
        dur.textContent = fmtTC(p.start) + " → " + fmtTC(p.end)
            + " · 段长 " + fmtTC(p.end - p.start);
        div.append(nm, dur);
        const pick = () => selectPt(p.id);
        div.addEventListener("click", pick);
        kbdRow(div, pick, d => ptcmd("move", {id: p.id, step: d}));
        el.appendChild(div);
      });
      if (!dd.points.length)
        el.innerHTML = "<div class='empty-state sm'>尚无定位点，"
            + "点「添加」以当前时码新建</div>";
      if (keep) keep();
    }
    // 编辑卡
    const has = ptSel !== null && dd.points.some(p => p.id === ptSel);
    $("#pt-none").hidden = has || !dd.points.length;
    $("#pt-form").hidden = !has;
    if (has) {
      const gi = ptGotoIndex();
      const g = $("#pt-goto");
      g.disabled = gi === null;
      g.title = gi === null
          ? "该定位点未启用或不在播放列表，启用后自动加入" : "";
      drawTimeline(dd.points);
      validatePt();
    }
  } catch { /* 瞬断 */ }
}
function selectPt(id) {
  ptSel = id;
  selRowKey = ptProj ? "pt:" + ptProj + "#" + id : null;
  markPlSel();               // 左侧蓝框随选中点移动（与左点入同一条键空间）
  refreshKbdDetail();        // 编辑目标换点：映射面板随点重载
  const dd = ptData[ptProj];
  const p = dd && dd.points.find(x => x.id === id);
  if (p) {
    $("#pt-name").value = p.name;
    $("#pt-s").value = fmtTC(p.start);
    $("#pt-e").value = fmtTC(p.end);
  }
  refreshPoints();
}
function ptGotoIndex() {
  if (!plCache || ptSel === null || !ptProj) return null;
  const key = "pt:" + ptProj + "#" + ptSel;
  const i = plCache.pl.findIndex(x => x.key === key);
  return i >= 0 ? i : null;
}
function drawTimeline(points) {
  const tl = $("#pt-tl");
  if (!points.length) {
    tl.hidden = true;
    $("#pt-tl-max").textContent = "—";
    return;
  }
  const max = Math.max(1, ...points.map(p => p.end));
  const sig = points.map(p => p.id + ":" + p.start + ":" + p.end).join("|");
  if (tl.dataset.sig === sig) return;
  tl.dataset.sig = sig;
  tl.hidden = false;
  tl.innerHTML = "";
  points.forEach(p => {
    const s = document.createElement("i");
    s.className = "seg";
    s.style.left = (p.start / max * 100) + "%";
    s.style.width = (Math.max(1, (p.end - p.start) / max * 100)) + "%";
    s.title = p.name + " " + fmtTC(p.start) + "-" + fmtTC(p.end);
    tl.appendChild(s);
  });
  $("#pt-tl-max").textContent = fmtTC(max);
}
async function ptcmd(op, payload) {
  const j = await post("/ptcmd", {op, key: ptProj, payload: payload || {}});
  if (j.ok && op !== "move") toast("定位点已更新");
  await refreshPlaylist();   // 先列表后定位点：跳到这点按钮即时就位
  refreshPoints();
  // 删点/停用会作废当前编辑目标（editKey 回落宿主）：映射面板随落
  if (op === "del" || op === "toggle") refreshKbdDetail();
  // 启停/删点重构该歌行键空间（裸↔pt）：选中键随家族重映射，行为卡与
  // 蓝框跟着落位——不重映射则卡片停在已消亡键上，保存必被后端驳回
  if (j.ok && (op === "toggle" || op === "del")) {
    const base = songBaseOf(selRowKey);
    if (base === ptProj) {
      const rows = (plCache && plCache.pl) || [];
      const row = rows.find(r => songBaseOf(r.key) === base);
      selRowKey = row ? row.key : null;
      markPlSel();
      refreshEndBeh();
    }
  }
  return j;
}
let ptOnPending = false;    // 启用钮在途：轮询回写跳过（防视觉回弹诱发双击）
$("#pt-on").addEventListener("click", async () => {
  const btn = $("#pt-on");
  if (btn.disabled || ptOnPending) return;
  const on = btn.classList.contains("on");
  setTgl(btn, !on);
  ptOnPending = true;
  await ptcmd("toggle", {on: !on});
  ptOnPending = false;
});
// add 后自动选中末点（新点追加在表尾）；在途禁用防 504 误重试双加点
// （超时后任务仍在主线程排队执行——连点两次=两个重复定位点，红队 P1）
$("#pt-add").addEventListener("click", async () => {
  if (!ptProj) return;                    // 未选曲：详情为空态不可加
  const btn = $("#pt-add");
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    const j = await post("/ptcmd", {op: "add", key: ptProj, payload: {}});
    if (!j.ok) return;
    await refreshPoints();
    const dd = ptData[ptProj];
    const last = dd && dd.points[dd.points.length - 1];
    if (last) {
      selectPt(last.id);
      if (!last.end) {    // 工程末尾未知：黄字提醒补填（同旧窗）
        $("#pt-hint").textContent = "结束点未定，工程末尾未知：请补填后保存";
        $("#pt-hint").className = "field-err warn-txt";
      }
    }
    toast("定位点已更新");
  } finally {
    btn.disabled = false;
  }
});
$("#pt-del").addEventListener("click", ev => {
  if (ptSel !== null) {
    // 武装时刻捕获 id：3s 窗口内改选另一个点再确认，删的必须是当初
    // 武装的那个（时序红队 P2：闭包读活动 ptSel 删错点）
    const id = ptSel;
    armConfirm(ev.currentTarget, () => ptcmd("del", {id}),
               "确认删除？");
  }
});
$("#pt-save").addEventListener("click", async () => {
  if (!$("#pt-name").value.trim()) {
    $("#pt-hint").textContent = "名称不能为空";
    $("#pt-hint").className = "field-err";
    return;
  }
  if (!validatePt()) return;
  const s = parseTC($("#pt-s").value, false),
        e = parseTC($("#pt-e").value, true), sel0 = ptSel;
  const j = await ptcmd("edit", {id: ptSel, name: $("#pt-name").value,
                                 start: s, end: e});
  if (j.ok && ptSel === sel0) {  // 保存成功才回显规范格式（自动更正冒号/格式）
    $("#pt-s").value = fmtTC(s);
    $("#pt-e").value = fmtTC(e);
    validatePt();
  }
});
$("#pt-goto").addEventListener("click", () => {
  const i = ptGotoIndex();
  if (i !== null) {
    switchTo(i, $("#pt-goto"), false,
        "pt:" + ptProj + "#" + ptSel);
    if (!$("#pt-goto").dataset.armed)
      toast("定位到《" + $("#pt-name").value + "》");
  }
});
$("#pt-up").addEventListener("click", () =>
    ptSel !== null && ptcmd("move", {id: ptSel, step: -1}));
$("#pt-down").addEventListener("click", () =>
    ptSel !== null && ptcmd("move", {id: ptSel, step: 1}));

// ============ 运行日志卡（主控台页内，增量 append + 工具条） ============
let logLast = null;
function logLine(l) {
  const div = document.createElement("div");
  // 级别来自后端产生端定级（/log lv 字段，setlist_gui._log_lv 唯一来源）
  const lv = l.lv || "";
  div.className = "ln" + (lv ? " " + lv : "");
  const t = document.createElement("span");
  t.className = "t";
  t.textContent = new Date(l.t * 1000).toTimeString().slice(0, 8);
  const g = document.createElement("span");
  g.className = "lv";
  g.textContent = lv === "err" ? "错误" : lv === "warn" ? "警告" : "信息";
  const m = document.createElement("span");
  m.className = "m";
  m.textContent = l.msg;
  div.append(t, g, m);
  return div;
}
async function refreshLog() {
  if (!pageOn("console")) return;
  try {
    const r = await fetch("/log");
    if (!r.ok) return;
    const d = await r.json();
    const lines = d.lines || [];
    const el = $("#log");
    const auto = $("#lg-auto").classList.contains("on");
    const stick = auto && (logLast === null
        || el.scrollTop + el.clientHeight >= el.scrollHeight - 40);
    const first = lines.length ? lines[0].t + "|" + lines[0].msg : "";
    if (logLast && first === logLast.first
        && lines.length >= logLast.count) {
      for (let i = logLast.count; i < lines.length; i++)
        el.appendChild(logLine(lines[i]));
    } else {
      el.innerHTML = "";                 // 首刷 / 环形缓冲回绕：全量重建
      lines.forEach(l => el.appendChild(logLine(l)));
    }
    logLast = {count: lines.length, first};
    if (stick) el.scrollTop = el.scrollHeight;
  } catch { /* 瞬断 */ }
}
$("#lg-filter").addEventListener("change", e => {
  const el = $("#log");
  el.classList.toggle("hide-ok", e.target.value === "err");
  el.classList.toggle("hide-info", e.target.value === "warn");
});
$("#lg-auto").addEventListener("click", () => {
  const btn = $("#lg-auto");
  setTgl(btn, !btn.classList.contains("on"));
});
$("#lg-clear").addEventListener("click", ev => {
  armConfirm(ev.currentTarget, async () => {
    $("#log").innerHTML = "";
    // 以服务器现值建增量水位（红队 P1-4：确认前轮询会把清空打回）：
    // 清空后只追加确认时刻之后的新行
    try {
      const r = await fetch("/log");
      if (r.ok) {
        const lines = (await r.json()).lines || [];
        logLast = {count: lines.length,
                   first: lines.length
                       ? lines[0].t + "|" + lines[0].msg : ""};
      } else logLast = {count: 0, first: ""};
    } catch { logLast = {count: 0, first: ""}; }
    toast("日志已清空：仅本页视图，环形缓冲不受影响");
  }, "确认清空？");
});
$("#lg-copy").addEventListener("click", () => {
  // 复制所见：级别过滤是 CSS 隐藏（offsetParent null），剪贴板同步排除
  const txt = $$("#log .ln").filter(l => l.offsetParent)
      .map(l => l.textContent).join("\n");
  copyText(txt, "日志已复制");
});
function copyText(txt, msg) {
  if (navigator.clipboard && navigator.clipboard.writeText)
    navigator.clipboard.writeText(txt)
        .then(() => toast(msg), () => fallbackCopy(txt, msg));
  else fallbackCopy(txt, msg);
}
function fallbackCopy(txt, msg) {
  const ta = document.createElement("textarea");
  ta.value = txt;
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
    toast(msg);
  } catch {
    toast("复制失败", "err");
  }
  ta.remove();
}

// ================= 四页表单（控制/乐器/视频/设置）=================
const $v = id => $(id).value;

// ---- 踩钉（六项绑定表 + 学习/清除 + 设备枚举 + 页面静音）----
const PD_ACTIONS = [["pause", "暂停/继续"], ["play", "开始"],
                    ["rewind", "回零"], ["panic", "全停"],
                    ["prev", "上一首"], ["next", "下一首"]];
const HID_NAMES = {0x08: "退格", 0x0D: "回车", 0x20: "空格",
                   0x21: "上翻页", 0x22: "下翻页", 0x23: "End", 0x24: "Home",
                   0x25: "左", 0x26: "上", 0x27: "右", 0x28: "下",
                   0x2E: "Delete", 0xAD: "静音", 0xAE: "音量−",
                   0xAF: "音量＋", 0xB0: "下一曲", 0xB1: "上一曲",
                   0xB2: "停止", 0xB3: "播放/暂停"};
const hidName = vk => vk >= 0x70 && vk <= 0x87 ? "F" + (vk - 0x6F)
    : (vk >= 0x30 && vk <= 0x39) || (vk >= 0x41 && vk <= 0x5A)
      ? String.fromCharCode(vk)
    : HID_NAMES[vk] || "VK 0x" + vk.toString(16).toUpperCase()
        .padStart(2, "0");
const pdActionName = a => (PD_ACTIONS.find(x => x[0] === a) || [ "", a ])[1];
let pdData = null, pdFormInit = false, learnAction = null, learnTimer = null;

function pedalMute(on) {
  fetch("/pedal/mute", {method: "POST",
                        headers: {"Content-Type": "application/json"},
                        body: JSON.stringify({on})}).catch(() => {});
}

async function refreshPedalDevices() {
  try {
    const r0 = await fetch("/pedal/devices");
    if (!r0.ok) return;
    const d = await r0.json();
    const sel = $("#pd-dev");
    const cur = pdData ? pdData.deviceHint : "";
    sel.innerHTML = "";
    const none = document.createElement("option");
    none.value = "";
    none.textContent = "不区分来源，仅 MIDI 踩钉";
    sel.appendChild(none);
    let hit = !cur;
    (d.devices || []).forEach(dev => {
      const o = document.createElement("option");
      o.value = dev[0];
      o.textContent = dev[1];
      if (dev[0] === cur) { o.selected = true; hit = true; }
      sel.appendChild(o);
    });
    if (cur && !hit) {            // 幽灵项：已选设备当前不在场
      const o = document.createElement("option");
      o.value = cur;
      o.textContent = cur + " · 离线";
      o.selected = true;
      sel.appendChild(o);
    }
  } catch { /* 瞬断 */ }
}

function bindText(d, action) {
  const g = {single: "", double: " · 双踩",
             long: " · 长踩"}[d.gestures[action] || "single"];
  const parts = [];
  if (d.binds[action] !== undefined)
    parts.push("CC " + d.binds[action] + g);
  if (d.hid[action] !== undefined)
    parts.push("按键 " + hidName(d.hid[action]) + g);
  return parts.join("＋") || "未设置";
}

function drawBinds(d) {
  const el = $("#pd-binds");
  const sig = JSON.stringify([d.binds, d.hid, d.gestures, learnAction]);
  if (el.dataset.sig === sig) return;
  el.dataset.sig = sig;
  const keep = kbdKeep(el, "action");
  el.innerHTML = "";
  PD_ACTIONS.forEach(([a, name]) => {
    const row = document.createElement("div");
    row.className = "bind-row" + (a === learnAction ? " learning" : "");
    row.dataset.action = a;
    const nm = document.createElement("span");
    nm.className = "b-name";
    nm.textContent = name;
    const bd = document.createElement("span");
    bd.className = "b-bind" + (bindText(d, a) !== "未设置" ? " has" : "");
    bd.textContent = a === learnAction ? "学习中" : bindText(d, a);
    // 清除钮与音色映射卡 ✕ 同时机同形态：有绑定才出现，学习中被学习
    // 会话接管不显（后端学习完成会迁移改绑+落盘，清除会被静默还原）
    const bound = d.binds[a] !== undefined || d.hid[a] !== undefined;
    if (bound && a !== learnAction) {
      const clr = document.createElement("button");
      clr.className = "btn ghost xs s-clear";
      clr.textContent = "✕";
      clr.title = "清除该绑定";
      clr.addEventListener("click", ev => {
        ev.stopPropagation();
        clearBind(a);
      });
      row.append(nm, bd, clr);
    } else {
      row.append(nm, bd);
    }
    // 点行=开始学习，再点=取消（音色映射卡片「点卡开录、再点保存」同构）
    const go = () => {
      if (a === learnAction) learnCancel();
      else startLearn(a);
    };
    row.addEventListener("click", go);
    kbdRow(row, go, null, true);
    el.appendChild(row);
  });
  // 重建后焦点回同 action 行（学习开始/结束签名变=整列重建不丢焦）
  if (keep) keep();
}

async function refreshPedal(force) {
  try {
    const r0 = await fetch("/pedal");
    if (!r0.ok) return;                   // 504 错误体不当数据（P1-2）
    const d = await r0.json();
    pdData = d;
    const c = $("#pedal-conn");
    // 状态序：无绑定 / 已静音（本页打开期 mute 会主动让出 MIDI 口，
    // 须先于「口未连」警示判定，否则静音期恒误报故障）/ 通道异常 / 已连接
    let txt = "", cls = "";
    if (!Object.keys(d.binds || {}).length
        && !Object.keys(d.hid || {}).length) {
      txt = "无绑定"; cls = "";
    } else if (d.muted) {
      txt = "已静音 · 关本页恢复";
    } else if (d.hid && Object.keys(d.hid).length && !d.deviceOnline
               && !d.deviceHint) {
      txt = "未选设备"; cls = "warn";
    } else if (d.hint && !d.connected && !d.hidActive) {
      txt = "口未连"; cls = "warn";
    } else {
      txt = "已连接"; cls = "ok";
    }
    c.textContent = txt;
    c.className = "stat-big " + cls;
    setKv("pedal-kv-midi", d.connected ? "已连" : "未连", d.connected);
    setKv("pedal-kv-dev", d.deviceOnline ? "在线" : "离线",
          d.deviceOnline);
    setKv("pedal-kv-hid", d.hidActive ? "运行" : "停止", d.hidActive);
    // 表单字段只在首拉/保存后回填：1.5s 轮询无条件回写会打穿正在编辑的
    // 双踩窗/开关（改一半被洗掉、开关视觉回弹）；即改即生效控件在
    // 各自点击后置 force 刷新基线
    if (force || !pdFormInit) {
      $("#pd-win").value = d.doubleWindow || 0.35;
      $("#pd-long").value = d.longPress || 0.45;
      $("#pd-intercept").checked = !!d.intercept;
      setTgl($("#pd-remote"), !!d.remoteEnabled);
      pdFormInit = true;
    }
    // MIDI 踩钉口是学习 CC 时自动记录的内部端口名：只读展示，不可手填
    const mp = $("#pd-midiport");
    mp.hidden = !d.hint;    // 无 MIDI 口记录不占位：HID 踩钉用户用不上
    mp.textContent = d.hint ? "MIDI 踩钉口：" + d.hint + " · 学习时自动记录"
                            : "";
    drawBinds(d);
    if (!$("#pd-dev").options.length) refreshPedalDevices();
  } catch { /* 瞬断 */ }
}

// 即改即生效：每控件单发自己的键，后端在场检测不动其余配置；
// 失败必须回读基线（表单保护会挡住轮询回写，勾选态会停在错误值）
async function pedalApply(payload, msg) {
  const r = await post("/pedalset", payload);
  if (r.ok && msg) toast(msg);
  refreshPedal(true);
}
$("#pd-dev").addEventListener("change", () =>
    pedalApply({deviceHint: $v("#pd-dev")}, "输入设备已应用"));
let pdRemotePending = false;   // 在途门：连点只发一包（对齐 pt-on 防线）
$("#pd-remote").addEventListener("click", async () => {
  if (pdRemotePending) return;
  const btn = $("#pd-remote");
  const on = btn.classList.contains("on");
  setTgl(btn, !on);            // 乐观置位，失败由 refreshPedal(true) 回读回弹
  pdRemotePending = true;
  await pedalApply({remoteEnabled: !on},
                   on ? "已停用平板转发踩钉" : "已允许平板转发踩钉");
  pdRemotePending = false;
});
$("#pd-intercept").addEventListener("change", e =>
    pedalApply({intercept: e.target.checked}, "拦截硬件原键已应用"));
$("#pd-win").addEventListener("change", () => {
  const v = parseFloat($v("#pd-win"));
  if (isNaN(v)) {          // 脏输入回滚为当前生效值（后端夹取 0.12-1.0）
    toast("双踩窗须为数字，单位秒", "err");
    refreshPedal(true);
    return;
  }
  pedalApply({doubleWindow: v}, "双踩窗已应用");
});
$("#pd-long").addEventListener("change", () => {
  const v = parseFloat($v("#pd-long"));
  if (isNaN(v)) {          // 脏输入回滚为当前生效值（后端夹取 0.15-2.0）
    toast("长踩阈值须为数字，单位秒", "err");
    refreshPedal(true);
    return;
  }
  pedalApply({longPress: v}, "长踩阈值已应用");
});

async function startLearn(action) {
  // 乐观进入学习态：后端 Learner 构造在后台线程逐口开 MIDI（被占用的
  // 口实测卡数秒）——先红框+「学习中」给即时反馈，轮询切「启动输入口…
  // →剩 X 秒」反映真实就绪；启动失败经轮询 error 回弹（时序红队：
  // 点击后无任何动效=用户以为没点上）
  if (learnAction === null) {
    learnAction = action;
    drawBinds(pdData || {binds: {}, hid: {}, gestures: {}});
  }
  const j = await post("/pedal/learn", {action});
  if (!j.ok) {
    if (learnAction === action) {
      learnAction = null;
      drawBinds(pdData || {binds: {}, hid: {}, gestures: {}});
    }
    return;
  }
  // 未选设备时键盘踩钉抓不到（raw 归属门）——学习前提醒，别让人白等 8 秒
  if (pdData && !pdData.deviceHint
      && Object.keys(pdData.hid || {}).length)
    toast("未选输入设备：踏板按键不会被学习抓取，只等 MIDI CC", "err");
  pollLearn();
}
// 取消学习：再点学习中的行 / 离开踩钉页时收口（后端关学习器并回灌桥配置）
function learnCancel() {
  if (learnAction === null) return;
  learnAction = null;
  clearTimeout(learnTimer);
  fetch("/pedal/learn", {method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({cancel: true})}).catch(() => {});
  drawBinds(pdData || {binds: {}, hid: {}, gestures: {}});
}
function pollLearn() {
  clearTimeout(learnTimer);
  learnTimer = setTimeout(async () => {
    if (learnAction === null) return;
    const bindEl = () => $('.bind-row[data-action="%s"] .b-bind'
                           .replace("%s", learnAction));
    try {
      const r = await fetch("/pedal/learn");
      // 504=主线程忙：不得当「学习结束」消费（后端 Learner 还在跑，
      // 结果会无人认领）。有界重试，放弃时还原行态（红队 P1）
      if (!r.ok) {
        pollLearn.fails = (pollLearn.fails || 0) + 1;
        if (pollLearn.fails > 5) {
          // learnCancel 一并补发后端 cancel（录制放弃补 stop 同理）：
          // 后端 Learner 无自超时，不收口则候选 MIDI 口一直被占
          learnCancel();
          refreshPedal();
          toast("学习状态查询连续失败，请重试学习", "err");
        } else pollLearn();
        return;
      }
      pollLearn.fails = 0;
      const d = await r.json();
      if (d.active) {
        const bd = bindEl();
        // starting=后端还在逐口开 MIDI（被占用的口实测卡数秒）：
        // 此时踏板输入尚未被捕获，「剩 X 秒」出现才是真正可踩
        if (bd) bd.textContent = d.starting
            ? "学习中 · 启动输入口…"
            : "学习中 · 剩 " + Math.ceil(d.remain) + " 秒";
        pollLearn();
      } else if (d.done && d.result) {
        const act = learnAction;
        learnAction = null;
        toast("「" + pdActionName(act) + "」已绑定 " + d.result.label);
        refreshPedal();       // 服务端已迁移+落盘，拉新态重绘
      } else if (d.done && d.error) {
        learnAction = null;
        toast(d.error, "err");
        refreshPedal();
      } else {
        learnAction = null;
        refreshPedal();
      }
    } catch {
      if (learnAction === null) return;      // 网络异常：同样有界重试
      pollLearn.fails = (pollLearn.fails || 0) + 1;
      if (pollLearn.fails > 5) {
        learnAction = null;
        refreshPedal();
        toast("学习状态查询连续失败，请重试学习", "err");
      } else pollLearn();
    }
  }, 300);
}
async function clearBind(action) {
  if (!pdData) return;
  const binds = {...pdData.binds}, hid = {...pdData.hid},
        gestures = {...pdData.gestures};
  if (binds[action] === undefined && hid[action] === undefined) return;
  delete binds[action];
  delete hid[action];
  delete gestures[action];
  // 只发三个绑定表：隐式提交设备/提示名等未保存编辑会把表单之外的
  // 状态一并写死（旧窗 _clear 只动该动作）
  const r = await post("/pedalset", {binds, hid, gestures});
  if (r.ok) toast("已清除「" + pdActionName(action) + "」");
  refreshPedal();
}
$("#pd-reload").addEventListener("click", () => {
  refreshPedal(true);
  refreshPedalDevices();
});

// ---- 键盘自动化（乐器页=全局端口/移调只读；曲目映射在编排页详情面板）----
let kbData = null, kbPortsInit = false;
let recTimer = null;
const NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A",
                    "A#", "B"];
// 与后端 kbd_auto.note_name 同口径：DAW 显示约定 60=C3、72=C4
const noteName = n => NOTE_NAMES[n % 12] + (Math.floor(n / 12) - 2);

// 端口下拉：value=候选序号（保存时映射回 name+dev）。选项层随签名刷新
// （设备上电/掉电即反映，幽灵项自动清除），选中值按「端口名+同名序」
// 成对保留——只记端口名在同名多口（两只同型号无线盒）下会静默吸回第
// 1 口，保存即错绑（结论攻击二轮三条路径实证）；已存配置的回填只在
// force（首拉/刷新/保存后），回落消歧用已存 dev（与 _pick_hit 同语义，
// 不吃 portStatus 3s 快照的陈旧 pos 窗）
function fillPortSel(id, list, hintKey, devHint) {
  const sel = $("#" + id);
  if (!sel) return;   // 插件声明单向口（ports.in/out=false）不建该下拉
  const entries = (kbData.ports || {})[list] || [];
  const names = entries.map(e => e.name);
  const sig = id + ":" + entries.map(e => e.name + "#" + e.dev).join("|")
      + "#" + (hintKey && !names.includes(hintKey) ? hintKey : "");
  if (sel.dataset.sig === sig) return;
  sel.dataset.sig = sig;
  sel.dataset.list = list;
  // 重建前记住选中项身份（端口名+dev 序；value 是序号，重建后失效）
  const keepOpt = sel.selectedIndex >= 0 && sel.options[sel.selectedIndex]
      ? sel.options[sel.selectedIndex] : null;
  const keepName = keepOpt ? (keepOpt.title || "") : "";
  const keepDev = keepOpt ? (keepOpt.dataset.dev || "") : "";
  sel.innerHTML = "";
  entries.forEach((e, i) => {
    const o = document.createElement("option");
    o.value = String(i);
    o.textContent = e.label;
    o.title = e.name;
    o.dataset.dev = String(e.dev);
    sel.appendChild(o);
  });
  if (hintKey && !names.includes(hintKey)) {
    const o = document.createElement("option");   // 幽灵项保名（未上电）
    o.value = "-1";
    // 不加「· 未接入」后缀：label 行右侧的 已接/未接 状态徽同源同义
    // （portStatus.hit 与本幽灵项共用同一份端口枚举），重复展示已删
    o.textContent = hintKey;
    o.title = hintKey + "（未接入）";
    o.dataset.dev = "ghost";
    sel.appendChild(o);
  }
  if (!sel.options.length) {    // 无任何在线口也无已存 hint：给「无」兜底
    const o = document.createElement("option");
    o.value = "";
    o.textContent = "无";
    sel.appendChild(o);
  }
  if (keepName) {
    const opts = Array.from(sel.options);
    let i = opts.findIndex(o => o.title === keepName
                                && o.dataset.dev === keepDev);
    if (i < 0 && keepDev === "ghost")
      i = opts.findIndex(o => o.dataset.dev === "ghost");
    if (i >= 0) {
      sel.value = opts[i].value;
    } else {
      // 手选项已掉线：回落到当前已存配置对应的选项（同名多口按已存
      // dev 消歧），再幽灵项——绝不静默落到第一项=保存时错绑别的口
      let hi = -1;
      if (hintKey) {
        hi = entries.findIndex(e => e.name === hintKey
                                    && e.dev === (devHint || 0));
        if (hi < 0) hi = entries.findIndex(e => e.name === hintKey);
      }
      if (hi >= 0) sel.value = String(hi);
      else {
        const g = opts.find(o => o.dataset.dev === "ghost");
        if (g) sel.value = "-1";
      }
    }
  }
}
function portSelVal(id, hint, pos) {   // 选中当前配置对应的候选
  const sel = $("#" + id);
  if (!sel) return;                    // 单向口插件无该下拉（见 fillPortSel）
  const entries = (kbData.ports || {})[sel.dataset.list] || [];
  if (hint) {
    let i = pos > 1 ? entries.findIndex(e => e.name === hint
                                            && e.dev === pos - 1) : -1;
    if (i < 0) i = entries.findIndex(e => e.name === hint);
    if (i >= 0) { sel.value = String(i); return; }
  }
  sel.value = "-1";
}
// 乐器页全部由 /kbd 的 defs（插件声明）驱动：新增乐器插件零前端改动。
// 端口卡/计数/移调列在 defs 变化时重建（签名守卫），其余每拍只刷状态。
function instDefs() {
  return (kbData && kbData.defs) || [];
}
function instLive(id) {
  return ((kbData && kbData.insts) || {})[id] || {};
}
function instElId(id, side, suf) {
  return "kb-" + id + "-" + side + (suf || "");
}
let kbPortsRebuilt = false;   // defs 变化重建过端口卡：回填选中不许跳过
function buildInstPorts() {
  const box = $("#inst-ports");
  const defs = instDefs();
  const sig = defs.map(d => d.id + ":" + d.name + ":"
      + JSON.stringify(d.ports)).join("|");
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  kbPortsRebuilt = true;
  box.innerHTML = "";
  defs.forEach(def => {
    const card = document.createElement("div");
    card.className = "card";
    const h = document.createElement("h3");
    h.textContent = def.name + " 端口";
    card.appendChild(h);
    [["in", "输入"], ["out", "输出"]].forEach(([side, label]) => {
      if (def.ports && def.ports[side] === false) return;
      const f = document.createElement("div");
      f.className = "field";
      const lab = document.createElement("label");
      lab.htmlFor = instElId(def.id, side);
      lab.textContent = label;
      const st = document.createElement("span");
      st.className = "f-st off";
      st.id = instElId(def.id, side, "-st");
      st.textContent = "未接";
      lab.appendChild(st);
      const sel = document.createElement("select");
      sel.id = instElId(def.id, side);
      f.append(lab, sel);
      card.appendChild(f);
    });
    box.appendChild(card);
  });
}
function buildInstCounts() {
  const box = $("#inst-counts");
  const defs = instDefs();
  const sig = defs.map(d => d.id + ":" + d.name + ":" + d.slots.join("-"))
      .join("|");
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  box.innerHTML = "";
  defs.forEach(def => {
    const sp = document.createElement("span");
    const b = document.createElement("b");
    b.id = "inst-n-" + def.id;
    b.textContent = "0";
    const total = def.slots[1] - def.slots[0] + 1;
    const i = document.createElement("i");
    i.textContent = def.name;
    sp.append(b, document.createTextNode("/" + total), i);
    box.appendChild(sp);
  });
}
function shiftWord(d) {
  return d === -1 ? "降半音" : d === 1 ? "升半音"
      : d === -12 ? "降八度" : d === 12 ? "升八度"
      : (d > 0 ? "+" : "") + d;
}
function buildInstShift() {
  const defs = instDefs().filter(d => d.shift);
  const card = $("#inst-shift-card");
  card.hidden = !defs.length;
  const cols = $("#inst-shift-cols");
  const sig = defs.map(d => d.id + ":" + d.name + ":"
      + JSON.stringify(d.shift)).join("|");
  if (cols.dataset.sig === sig) return;
  cols.dataset.sig = sig;
  cols.innerHTML = "";
  defs.forEach(def => {
    const col = document.createElement("div");
    col.className = "shift-col";
    const head = document.createElement("div");
    head.className = "shift-head";
    const lb = document.createElement("span");
    lb.className = "lbl";
    lb.textContent = def.name;
    const val = document.createElement("span");
    val.className = "shift-val off";
    val.id = "kb-shift-" + def.id;
    val.textContent = "原调";
    const zero = document.createElement("button");
    zero.type = "button";
    zero.className = "btn ghost xs";
    zero.textContent = "归零";
    zero.title = "移调归零；下次定位或播放时按时间线恢复";
    zero.addEventListener("click", () => shiftSend(def.id, 0));
    head.append(lb, val, zero);
    const cc = document.createElement("div");
    cc.className = "shift-cc";
    cc.appendChild(document.createTextNode("控制器 CC" + def.shift.cc + " "));
    const dim = document.createElement("span");
    dim.className = "dim";
    dim.textContent = "· " + def.shift.zero + " = 原调 · 范围 ±"
        + def.shift.limit + " 半音";
    cc.appendChild(dim);
    const grid = document.createElement("div");
    grid.className = "slot-grid vj-grid";
    def.shift.notes.forEach(([note, delta]) => {
      const cell = document.createElement("div");
      cell.className = "slot vj-cell shift-cell";
      cell.setAttribute("role", "button");
      cell.tabIndex = 0;
      cell.title = "向 " + def.name + " 发送一次" + shiftWord(delta);
      const n = document.createElement("span");
      n.className = "s-note";
      n.textContent = noteName(note);
      const p = document.createElement("span");
      p.className = "s-pc";
      p.textContent = shiftWord(delta);
      cell.append(n, p);
      const act = () => shiftSend(def.id, delta);
      cell.addEventListener("click", act);
      kbdRow(cell, act, null, true);
      // ←→=四格间移焦：放行会落到全局快捷键（←→ 在任何页面都切歌）
      cell.addEventListener("keydown", e => {
        if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
        e.preventDefault();
        e.stopPropagation();
        const sibs = [...cell.parentElement.children];
        const t = sibs[sibs.indexOf(cell) + (e.key === "ArrowLeft" ? -1 : 1)];
        if (t) t.focus();
      });
      grid.appendChild(cell);
    });
    col.append(head, cc, grid);
    cols.appendChild(col);
  });
}
function renderKbdPorts(force) {
  buildInstPorts();
  const ps = (kbData && kbData.portStatus) || {};
  const setSt = (id, s) => {
    const el = $("#" + id);
    if (!el) return;
    const on = !!(s && s.hit);
    el.textContent = on
        ? "已接" + (s.total > 1 ? " · 第" + s.pos + "口" : "") : "未接";
    el.className = "f-st " + (on ? "on" : "off");
  };
  instDefs().forEach(def => {
    const live = instLive(def.id);
    const st = ps[def.id] || {};
    fillPortSel(instElId(def.id, "in"), "in", live.in, live.inDev);
    fillPortSel(instElId(def.id, "out"), "out", live.out, live.outDev);
    setSt(instElId(def.id, "in", "-st"), st.in);
    setSt(instElId(def.id, "out", "-st"), st.out);
  });
  if (!force && kbPortsInit && !kbPortsRebuilt) return;
  kbPortsRebuilt = false;   // 回填过：新卡的选中已与已存配置一致
  instDefs().forEach(def => {
    const live = instLive(def.id);
    const st = ps[def.id] || {};
    portSelVal(instElId(def.id, "in"), live.in, (st.in || {}).pos);
    portSelVal(instElId(def.id, "out"), live.out, (st.out || {}).pos);
  });
  kbPortsInit = true;
}
function renderKbdStatus() {
  // 状态卡：当前曲名 + 各琴音色配置计数（有配置才亮）+ 最近切换
  const last = $("#kb-last");
  if (!last) return;
  const song = $("#kb-song");
  const nm = kbData && kbData.editSong && kbData.editSong.name;
  song.textContent = nm || "—";
  song.classList.toggle("dim", !nm);
  marquee(song);
  buildInstCounts();
  instDefs().forEach(def => {
    const b = $("#inst-n-" + def.id);
    if (!b) return;
    const n = instLive(def.id).count | 0;
    b.textContent = n;
    b.parentNode.classList.toggle("has", !!n);
  });
  last.textContent = kbData.lastResult || "—";
  last.classList.toggle("dim", !kbData.lastResult);
  marquee(last);
  buildInstShift();
  renderKbdShift();
}

// 录制（琴上捕获）：点槽卡即开录，再点同卡=停止并保存（直写该曲）；
// 全局同时至多一个录制会话；换曲/换页/关窗一律收口释放输入口。
// start 在途令牌 + 点击时刻 key 快照：慢网络下 start 返回时目标曲可能
// 已被换掉——凭快照即刻撤销会话，绝不让「B 曲名下存 A 曲快照」发生
// （时序红队 P0：跨曲整表覆写）
let recInst = null, recNote = null, recCap = null, recCtx = null,
    recCard = null, recPend = null;
function stopRecord() {
  if (!recInst && !recPend) return;
  if (recInst) post("/kbdrecord", {inst: recInst, stop: true});
  else if (recPend) post("/kbdrecord", {inst: recPend, stop: true});
  recInst = recNote = recCap = null;
  recCtx = null;
  recPend = null;
  clearTimeout(recTimer);
  if (recCard) {
    if (recCard.isConnected) {
      recCard.classList.remove("recording");
      const sub = recCard.querySelector(".s-sub");
      if (sub) sub.textContent = "";
    }
    recCard = null;
  }
}
function pollRecord(inst, onCap) {
  clearTimeout(recTimer);
  recTimer = setTimeout(async () => {
    try {
      const r = await fetch("/kbd/record");
      // 504=主线程忙（如别处开着原生目录框）：错误体不是会话数据，
      // 不得当 inactive 消费（否则后端会话还在、前端已弃管——输入口
      // 泄漏）。有界重试，放弃时补发 stop 排队释放（红队 P1）
      if (!r.ok) {
        pollRecord.fails = (pollRecord.fails || 0) + 1;
        if (pollRecord.fails > 5 && recInst === inst) {
          stopRecord();
          toast("录制状态查询连续失败，已请求停止录制", "err");
        } else if (recInst === inst) pollRecord(inst, onCap);
        return;
      }
      pollRecord.fails = 0;
      const d = await r.json();
      if (d.active && d.inst === inst && recInst === inst) {
        if (d.slot) onCap(d.slot);
        pollRecord(inst, onCap);
      } else if (recInst === inst) {
        // 会话被后端收口（超时/异常）：卡片退出录制态并如实告知
        const card = recCard;
        recInst = recNote = recCap = null; recCtx = null; recCard = null;
        if (card && card.isConnected) {
          card.classList.remove("recording");
          const sub = card.querySelector(".s-sub");
          if (sub) sub.textContent = "录制会话已结束";
        }
      }
    } catch {                                 // 网络异常：同样有界重试
      if (recInst !== inst) return;
      pollRecord.fails = (pollRecord.fails || 0) + 1;
      if (pollRecord.fails > 5) {
        stopRecord();
        toast("录制状态查询连续失败，已请求停止录制", "err");
      } else pollRecord(inst, onCap);
    }
  }, 300);
}

// 音色槽卡片直录：点卡=开录（捕获实时显示在卡上），再点=停止并保存；
// 「测试」「✕清除」与录制同卡并列，无二级弹层。快照（key+槽位字典）
// 定格在开录时刻：保存目标就是开录时选中的那首歌与那份映射
async function cardRecord(div, inst, note) {
  const es = dtKbd && dtKbd.editSong;
  const ready = !!(plSel && es && es.key === editKey() && !es.loading);
  if (recInst === inst && recNote === note) {   // 再点=停止并保存
    const cap = recCap, ctx = recCtx, card = recCard, had = !!recInst;
    recInst = recNote = recCap = null; recCtx = null; recCard = null;
    clearTimeout(recTimer);
    if (card) card.classList.remove("recording");
    post("/kbdrecord", {inst, stop: true});     // 关口释放输入口
    if (!had) return;
    if (!cap) {
      // 捕获可能在途（300ms 轮拍）：停录瞬间补拉一次再判空，避免把
      // 后端已捕获的音色当「没收到」丢弃（红队 P2 停录竞态）
      let lastCap = null;
      try {
        const r = await fetch("/kbd/record");
        if (r.ok) lastCap = ((await r.json()).slot) || null;
      } catch { /* 瞬断按无捕获处理 */ }
      const got = lastCap;
      if (!got) {
        const sub = div.querySelector(".s-sub");
        if (sub) sub.textContent = "没收到音色信息，请检查琴口";
        return;
      }
      const slots = {...ctx.slots, [note]: got};
      post("/slotset", {inst, slots, songKey: ctx.key}).then(j => {
        if (j.ok) toast(noteName(note) + " 已录制："
            + (got.desc || "PC " + got.pc));
        refreshKbdDetail();
      });
      return;
    }
    const slots = {...ctx.slots, [note]: cap};
    post("/slotset", {inst, slots, songKey: ctx.key}).then(j => {
      if (j.ok) toast(noteName(note) + " 已录制："
          + (cap.desc || "PC " + cap.pc));
      refreshKbdDetail();
    });
    return;
  }
  if (!ready) {   // 红队 P0-1：目标不定不录（防串曲整表覆写）
    toast(!es || es.loading ? "该曲映射装载中…稍候再试"
          : "映射不可用，曲目不在素材库", "err");
    return;
  }
  if (recInst) stopRecord();                    // 全局单录制会话
  if (recPend) return;                          // start 在途：不重入
  const key0 = editKey(), es0c = es;
  recPend = inst;
  // 打开输入口可能慢（设备未连/口被占，实测 3s 级）：先给可见反馈，
  // 失败/停止时清掉（节点可能被差量重绘换掉，写前查 isConnected）
  const pendSub = div.querySelector(".s-sub");
  if (pendSub) pendSub.textContent = "正在打开输入口…";
  const clearPend = () => {
    if (pendSub && div.isConnected) pendSub.textContent = "";
  };
  post("/kbdrecord", {inst}).then(j => {
    recPend = null;
    if (!j.ok) { clearPend(); return; }
    if (editKey() !== key0) {                   // 在途窗口换曲/换点：即刻撤销
      post("/kbdrecord", {inst, stop: true});
      clearPend();
      toast("录制已取消：目标曲已变化", "err");
      return;
    }
    recInst = inst;
    recNote = note;
    recCap = null;
    recCard = div;
    const src = (es0c.slots || {})[inst] || {};
    const snap = {};
    Object.keys(src || {}).forEach(k => snap[Number(k)] = {...src[k]});
    recCtx = {key: key0, slots: snap};
    div.classList.add("recording");
    const sub = div.querySelector(".s-sub");
    if (sub) sub.textContent = "录制中：请在琴上选音色…";
    pollRecord(inst, cap => {
      recCap = cap;
      const s2 = recCard && recCard.querySelector(".s-sub");
      if (s2) s2.textContent = "已捕获：" + (cap.desc || "PC " + cap.pc)
          + " · 再点本卡保存";
    });
  });
}
function slotRow(note, slot, inst) {
  const div = document.createElement("div");
  div.className = "slot" + (slot ? "" : " unconfigured");
  div.dataset.inst = inst;
  div.dataset.note = note;
  const n = document.createElement("span");
  n.className = "s-note";
  n.textContent = noteName(note);   // 裸音名：与移调信号/VJ 触发信号统一
  const pc = document.createElement("span");
  pc.className = "s-pc mq";
  pc.textContent = slot ? (slot.desc || "PC " + slot.pc) : "未设置";
  if (slot) pc.title = pc.textContent;   // 长名省略时悬停可见全名
  marquee(pc);
  const sub = document.createElement("span");
  sub.className = "s-sub";
  const ops = document.createElement("span");
  ops.className = "s-ops";
  // 测试/✕ 与功能绑定清除钮同时机：有配置才出现（未配置卡=纯展示）
  if (slot) {
    const test = document.createElement("button");
    test.className = "btn ghost xs s-test";
    test.textContent = "测试";
    test.addEventListener("click", ev => {
      ev.stopPropagation();
      post("/kbdtest", {inst, note, songKey: editKey()}).then(j => {
        if (j.ok) toast("已发送测试：" + noteName(note));
      });
    });
    ops.appendChild(test);
    const clr = document.createElement("button");
    clr.className = "btn ghost xs s-clear";
    clr.textContent = "✕";
    clr.title = "清除该音色映射";
    clr.addEventListener("click", ev => {
      ev.stopPropagation();
      const es = dtKbd && dtKbd.editSong;
      if (!plSel || !es || es.key !== editKey() || es.loading) {
        toast("映射未就绪", "err");
        return;
      }
      const slots = {...(((es.slots || {})[inst]) || {})};
      delete slots[note];
      post("/slotset", {inst, slots, songKey: editKey()}).then(j => {
        if (j.ok) toast(noteName(note) + " 已清除");
        refreshKbdDetail();
      });
    });
    ops.appendChild(clr);
  }
  div.append(n, pc, sub, ops);
  div.title = "点击录制；再点一次停止并保存";
  kbdRow(div, () => cardRecord(div, inst, note), null, true);
  div.addEventListener("click", () => cardRecord(div, inst, note));
  return div;
}
async function refreshKbd(force) {
  try {
    const seq = refreshKbd.seq = (refreshKbd.seq || 0) + 1;
    const r = await fetch("/kbd");
    if (!r.ok) return;                    // 504 错误体不当数据（P1-2）
    const d = await r.json();
    if (seq !== refreshKbd.seq) return;   // 旧响应不覆盖新请求
    kbData = d;
    renderKbdPorts(force);
    renderKbdStatus();
  } catch { /* 瞬断 */ }
}

// ---- 编排页详情面板的音色映射（选中曲的 /kbd?song= 视图）----
let dtKbd = null, dtPtN = null;
function updateDtBadge() {
  const el = $("#dt-n");
  if (!el) return;          // 详情列未在 DOM（防御：响应迟到/宿主壳差异）
  if (!plSel) { el.textContent = "未选中"; return; }
  el.textContent = "定位点 " + (dtPtN === null ? "—" : dtPtN);
}
function buildSlots(el, slots, from, to, inst) {
  const sig = Object.keys(slots || {}).map(k =>
      k + ":" + JSON.stringify(slots[k])).join("|");
  if (el.dataset.sig === sig) return;
  el.dataset.sig = sig;
  const keep = kbdKeep(el, "note");
  el.innerHTML = "";
  for (let n = from; n <= to; n++)
    el.appendChild(slotRow(n, (slots || {})[String(n)], inst));
  // 差量重建后焦点回同卡（他端改同曲槽位=换节点不丢焦）
  if (keep) keep();
  // 差量重建后录制指示重挂：他端改了同曲任一槽位会换节点，红框/副行
  // 会话还在跑却消失（时序红队 P2）
  if (recInst === inst && recNote !== null) {
    const c = Array.from(el.children)
        .find(x => Number(x.dataset.note) === recNote);
    if (c) {
      recCard = c;
      c.classList.add("recording");
      const sub = c.querySelector(".s-sub");
      if (sub && !sub.textContent) sub.textContent = "录制中：请在琴上选音色…";
    }
  }
}
// 编排页详情：乐器栏由 defs 驱动；容器 id 约定 dt-slots-<id>。
// defs 变化时重建标签+网格容器（签名守卫），异常态清空时连签名一并清。
function clearDtSlots() {
  const wrap = $("#dt-inst-wrap");
  if (!wrap) return;
  wrap.innerHTML = "";
  delete wrap.dataset.sig;
}
function buildInstSlotGrids(defs) {
  const wrap = $("#dt-inst-wrap");
  const sig = defs.map(d => d.id + ":" + d.name + ":" + d.slots.join("-"))
      .join("|");
  if (wrap.dataset.sig === sig) return;
  wrap.dataset.sig = sig;
  wrap.innerHTML = "";
  if (!defs.length) {   // 零插件：卡片不留白，给出与插件栏同款空态
    const p = document.createElement("div");
    p.className = "empty-state sm";
    p.textContent = "未装载任何乐器插件";
    wrap.appendChild(p);
    return;
  }
  defs.forEach(def => {
    const lb = document.createElement("div");
    lb.className = "lbl dt-inst";
    lb.textContent = def.name;
    const g = document.createElement("div");
    g.className = "slot-grid";
    g.id = "dt-slots-" + def.id;
    wrap.append(lb, g);
  });
}
// 映射装载中自拉：旧路只靠 1.5s 页轮询兜底（首答 loading 后的收尾
// setTimeout 在提前 return 之后=死代码），用户实测每选一首等 1~2s。
// 90ms 起步快速收口，1.5s 后放慢到 400ms，8s 放弃交给页轮询。
// 放弃置 -1 哨兵：页轮询每拍重进 loading 分支不得重置基准——
// 否则 8s 放弃形同虚设，90ms 自拉永续打向主线程；换曲/换点归零重启。
let dtRetryTimer = 0, dtLoadingSince = 0;
function scheduleDtRetry() {
  clearTimeout(dtRetryTimer);
  if (!pageOn("setlist")) return;
  if (!dtLoadingSince) dtLoadingSince = Date.now();
  const waited = Date.now() - dtLoadingSince;
  if (waited > 8000) { dtLoadingSince = -1; return; }
  dtRetryTimer = setTimeout(() => {
    if (pageOn("setlist")) refreshKbdDetail();
  }, waited < 1500 ? 90 : 400);
}
async function refreshKbdDetail() {
  if (!plSel) {
    dtKbd = null;
    return;
  }
  updateDtBadge();
  try {
    const seq = refreshKbdDetail.seq = (refreshKbdDetail.seq || 0) + 1;
    const r = await fetch("/kbd?song=" + encodeURIComponent(editKey()));
    if (!r.ok) return;                    // 504 错误体不当数据（P1-2）
    const d = await r.json();
    if (seq !== refreshKbdDetail.seq) return;
    // 数据须属于当前编辑目标（选中点=点键）才渲染：导航/换曲瞬间的陈旧
    // 响应不得把别曲映射画到新曲名下（显示层与编辑层同一口径）
    const es0 = d.editSong;
    if (!es0 || es0.key !== editKey()) {
      dtKbd = null;
      $("#dt-kbd-stat").textContent = es0 && es0.loading
          ? "映射装载中…" : "映射不可用，曲目不在素材库";
      // 陈旧响应/异常态不同帧渲染：同步清槽位，防旧曲槽卡残留可点
      //（数据集签名一并清：差量守卫见「签名同」会跳过重建=槽位卡
      // 永久空白，同数据回填也救不回）
      clearDtSlots();
      updateDtBadge();
      if (es0 && es0.loading) scheduleDtRetry();   // 目标已换：拉新键
      return;
    }
    if (es0.loading) {
      // 同曲重装载（保存后缓存命中兜底路）：网格保持现值不清——
      // 清空会让音色映射卡塌陷把 #dt-scroll 滚动钳位回去（用户实测=
      // 每设一个音色滚动条就被重置）。但编辑目标换点（同工程 pt:A#1→
      // pt:A#2）时旧网格属他点：仍须清，防串点残留可点
      if (dtKbd && dtKbd.editSong.key !== es0.key) {
        dtKbd = null;
        clearDtSlots();
      }
      $("#dt-kbd-stat").textContent = "映射装载中…";
      updateDtBadge();
      scheduleDtRetry();
      return;
    }
    dtLoadingSince = 0;
    dtKbd = d;
    const es = es0;
    $("#dt-kbd-stat").textContent = "";   // 正常态不显计数（装载中已提前返回）
    // defs=[] 是有效状态（插件被删光），不得回落到陈旧的本地 kbData；
    // 仅旧宿主缺字段时才用本地清单兜底
    const defs = Array.isArray(d.defs) ? d.defs : instDefs();
    buildInstSlotGrids(defs);
    defs.forEach(def => {
      const g = $("#dt-slots-" + def.id);
      if (!g) return;
      buildSlots(g, (es.slots || {})[def.id], def.slots[0], def.slots[1],
                 def.id);
    });
    updateDtBadge();
  } catch { /* 瞬断 */ }
}

// ---- 详情面板「播完行为」卡（绑定播放列表条目；素材库选中不显示）----
let endBehDirty = false;    // 未保存的下拉改动：轮询回填跳过（防静默重置）
let endBehPrev = "";        // 最近一次生效的选择：队尾驳回时回退到此
function refreshEndBeh() {
  const sel = $("#dt-end-sel");
  if (!sel) return;
  const card = $("#dt-endcard");
  const wrap = $("#dt-end-delay-wrap");
  const row = plCache && selRowKey
      ? (plCache.pl || []).find(r => r.key === selRowKey) : null;
  card.hidden = !(plSelFromPl && row);   // 仅播放列表选中显示
  if (!row) {
    sel.value = "";
    wrap.hidden = true;
    return;
  }
  const v = row.beh || "";
  if (v.startsWith("delay:")) {
    sel.value = "delay";
    $("#dt-end-delay").value = v.slice(6);
    wrap.hidden = false;
  } else {
    sel.value = v || "stop";    // 未设=播完停止（默认）
    if (!sel.value) sel.value = "stop";   // 未知/毒化值回落默认
    $("#dt-end-delay").value = "";
    wrap.hidden = true;
  }
  endBehPrev = sel.value;
}
$("#dt-end-sel").addEventListener("change", () => {
  const sel = $("#dt-end-sel");
  // 队尾条目无下一行可推进：推进行为即时报错驳回（0.17.0 原闸恢复
  // ——逐行语义下末位=列表最后一行）；「播完停止」放行
  const rows = (plCache && plCache.pl) || [];
  const lastRow = rows.length ? rows[rows.length - 1] : null;
  if (lastRow && lastRow.key === selRowKey && sel.value !== "stop") {
    toast("已是播放列表末尾，仅可播完停止", "err");
    sel.value = endBehPrev;
  } else {
    endBehPrev = sel.value;
    endBehDirty = true;
  }
  $("#dt-end-delay-wrap").hidden = sel.value !== "delay";
});
$("#dt-end-save").addEventListener("click", async () => {
  const base = selRowKey;   // 行键（pt 行=完整 pt 键）：后端按键套用
  if (!base || !plSelFromPl) { toast("请先在播放列表中选中曲目", "err"); return; }
  let beh = $("#dt-end-sel").value;
  if (beh === "delay") {
    const raw = $("#dt-end-delay").value.trim();
    if (!raw) { toast("请填写间隔秒", "err"); return; }
    const n = Math.round(Number(raw));
    if (!(n >= 0) || n > 86400) {
      toast("间隔秒须为 0-86400 的整数", "err");
      return;
    }
    beh = "delay:" + n;
  }
  const j = await post("/plcmd", {op: "setend", key: base, payload: {beh}});
  if (j.ok) {
    endBehDirty = false;
    toast("播完行为已保存");
    if (plCache) {              // 本地即时回写：不等 1.5s 轮询（防编辑中回弹）
      (plCache.pl || []).forEach(r => { if (r.key === base) r.beh = beh; });
    }
  } else {
    endBehDirty = false;        // 被驳（如它端已删该条目）：按服务端现值
    toast(j.error || "保存失败", "err");   // 重同步，防下拉残留旧值
  }
  refreshEndBeh();
});
$("#kb-refresh").addEventListener("click", () => refreshKbd(true));

// ---- 移调卡：格子点击=向琴发一步，归零=强制回 0。不做乐观更新——连点或
// 与触发轨并发时以服务端累计值为准，成功即拉 /kbd 回填徽标 ----
function fmtShift(n) {
  if (!n) return "原调";
  if (n % 12 === 0) return (n > 0 ? "+" : "") + n / 12 + " 八度";
  return (n > 0 ? "+" : "") + n + " 半音";
}
function renderKbdShift() {
  instDefs().forEach(def => {
    const el = $("#kb-shift-" + def.id);
    if (!el) return;
    const v = instLive(def.id).shift | 0;
    el.textContent = fmtShift(v);
    el.classList.toggle("off", !v);
  });
}
function shiftSend(inst, delta) {
  return post("/shift", {inst, delta})
      .then(j => { if (j._st === 200) refreshKbd(); });
}
$("#kb-save").addEventListener("click", async () => {
  if (!kbData) {              // /kbd 未装载（启动期 504 等）：裸取会抛
    toast("乐器配置未装载，稍候重试", "err");
    return;
  }
  const pick = (id, hint, dev) => {
    const sel = $("#" + id);
    if (!sel) return {name: hint, dev: dev || 0};   // 单向口插件无该下拉
    const i = Number(sel.value);
    if (sel.value === "-1" || sel.value === "" || isNaN(i))
      // 幽灵项/空值：保名保序号（hint 未配置时为空=停用，不误绑第一口）
      return {name: hint, dev: dev || 0};
    const entries = ((kbData.ports || {})[sel.dataset.list] || []);
    const e = entries[i];
    return e ? {name: e.name, dev: e.dev} : {name: hint, dev: dev || 0};
  };
  const insts = {};
  instDefs().forEach(def => {
    const live = instLive(def.id);
    const i = pick(instElId(def.id, "in"), live.in, live.inDev);
    const o = pick(instElId(def.id, "out"), live.out, live.outDev);
    insts[def.id] = {in: i.name, inDev: i.dev,
                     out: o.name, outDev: o.dev};
  });
  const r = await post("/kbdset", {insts});
  if (r.ok) {
    toast("乐器端口已应用");
    refreshKbd(true);
  }
});

// ---- VJ 联动 ----
let vjMapRows = null, vjMapRoot = null, vjLoaded = false;
function refreshShowVjData() {
  if (vjLoaded) refreshVjMap(vjMapRoot, true);
  else refreshVj();
}
// 演出模式 VJ 手动栏：列库中有实际文件的视频（按槽位序），点击复用强显
// 端点（不改档位）；无可用视频时整栏隐藏。map 未变不重建 DOM（保焦点）。
function renderShowVj(rows) {
  const card = $("#show-vj"), box = $("#show-vj-list");
  if (!card || !box) return;
  const avail = (rows || []).filter(r => !r.blackout && r.hit);
  card.hidden = avail.length === 0;
  const sig = avail.map(r => r.note + "|" + r.file + "|"
      + (r.loop ? "l" : "") + (r.default ? "d" : "")).join(";");
  if (box.dataset.sig === sig) return;
  const keep = kbdKeep(box, "note");
  box.dataset.sig = sig;
  box.innerHTML = "";
  avail.forEach(row => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn sm show-vj-btn"
        + (row.default ? " default" : (row.loop ? " loop" : ""));
    btn.dataset.note = row.note;
    btn.dataset.num = String(row.note - 71);
    const base = String(row.hit || row.file || "").split("/").pop()
        .replace(/\.[^.]+$/, "");
    const m = base.match(/^(\d+)\s*(.*)$/);
    const no = m ? m[1] : String(row.note - 71);
    const nm = m ? m[2] : base;
    btn.title = "点击强显：" + (row.hit || row.file)
        + (row.default ? "（默认档）" : row.loop ? "（循环档）" : "");
    btn.setAttribute("aria-label", "强显：" + (row.hit || row.file)
        + (row.default ? "（默认档）" : row.loop ? "（循环档）" : ""));
    const sNo = document.createElement("span");
    sNo.className = "no";
    sNo.textContent = no;
    btn.appendChild(sNo);
    if (nm) {
      const sNm = document.createElement("span");
      sNm.className = "nm";
      sNm.textContent = nm;
      btn.appendChild(sNm);
    }
    const mode = row.default ? "默认" : (row.loop ? "循环" : "");
    if (mode) {
      const sM = document.createElement("span");
      sM.className = "mode";
      sM.textContent = mode;
      btn.appendChild(sM);
    }
    btn.addEventListener("click", () => forceShowVideo(row));
    box.appendChild(btn);
  });
  if (keep) keep();
  renderShowVjLive();
}
function renderShowVjLive() {
  const box = $("#show-vj-list");
  if (!box || !stState) return;
  const vj = stState.vj || {};
  const cur = ((String(vj.video || "").split("/").pop()
      .match(/^(\d+)/) || [])[1]) || "";
  $$(".show-vj-btn", box).forEach(b => {
    const on = !!cur && b.dataset.num === cur;
    b.classList.toggle("live", on);
    if (on) b.setAttribute("aria-current", "true");
    else b.removeAttribute("aria-current");
  });
}
async function refreshVjMap(root, force) {
  if (!force && root === vjMapRoot && vjMapRows) return;  // 目录没变不重扫
  try {
    const r = await fetch("/vjmap");
    if (!r.ok) return;
    const d = await r.json();
    vjMapRoot = d.videoRoot;
    vjMapRows = d.rows;
    renderShowVj(d.rows);
    $("#vj-libnote").textContent = "支持「N 描述」命名 · 库内 "
        + (d.files || 0) + " 个";
    const box = $("#vjmap");
    const ae = document.activeElement;
    let keepGo = null;          // 焦点在格内强显按钮：重建后回同格按钮
    if (ae && box.contains(ae) && ae.classList.contains("vj-go")) {
      const c = ae.closest(".vj-cell");
      keepGo = c ? c.dataset.note : null;
    }
    const keep = kbdKeep(box, "note");
    box.innerHTML = "";
    if (!vjMapRoot) {
      box.innerHTML = "<div class='empty-state sm vj-empty'>未设置视频目录，"
          + "先在下方「视频联动」里选择</div>";
      return;
    }
    // 移调信号同款卡片语言：键帽音名 + 目标大字 + 状态副行，网格多列；
    // 非熄屏格点击=三态循环切换（播一遍停→循环→默认回落，乐观更新，
    // 失败回滚）；格内「强显」按钮=立即上屏该视频（不改档位）。
    // 预载的入口=C2 修饰键（MIDI 侧，见「预载信号」卡）；
    // 格子只展示预载态（紫描边=隐藏源已装载该视频）
    d.rows.forEach(row => {
      const cell = document.createElement("div");
      const mode = row.default ? "default" : (row.loop ? "loop" : "off");
      cell.className = "slot vj-cell"
          + (row.blackout ? " blackout" : "")
          + (row.hit || row.blackout ? "" : " miss")
          + (!row.blackout && mode !== "off" ? " " + mode : "")
          + (!row.blackout && row.preloaded ? " pre" : "");
      cell.dataset.file = row.file || "";
      if (!row.blackout) {
        cell.dataset.note = row.note;
        cell.setAttribute("role", "button");
        cell.setAttribute("aria-pressed", mode !== "off" ? "true" : "false");
        cell.tabIndex = 0;
        cell.title = (row.hit ? "视频库：" + row.hit
            : "视频库中未找到 " + row.file + "，可按「N 描述」命名放入视频目录")
            + " · 现况" + (mode === "default" ? "默认回落"
                : mode === "loop" ? "循环" : "播一遍停")
            + (row.preloaded ? (row.ready
                ? " · 待提交，首帧就绪（松开 C2 上屏）"
                : " · 待提交，装载中（松开 C2 上屏）") : "")
            + " · 点击切换为" + (mode === "default" ? "播一遍停"
                : mode === "loop" ? "默认回落" : "循环");
        const flip = () => toggleVjLoop(cell, row);
        cell.addEventListener("click", flip);
        kbdRow(cell, flip, null, true);
      } else {
        cell.title = row.name + "：熄灭投影画面";
      }
      const n = document.createElement("span");
      n.className = "s-note";
      n.textContent = row.name;
      const f = document.createElement("span");
      f.className = "s-pc mq";
      f.textContent = row.blackout ? "熄屏" : row.file;
      marquee(f);
      const sub = document.createElement("span");
      sub.className = "s-sub";
      // 底行与强显按钮同排（宽约 40px）：预载态直接给「就绪/装载中」，
      // 完整待提交说明留在卡片 title（紫色描边仍是预载态标记）
      sub.textContent = row.blackout ? "熄灭投影画面"
          : row.preloaded ? (row.ready ? "就绪" : "装载中")
            : (row.hit ? "已就位" : "缺视频");
      const foot = document.createElement("div");
      foot.className = "vj-foot";
      foot.append(sub);
      if (!row.blackout) {
        const go = document.createElement("button");
        go.type = "button";
        go.className = "btn xs vj-go" + (row.hit ? "" : " miss");
        go.textContent = "强显";
        go.setAttribute("aria-label", "强显：" + row.file
            + (row.hit ? "" : "（缺视频）"));
        go.title = row.hit
            ? "立即在 OBS 显示该视频（不改循环/默认档位）"
            : "视频库中找不到 " + row.file + "，无法强显";
        go.addEventListener("click", ev => {
          ev.stopPropagation();     // 只强显，不触发整格三态切换
          forceShowVideo(row);
        });
        foot.append(go);
      }
      cell.append(n, f, foot);
      box.appendChild(cell);
    });
    // 5s 保真重建后焦点回同格/同格强显按钮（视频库扫描重建整列不丢焦）
    if (keepGo !== null) {
      const c2 = [...box.children].find(c => c.dataset.note === keepGo);
      const go2 = c2 && c2.querySelector(".vj-go");
      if (go2) { go2.focus(); return; }
    }
    if (keep) keep();
  } catch { /* 瞬断 */ }
}



// VJ 格「强显」：立即让 OBS 显示该视频（后端=用户 VJ 触发，不改档位；
// 停走带时保持播放，走带启动/暂停停止/黑场/新信号回归原规则）。缺视频提示。
function forceShowVideo(row) {
  if (!row.hit) {
    toast("视频库中找不到 " + row.file, "err");
    return;
  }
  post("/vjshow", {note: row.note});
}

// VJ 槽位三态：整格点击循环切换 播一遍停→循环→默认回落→播一遍停，
// 乐观更新（同格在途忽略；post 失败自带 toast，此处只回滚视觉态）。
// 成功回写行数据，5s 重建保真。
const vjLoopBusy = new Set();
async function toggleVjLoop(cell, row) {
  if (vjLoopBusy.has(row.note)) return;
  vjLoopBusy.add(row.note);
  const mode = row.default ? "off" : (row.loop ? "default" : "loop");
  const rowMode = () => row.default ? "default"
      : (row.loop ? "loop" : "off");
  const paint = m => {
    cell.classList.toggle("loop", m === "loop");
    cell.classList.toggle("default", m === "default");
    cell.setAttribute("aria-pressed", m !== "off" ? "true" : "false");
  };
  paint(mode);
  try {
    const j = await post("/vjloop", {note: row.note, mode});
    if (j.ok) {
      row.loop = mode === "loop";
      row.default = mode === "default";
      // default 全局单值：本格设默认=后端已顶掉旧默认槽位，前端同步把
      // 其它格的行数据与角标一起摘掉。只摘 DOM class 不摘 row.default
      // 会让那一格在 5s 重建前算错档位——点它得到 "off"（以为已经是
      // 默认）而画成关闭，用户要点两次才生效
      if (mode === "default") {
        const grid2 = cell.parentElement;
        grid2.querySelectorAll(".vj-cell.default").forEach(c => {
          if (c === cell) return;
          c.classList.remove("default");
          c.setAttribute("aria-pressed", "false");  // 摘类同步摘 aria
          const n = Number(c.dataset.note);
          const r = (vjMapRows || []).find(x => x.note === n);
          if (r) r.default = false;
        });
      }
    } else paint(rowMode());
  } catch { paint(rowMode()); }
  finally { vjLoopBusy.delete(row.note); }
}

async function refreshVj(force) {
  try {
    const d = await (await fetch("/settings")).json();
    vjLoaded = true;
    $("#vj-save").disabled = false;
    $("#vj-save").title = "";
    fillSel("vj-mon", d.obs.projectorMonitor, d.screens || [], " · 不在场");
    $("#vj-media").value = d.obs.mediaInput || "";
    $("#vj-root").value = d.obs.videoRoot || "";
    $("#vj-mute").checked = !!d.obs.vjMute;
    const ms = $("#vj-media-st");
    ms.textContent = d.obs.mediaInput || "未配置";
    ms.className = "stat-big mq" + (d.obs.mediaInput ? "" : " dim");
    marquee(ms);
    refreshVjMap((d.obs.videoRoot || "").trim(), !!force);
  } catch { /* 瞬断：进页/保存会重拉 */ }
}
$("#vj-save").addEventListener("click", async () => {
  const r = await post("/settings", {obs: {
    projectorMonitor: $v("#vj-mon"), mediaInput: $v("#vj-media"),
    videoRoot: $v("#vj-root"), vjMute: $("#vj-mute").checked}});
  if (r.ok) toast("VJ 配置已应用");
  refreshVj(true);
});
function renderVjState() {
  const el = $("#vj-obs");
  if (!stState) return;
  const vj = stState.vj || {};
  // OBS 卡：连接态 + 错误详情副行（断连原因/启动失败文案，不进日志翻找）
  const err = vj.obsErr || "";
  el.textContent = stState.obs ? "已连接" : "未连接";
  el.className = "stat-big " + (stState.obs ? "ok" : "warn");
  $("#vj-obs-sub").textContent =
      err || (stState.ready ? "" : "正在启动…");
  // 走带跟随卡（与旧监控格同源文案，值域 playing/paused/stopped/off）
  const f = $("#vj-follow");
  f.textContent = FOLLOW_TXT[vj.follow] || "—";
  f.className = "stat-big " +
      (vj.follow === "playing" ? "ok"
       : vj.follow === "paused" ? "warn" : "");
  f.title = vj.vjEnabled === false ? "VJ 联动已停用：未配端口"
      : vj.portOn === false ? "端口未启动" : "";
  // 视频名只在播放/暂停时挂出（同旧监控格；stopped/播完不带）
  $("#vj-video").textContent =
      (vj.follow === "playing" || vj.follow === "paused") && vj.video
      ? "视频：" + vj.video : "";
  marquee($("#vj-video"));
  // 映射网格：在播视频对应的音符卡高亮（按 N.mp4 编号匹配）
  if (vjMapRows) {
    const num = x => (x.match(/^(\d+)/) || [])[1] || "";
    const cur = num((vj.video || "").split("/").pop());
    $$("#vjmap .vj-cell").forEach(chip => {
      chip.classList.toggle("live",
          !!cur && !chip.classList.contains("blackout")
          && num(chip.dataset.file || "") === cur);
    });
  }
  renderShowVjLive();
}

// ---- 设置页（分组卡 + 脏标记；移动端遥控「启用」为即点即发，不入脏跟踪；
//      谱面服务器同名按钮只是表单开关——启用态要配地址，随保存一起提交）----
const ST_FIELDS = ["st-daw", "st-clock", "st-vj", "st-kb",
                   "st-exit", "st-launch",
                   "st-root", "st-exe", "st-mode", "st-srv", "st-app",
                   "st-tsk", "st-pg", "st-ip",
                   "st-score-on", "st-score-url", "st-score-token",
                   "st-score-note", "st-score-bars"];
let stBase = null;
const stVal = el => el.type === "checkbox" ? el.checked
    : el.classList.contains("tgl") ? el.getAttribute("aria-pressed") === "true"
    : el.value;
const stSnap = () => ST_FIELDS.map(id => stVal($("#" + id))).join("¦");
const portOk = id => {
  const v = Number($("#" + id).value);
  return Number.isInteger(v) && v >= 1 && v <= 65535;
};
// 启动音符撞翻谱口消费者（翻页命令 + 各乐器槽位音符）会被本模块先截走、
// 翻谱动作静默丢失——撞号集由 /settings 的 score.reserved 下发（随乐器
// 插件声明变化），未装载时回落随包两件的占用；后端同表拒绝
let scoreReserved = new Set([48, 49,
    ...Array.from({length: 10}, (_, i) => 72 + i)]);
function setScoreReserved(list) {
  if (!Array.isArray(list) || !list.length) return;
  scoreReserved = new Set(list.filter(n => Number.isInteger(n)));
}
const scoreNoteOk = () => {
  const raw = $("#st-score-note").value.trim();
  if (raw === "") return false;           // 空=0 会落成永远发不出的音符
  const v = Number(raw);
  return Number.isInteger(v) && v >= 0 && v <= 127
      && !scoreReserved.has(v);
};
const scoreBarsOk = () => {
  const raw = $("#st-score-bars").value.trim();
  if (raw === "") return false;           // 空=0 会落成到手就进歌
  const v = Number(raw);
  return Number.isInteger(v) && v >= 0 && v <= 8;
};
// 谱面服务器钮关着时字段不参与校验：卡停用着却挡住整页保存（端口/遥控
// 都改不了）纯属连坐；后端同口径（仅 enabled 时校验）
const scoreOn = () => $("#st-score-on").getAttribute("aria-pressed") === "true";
function stScoreNote() {
  const n = Number($("#st-score-note").value);
  const el = $("#st-score-note-name");
  el.textContent = Number.isInteger(n) && n >= 0 && n <= 127
      ? noteName(n) : "—";
  el.classList.toggle("warn-txt", scoreOn() && !scoreNoteOk());
}
function stDirty() {
  const ports = ["st-srv", "st-app", "st-tsk"];
  const badPort = ports.some(id => !portOk(id));
  const on = scoreOn();
  const badNote = on && !scoreNoteOk(), badBars = on && !scoreBarsOk();
  // 启动音符经翻谱口到达：启用态端口为空=保存成功也永远收不到
  const badMidi = on && $("#st-pg").value === "";
  const bad = badPort || badNote || badBars || badMidi;
  ports.forEach(id =>
      $("#" + id).classList.toggle("invalid", !portOk(id)));
  $("#st-score-note").classList.toggle("invalid", badNote);
  $("#st-score-bars").classList.toggle("invalid", badBars);
  $("#st-pg").classList.toggle("invalid", badMidi);
  stScoreNote();
  const dirty = stBase !== null && stSnap() !== stBase;
  $("#st-dirty").hidden = !dirty;
  $("#st-save").disabled = dirty && !bad ? false : true;
  $("#st-save").title = badPort ? "端口须为 1-65535 的整数"
      : badMidi ? "启用谱面服务器需要选择翻谱端口"
      : badNote ? "启动音符须为 0-127 且避开翻谱占用的音符"
      : badBars ? "预备小节须为 0-8 的整数" : "";
}
// ---- 底座切换：两底座各自记忆工程库/程序路径（后端 dawSettings 按底座
// 分段），切换时字段未被手改则联动换显；落盘≠生效（dawActive）提示重启。
const DAW_LABEL = {cubase: "Cubase", studioone: "Studio One"};
let stDawActive = "", stDawPrev = "";
let stDawCfg = {};                    // {cubase:{root,exe}, studioone:{…}}
function stDawLabel() {
  $("#st-exe-label").textContent =
    (DAW_LABEL[$("#st-daw").value] || "Cubase") + " 程序";
}
function stDawNote() {
  const changed = stDawActive !== "" && $("#st-daw").value !== stDawActive;
  const btn = $("#st-daw-restart");
  btn.disabled = !changed;            // 未改底座=灰不可点；改动=红可点
  btn.classList.toggle("danger", changed);
  // 数据安全提示：表单所选底座=Studio One 时恒显——Studio One 切歌
  // 不弹保存框，未保存修改被静默丢弃；数据安全优先于切换重启提示。
  if ($("#st-daw").value === "studioone") {
    $("#st-daw-note").hidden = false;
    $("#st-daw-note").textContent =
      "Studio One 切歌不弹保存框：未保存修改会被丢弃，切换前请先保存工程";
    return;
  }
  $("#st-daw-note").hidden = !changed;
  if (changed) $("#st-daw-note").textContent = "重启以实现切换";
}
function stDawApply() {               // change 联动：换显目标底座记忆的路径
  const cur = $("#st-daw").value;
  if (!cur || cur === stDawPrev) { stDawNote(); return; }
  const from = stDawCfg[stDawPrev] || {}, to = stDawCfg[cur] || {};
  if ("projectsRoot" in to && $v("#st-root") === (from.projectsRoot || "")) {
    $("#st-root").value = to.projectsRoot || "";
    $("#st-root").dispatchEvent(new Event("input", {bubbles: true}));
  }
  if ("dawExe" in to && $v("#st-exe") === (from.dawExe || "")) {
    $("#st-exe").value = to.dawExe || "";
    $("#st-exe").dispatchEvent(new Event("input", {bubbles: true}));
  }
  stDawPrev = cur;
  stDawLabel();
  stDawNote();
}
$("#st-daw").addEventListener("change", stDawApply);
// ---- 端口/显示器下拉共用填充：首项「无」（值空串=停用）+ 在线候选 +
// 幽灵项（已存名不在清单时显示「原名（未接入）」，value=原名：保存即保名，
// 设备回来自动接上）。cur 为已存提示名，前缀命中在线口时选中完整名。
function fillSel(id, cur, list, absentTxt) {
  const el = $("#" + id);
  const hit = cur && list.find(n => n.includes(cur));
  const sig = id + ":" + list.join("|") + "#" + (hit || cur || "");
  if (el.dataset.sig === sig) return;
  el.dataset.sig = sig;
  el.innerHTML = "";
  const none = document.createElement("option");
  none.value = "";
  none.textContent = "无";
  el.appendChild(none);
  list.forEach(n => {
    const o = document.createElement("option");
    o.value = n;
    o.textContent = n;
    el.appendChild(o);
  });
  if (hit) {
    el.value = hit;
  } else if (cur) {
    const o = document.createElement("option");
    o.value = cur;
    o.textContent = cur + absentTxt;
    el.appendChild(o);
    el.value = cur;
  } else {
    none.selected = true;   // 空值不高亮任何候选（保存「无」=停用/关闭）
  }
}

// ---- 遥控网络状态（kv 行）：热点/局域网五态 + 双端口监听指示
//      （webStatus 来自后端缓存线程，/state 的 webIp）----
const NET_TXT = {
  "hot-on": ["热点已开", "on"], "hot-off": ["热点未开", "off"],
  "hot-bad": ["热点不可用", "err"], "lan-ready": ["局域网就绪", "on"],
  "lan-none": ["无可用局域网地址", "err"], "lan-multi": ["多网卡待指定",
                                                            "warn"]
};
function renderNetStat(d) {
  const el = $("#st-netstat");
  const ws = d.webStatus || {};
  const ls = ws.listen || {};
  el.innerHTML = "";
  const mk = (k, txt, cls) => {
    const row = document.createElement("div");
    row.className = "kv";
    const ks = document.createElement("span");
    ks.className = "k";
    ks.textContent = k;
    const vs = document.createElement("span");
    vs.className = "v " + (cls || "off");
    vs.textContent = txt;
    row.append(ks, vs);
    el.appendChild(row);
  };
  const net = NET_TXT[ws.net] || ["状态未知", "off"];
  mk("网络", net[0], net[1]);
  mk("网页端口", ls.serverPort ? "监听中" : "未监听",
     ls.serverPort ? "on" : "err");
  mk("APP 端口", ls.appPort ? "监听中" : "未监听",
     ls.appPort ? "on" : "err");
}

// ---- Cubase 直控部署（设置卡 + 主控台引导条；GET /mrdeploy 只读快照，
//      POST 动作仅限本机）----
let mrState = null;
function mrNeed(d) {
  const dual = d && (d.kind === "cubase" || d.kind === "studioone");
  return !!dual && (!d.script || d.stale || !d.port);
}
function renderMrCard() {
  const card = $("#st-mr-card");
  if (!card || !mrState) return;
  card.hidden = mrState.kind !== "cubase" &&
      mrState.kind !== "studioone";
  if (card.hidden) return;
  const set = (id, txt, cls) => {
    const el = $("#" + id);
    el.textContent = txt;
    el.className = "v " + cls;
  };
  set("st-mr-script",
      !mrState.src ? "随包驱动缺失"
      : mrState.script ? "已部署"
      : mrState.stale ? "有新版本" : "未部署",
      !mrState.src ? "err" : mrState.script ? "on"
      : mrState.stale ? "warn" : "err");
  set("st-mr-port",
      mrState.port ? "已就绪"
      : mrState.loopmidi ? "缺失" : "未装 loopMIDI",
      mrState.port ? "on" : "err");
  set("st-mr-daw", mrState.daw ? "运行中" : "未运行",
      mrState.daw ? "on" : "off");
  $("#st-mr-deploy").hidden = mrState.src && mrState.script && !mrState.stale;
  $("#st-mr-portbtn").hidden = mrState.port;
  $("#st-mr-dawk").textContent =
      mrState.kind === "studioone" ? "Studio One" : "Cubase";
  const disp = mrState.kind === "studioone" ? "Studio One" : "Cubase";
  const reg = mrState.kind === "studioone"
      ? "，重启即自动注册设备并绑口" : "";
  const restart = mrState.daw && (!mrState.script || mrState.stale);
  $("#st-mr-note").hidden = !restart;
  $("#st-mr-note").textContent =
      restart ? disp + " 正在运行：部署后需重启加载脚本" + reg : "";
}
function renderMrBanner() {
  const el = $("#mr-banner");
  if (!el) return;
  const need = mrNeed(mrState);
  el.hidden = !need;
  if (need) $("#mr-banner-t").textContent = "直控未就绪：" +
      [!mrState.script && !mrState.stale && "驱动脚本未部署",
       mrState.stale && "驱动脚本有新版本",
       !mrState.port && "MIDI 端口未建"].filter(Boolean).join("、");
}
async function refreshMr() {
  try {
    mrState = await (await fetch("/mrdeploy")).json();
  } catch {
    mrState = null;
  }
  renderMrCard();
  renderMrBanner();
}
$("#st-mr-deploy").addEventListener("click", async () => {
  const b = $("#st-mr-deploy");
  b.disabled = true;
  try {
    const r = await post("/mrdeploy", {action: "deploy"});
    if (r && r.msg === "") toast("驱动脚本已部署");
  } finally {
    await refreshMr();
    b.disabled = false;
  }
});
$("#st-mr-portbtn").addEventListener("click", async () => {
  const b = $("#st-mr-portbtn");
  b.disabled = true;
  try {
    const r = await post("/mrdeploy", {action: "port"});
    if (r && r.msg === "") toast("MIDI 端口已就绪");
  } finally {
    await refreshMr();
    b.disabled = false;
  }
});

function renderScore(d, fields) {
  if (!d) return;
  const el = $("#st-score-last");     // 状态行不受脏保护（同 renderNetStat）
  const last = d.last;
  el.className = "v " + (!last ? "off" : last.ok ? "on" : "err");
  el.textContent = last ? last.msg : "尚未发送";
  el.title = last ? last.msg : "保存启用后切歌或收到启动音符时才有记录";
  if (!fields) return;
  setTgl($("#st-score-on"), !!d.enabled);
  $("#st-score-url").value = d.url || "";
  $("#st-score-token").value = d.token || "";
  $("#st-score-note").value = d.note;
  $("#st-score-bars").value = d.bars;
  stScoreNote();
}

function instCardRows(def) {
  // 卡片统一规范：恰好 4 行 label/value（插件用 MANIFEST.card 声明）；
  // 未声明（旧插件）时由宿主生成同构 4 行兜底，保证所有卡片等高同构
  if (Array.isArray(def.card) && def.card.length === 4) return def.card;
  return [
    {label: "音色音区", value: noteName(def.slots[0]) + "–"
        + noteName(def.slots[1]) + "（" + (def.slots[1] - def.slots[0] + 1)
        + " 槽）"},
    {label: "移调", value: def.shift
        ? "CC" + def.shift.cc + " ±" + def.shift.limit : "—"},
    {label: "预载", value: def.preload != null ? "CC" + def.preload : "—"},
    {label: "音色切换", value: "BS + PC"},
  ];
}
async function refreshInstCards() {
  // 乐器页「乐器插件」栏：每插件一张卡（标题/来源徽/插件声明行/删除），
  // 装载错误逐条列出。纯状态展示，无表单脏态；签名守卫防每拍重建。
  try {
    const r = await fetch("/instruments");
    if (!r.ok) return;
    const d = await r.json();
    const box = $("#inst-cards");
    const sig = JSON.stringify([d.defs || [], d.errors || []]);
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    box.innerHTML = "";
    (d.defs || []).forEach(def => {
      const card = document.createElement("div");
      card.className = "card inst-card";
      const head = document.createElement("div");
      head.className = "inst-card-head";
      const name = document.createElement("span");
      name.className = "inst-card-name";
      name.textContent = def.name;
      head.appendChild(name);
      // 所有插件一视同仁：无内置/外部之分，卡片行尾均可删除
      const del = document.createElement("button");
      del.className = "btn ghost xs s-clear inst-del";
      del.textContent = "删除插件";
      del.title = "删除插件文件「" + (def.file || def.id) + "」并立即卸载";
      del.addEventListener("click", ev => {
        ev.stopPropagation();
        armConfirm(del, () => pluginDelete(def.id), "确认删除？");
      });
      head.appendChild(del);
      card.appendChild(head);
      instCardRows(def).forEach(row => {
        const kv = document.createElement("div");
        kv.className = "kv";
        const k = document.createElement("span");
        k.className = "k";
        k.textContent = row.label;
        const v = document.createElement("span");
        v.className = "v";
        v.textContent = row.value;
        v.title = row.value;
        kv.append(k, v);
        card.appendChild(kv);
      });
      box.appendChild(card);
    });
    (d.errors || []).forEach(err => {
      const p = document.createElement("p");
      p.className = "dim sm-txt inst-err";
      p.textContent = err;
      box.appendChild(p);
    });
    if (!(d.defs || []).length && !(d.errors || []).length) {
      const p = document.createElement("p");
      p.className = "dim sm-txt inst-err";
      p.textContent = "未装载任何乐器插件";
      box.appendChild(p);
    }
  } catch { /* 瞬断 */ }
}

async function pluginDelete(id) {
  const j = await post("/plugins/delete", {id});
  if (j.ok) {
    toast("插件已删除");
    refreshInstCards();
    refreshKbd(true);
  } else {
    toast(j.error || "删除插件失败", "err");
  }
}
$("#inst-import").addEventListener("click", async () => {
  const p = await post("/pickdir", {kind: "py"});
  if (p._st !== 200 || !p.path) return;  // 取消选择/宿主不支持：静默
  const j = await post("/plugins/import", {path: p.path});
  if (j.ok) {
    toast("插件已导入并装载");
    refreshInstCards();
    refreshKbd(true);
  } else {
    toast(j.error || "导入插件失败", "err");
  }
});

async function refreshSettings(force) {
  try {
    const d = await (await fetch("/settings")).json();
    renderNetStat(d);   // 状态行不受脏保护（非表单字段，随时可刷）
    renderScore(d.score, false);
    // 用户已弄脏时不覆盖：慢响应迟到会静默吃掉正在编辑的值
    // （保存成功后的回读走 force=true 重抓基线）
    if (!force && stBase !== null && stSnap() !== stBase) return;
    renderScore(d.score, true);
    setScoreReserved((d.score || {}).reserved);
    fillSel("st-clock", d.clockHint, d.ports || [], " · 未接入");
    fillSel("st-vj", d.vjHint, d.ports || [], " · 未接入");
    fillSel("st-kb", d.kbHint, d.ports || [], " · 未接入");
    fillSel("st-pg", d.web.midiIn, d.ports || [], " · 未接入");
    $("#st-exit").checked = d.exitCloseApps;
    $("#st-launch").checked = d.launchAppsOnStart !== false;
    $("#st-root").value = d.projectsRoot;
    $("#st-exe").value = d.dawExe;
    $("#st-daw").value = d.daw;
    // 手改 config 存了非法 daw：下拉回落生效底座，保存即归一（st-mode 同款）
    if (!$("#st-daw").value) $("#st-daw").value = d.dawActive || "cubase";
    stDawPrev = $("#st-daw").value;
    stDawCfg = d.dawSettings || {};
    stDawLabel();
    stDawActive = d.dawActive || "";
    stDawNote();
    setTgl($("#st-web"), !!d.web.enabled);
    $("#st-mode").value = d.web.mode;
    // config 里存了非法 mode（手改文件）：回落首个候选，保存即归一
    if (!$("#st-mode").value) $("#st-mode").value = "hotspot";
    $("#st-srv").value = d.web.serverPort;
    $("#st-app").value = d.web.appPort;
    $("#st-tsk").value = d.web.taskerPort;
    // 端口地址前缀（普通文本）：webIp 未就绪/遥控未启用时回落所选网卡
    // 或首个候选 IP
    const chosen = (d.adapters || []).find(a => a.ip === d.web.ip);
    const hostIp = (stState && stState.webIp) || (chosen && chosen.ip)
        || ((d.adapters || []).find(a => a.ip) || {}).ip || "";
    for (const h of ["st-srv-host", "st-app-host", "st-tsk-host"]) {
      const el = $("#" + h);
      if (el) el.textContent = hostIp ? hostIp + ":" : "";
    }
    const ip = $("#st-ip");
    // 候选 {name, ip}：显示网卡名、value=IP（后端 lan_ip 存 IP，提交网卡
    // 名永远配不上）；「自动」（值空串）= 不指定
    const isig = d.adapters.map(a => a.name + "=" + a.ip).join("|")
        + "#" + (d.web.ip || "");
    if (ip.dataset.sig !== isig) {
      ip.dataset.sig = isig;
      ip.innerHTML = "";
      const auto = document.createElement("option");
      auto.value = "";
      auto.textContent = "自动";
      auto.selected = !d.web.ip;
      ip.appendChild(auto);
      (d.adapters || []).forEach(a => {
        const o = document.createElement("option");
        o.value = a.ip;
        o.textContent = a.name;
        o.title = a.ip;
        if (a.ip && a.ip === d.web.ip) o.selected = true;
        ip.appendChild(o);
      });
      // 已存 IP 不在当前候选（网卡换了/未上电）：幽灵项保住显示与提交值，
      // 不保会被浏览器回落「自动」→ 保存即静默清空绑定
      if (d.web.ip && !(d.adapters || []).some(a => a.ip === d.web.ip)) {
        const o = document.createElement("option");
        o.value = d.web.ip;
        o.textContent = d.web.ip + " · 不在场";
        o.selected = true;
        ip.appendChild(o);
      }
    }
    stBase = stSnap();
    stDirty();
  } catch { /* 瞬断 */ }
}
$("#p-settings").addEventListener("input", stDirty);
$("#p-settings").addEventListener("change", stDirty);
// 启用遥控：即点即发（在场检测只动 web.enabled，不碰表单其余未保存编辑）
let stWebPending = false;      // 在途门：连点只发一包
$("#st-web").addEventListener("click", async () => {
  if (stWebPending) return;
  const btn = $("#st-web");
  const on = btn.classList.contains("on");
  setTgl(btn, !on);            // 乐观置位
  stWebPending = true;
  const r = await post("/settings", {web: {enabled: !on}});
  stWebPending = false;
  if (r.ok) {
    toast(on ? "移动端遥控已停用" : "移动端遥控已启用");
  } else {
    setTgl(btn, on);           // 失败回弹（设置页不回读，护住未保存编辑）
  }
});
async function saveSettings() {
  // 校验下沉：保存与底座重启两条路共用
  if (["st-srv", "st-app", "st-tsk"].some(id => !portOk(id))) {
    toast("端口须为 1-65535 的整数", "err");
    return false;
  }
  if (scoreOn() && !scoreNoteOk()) {
    toast("启动音符须为 0-127 且避开翻谱占用的音符", "err");
    return false;
  }
  if (scoreOn() && !scoreBarsOk()) {
    toast("预备小节须为 0-8 的整数", "err");
    return false;
  }
  const r = await post("/settings", {
    clockHint: $v("#st-clock"), vjHint: $v("#st-vj"), kbHint: $v("#st-kb"),
    exitCloseApps: $("#st-exit").checked,
    launchAppsOnStart: $("#st-launch").checked,
    projectsRoot: $v("#st-root"), dawExe: $v("#st-exe"),
    daw: $v("#st-daw"),
    web: {mode: $v("#st-mode"),
          serverPort: Number($v("#st-srv")), appPort: Number($v("#st-app")),
          taskerPort: Number($v("#st-tsk")), midiIn: $v("#st-pg"),
          ip: $v("#st-ip")},
    score: {enabled: $("#st-score-on").getAttribute("aria-pressed") === "true",
            url: $v("#st-score-url"), token: $v("#st-score-token"),
            note: Number($v("#st-score-note")),
            bars: Number($v("#st-score-bars"))}});
  if (r.ok) {
    toast($("#st-daw").value !== stDawActive && stDawActive !== ""
          ? "设置已保存，底座切换待重启生效" : "设置已保存并应用");
    refreshSettings(true);
  }
  return r.ok;
}
$("#st-save").addEventListener("click", saveSettings);
// 谱面服务器启用钮：视觉/结构与「移动端遥控」同款（绿=启用），但只翻表单
// 状态不即点即发——启用态必须配地址，随「保存并应用」一起提交
$("#st-score-on").addEventListener("click", () => {
  setTgl($("#st-score-on"),
         $("#st-score-on").getAttribute("aria-pressed") !== "true");
  stDirty();
});
// 底座重启：仅底座改动态可点（stDawNote 管 disabled）；表单有未保存
// 编辑先保存再重启，底座切换的落盘由这次保存完成
$("#st-daw-restart").addEventListener("click", async () => {
  if (stBase !== null && stSnap() !== stBase && !await saveSettings())
    return;                          // 保存失败（如端口非法）中止重启
  const r = await post("/restart", {});
  if (r.ok) toast("正在重启…");        // 403/网络异常时 post 已弹错误
});
// ---- 目录选择（/pickdir：原生对话框，选择结果回填并触发脏标记）----
async function pickDir(inputId, kind) {
  const file = kind === "file";
  toast(file ? "请在弹出的窗口中选择文件…" : "请在弹出的窗口中选择目录…");
  try {
    const r = await fetch("/pickdir", {method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(file ? {kind: "file"} : {})});
    const j = await r.json();
    if (!r.ok) {
      toast(j.error || "选择失败", "err");
      return;
    }
    if (j.path) {
      $("#" + inputId).value = j.path;
      $("#" + inputId).dispatchEvent(new Event("input", {bubbles: true}));
      toast("已选择：" + j.path);
    }
  } catch {
    toast(file ? "文件选择失败：网络异常" : "目录选择失败：网络异常", "err");
  }
}
$$(".browse").forEach(b =>
    b.addEventListener("click", () => pickDir(b.dataset.pick, b.dataset.kind)));

// ---- 设置路径即时校验（工程库根=目录 / Cubase 程序=文件）----
const PATH_KIND = {"st-root": "dir", "st-exe": "file"};
async function checkPath(id) {
  const el = $("#" + id);
  const v = el.value.trim();
  if (!v || !PATH_KIND[id]) return;
  try {
    const r = await fetch("/checkpath", {method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({path: v})});
    if (!r.ok) return;
    const d = await r.json();
    const bad = !d.exists || (PATH_KIND[id] === "dir" && !d.isdir)
        || (PATH_KIND[id] === "file" && d.isdir);
    el.classList.toggle("invalid", bad);
    el.title = bad ? (!d.exists ? "路径不存在"
        : (PATH_KIND[id] === "dir" ? "该路径不是目录" : "该路径不是文件"))
        : "";
  } catch { /* 瞬断 */ }
}
["st-root", "st-exe"].forEach(id => {
  $("#" + id).addEventListener("change", () => checkPath(id));
});

// ---- 编排窄窗 tab（<900px 双列折叠为单列）----
$$("#sl-tabs button").forEach(b => b.addEventListener("click", () => {
  $$("#sl-tabs button").forEach(x => x.classList.toggle("on", x === b));
  $$(".cols .col").forEach(c =>
      c.classList.toggle("show", c.dataset.col === b.dataset.col));
}));

// ---- QR 码（无依赖最小实现：字节模式、ECC L、版本 1-5、8 掩码择优）----
// 算法移植自公有域实现（Project Nayuki 思路）：GF(256)/RS/函数图案/格式位
// 均按标准；掩码罚分仅影响择优（任何掩码都是合法可扫的 QR）。
const QR_DATA_CW = [0, 19, 34, 55, 80, 108];
const QR_EC_CW = [0, 7, 10, 15, 20, 26];
function qrMul(x, y) {
  let z = 0;
  for (let i = 7; i >= 0; i--) {
    z = (z << 1) ^ ((z >>> 7) * 0x11D);
    z ^= ((y >>> i) & 1) * x;
  }
  return z & 0xFF;
}
function qrRs(data, ecCw) {
  const gen = new Array(ecCw).fill(0);
  gen[ecCw - 1] = 1;
  let root = 1;
  for (let i = 0; i < ecCw; i++) {
    for (let j = 0; j < ecCw; j++) {
      gen[j] = qrMul(gen[j], root);
      if (j + 1 < ecCw) gen[j] ^= gen[j + 1];
    }
    root = qrMul(root, 2);
  }
  const rem = new Array(ecCw).fill(0);
  for (const b of data) {
    const factor = b ^ rem[0];
    rem.shift();
    rem.push(0);
    for (let i = 0; i < ecCw; i++) rem[i] ^= qrMul(gen[i], factor);
  }
  return rem;
}
function qrMaskBit(mask, x, y) {
  switch (mask) {
    case 0: return (x + y) % 2 === 0;
    case 1: return y % 2 === 0;
    case 2: return x % 3 === 0;
    case 3: return (x + y) % 3 === 0;
    case 4: return (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0;
    case 5: return x * y % 2 + x * y % 3 === 0;
    case 6: return (x * y % 2 + x * y % 3) % 2 === 0;
    default: return ((x + y) % 2 + x * y % 3) % 2 === 0;
  }
}
function qrBuild(text, forceMask) {
  const bytes = Array.from(new TextEncoder().encode(text));
  let ver = 1;
  while (ver <= 5 && bytes.length * 8 + 12 > QR_DATA_CW[ver] * 8) ver++;
  if (ver > 5) return null;
  const dataCw = QR_DATA_CW[ver], ecCw = QR_EC_CW[ver];
  const size = ver * 4 + 17;
  const M = Array.from({length: size}, () => new Array(size).fill(false));
  const F = Array.from({length: size}, () => new Array(size).fill(false));
  const set = (x, y, v) => { M[y][x] = v; F[y][x] = true; };
  // 计时图案
  for (let i = 0; i < size; i++) {
    set(6, i, i % 2 === 0);
    set(i, 6, i % 2 === 0);
  }
  // 三个定位图案（9x9 含分隔带，越界部分跳过——角上超出矩阵）
  const finder = (cx, cy) => {
    for (let dy = -4; dy <= 4; dy++)
      for (let dx = -4; dx <= 4; dx++) {
        const x = cx + dx, y = cy + dy;
        if (0 <= x && x < size && 0 <= y && y < size) {
          const d = Math.max(Math.abs(dx), Math.abs(dy));
          set(x, y, d !== 2 && d !== 4);
        }
      }
  };
  finder(3, 3);
  finder(size - 4, 3);
  finder(3, size - 4);
  // 校正图案（v≥2）：位置列表角落与定位图案重叠的三组跳过
  if (ver >= 2) {
    const n = Math.floor(ver / 7) + 2;
    const step = Math.floor((ver * 4 + n * 2 + 1) / (n * 2 - 2)) * 2;
    const pos = [6];
    for (let p = ver * 4 + 10; pos.length < n; p -= step) pos.unshift(p);
    const max = Math.max(...pos);
    for (const cy of pos)
      for (const cx of pos)
        if (!((cx === 6 && cy === 6) || (cx === 6 && cy === max)
              || (cx === max && cy === 6)))
          for (let dy = -2; dy <= 2; dy++)
            for (let dx = -2; dx <= 2; dx++)
              set(cx + dx, cy + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
  }
  // 格式位（先占位，最终值依掩码回写）
  const drawFmt = mask => {
    const data = (1 << 3) | mask;              // ECC L = 01
    let rem = data;
    for (let i = 0; i < 10; i++)
      rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
    const bits = ((data << 10) | rem) ^ 0x5412;
    const bit = i => ((bits >>> i) & 1) !== 0;
    for (let i = 0; i <= 5; i++) set(8, i, bit(i));
    set(8, 7, bit(6));
    set(8, 8, bit(7));
    set(7, 8, bit(8));
    for (let i = 9; i < 15; i++) set(14 - i, 8, bit(i));
    for (let i = 0; i < 8; i++) set(size - 1 - i, 8, bit(i));
    for (let i = 8; i < 15; i++) set(8, size - 15 + i, bit(i));
    set(8, size - 8, true);
  };
  drawFmt(0);
  // 数据位流 → 码字（字节模式 + 终止符 + 填充 + RS 纠错）
  const bits = [];
  const push = (v, n) => {
    for (let i = n - 1; i >= 0; i--) bits.push((v >>> i) & 1);
  };
  push(4, 4);
  push(bytes.length, 8);
  bytes.forEach(b => push(b, 8));
  push(0, Math.min(4, dataCw * 8 - bits.length));
  while (bits.length % 8) bits.push(0);
  const cw = [];
  for (let i = 0; i < bits.length; i += 8) {
    let v = 0;
    for (let j = 0; j < 8; j++) v = v * 2 + bits[i + j];
    cw.push(v);
  }
  for (let i = 0; cw.length < dataCw; i++) cw.push(i % 2 ? 0x11 : 0xEC);
  const all = cw.concat(qrRs(cw, ecCw));
  // 之字放置
  let i = 0;
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let vert = 0; vert < size; vert++)
      for (let j = 0; j < 2; j++) {
        const x = right - j;
        const y = ((right + 1) & 2) === 0 ? size - 1 - vert : vert;
        if (!F[y][x] && i < all.length * 8) {
          M[y][x] = ((all[i >>> 3] >>> (7 - (i & 7))) & 1) !== 0;
          i++;
        }
      }
  }
  // 掩码：罚分择优（规则 1/2/3/4；仅影响择优不影响合法性）
  const R3A = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0];
  const R3B = R3A.slice().reverse();
  const eqPat = (get, x, pat) =>
      pat.every((v, k) => get(x + k) === !!v);
  const penalty = () => {
    let s = 0;
    for (let y = 0; y < size; y++) {           // 规则1：行/列同色长跑
      let rx = 1, cx = 1;
      for (let x = 1; x < size; x++) {
        if (M[y][x] === M[y][x - 1]) rx++;
        else { if (rx >= 5) s += rx - 2; rx = 1; }
        if (M[x][y] === M[x - 1][y]) cx++;
        else { if (cx >= 5) s += cx - 2; cx = 1; }
      }
      if (rx >= 5) s += rx - 2;
      if (cx >= 5) s += cx - 2;
    }
    for (let y = 0; y < size - 1; y++)         // 规则2：2x2 同色块
      for (let x = 0; x < size - 1; x++) {
        const v = M[y][x];
        if (v === M[y][x + 1] && v === M[y + 1][x]
            && v === M[y + 1][x + 1])
          s += 3;
      }
    for (let y = 0; y < size; y++)             // 规则3：finder 样式
      for (let x = 0; x + 11 <= size; x++)
        if (eqPat(k => M[y][x + k], 0, R3A)
            || eqPat(k => M[y][x + k], 0, R3B)
            || eqPat(k => M[x + k][y], 0, R3A)
            || eqPat(k => M[x + k][y], 0, R3B))
          s += 40;
    let dark = 0;                              // 规则4：暗模块占比
    for (let y = 0; y < size; y++)
      for (let x = 0; x < size; x++) if (M[y][x]) dark++;
    s += Math.floor(Math.abs(dark * 20 - size * size * 10)
                    / size / size) * 10;
    return s;
  };
  let best = null, bestMask = 0, bestScore = Infinity;
  const from = forceMask === undefined ? 0 : forceMask;
  const to = forceMask === undefined ? 7 : forceMask;
  for (let m = from; m <= to; m++) {
    for (let y = 0; y < size; y++)
      for (let x = 0; x < size; x++)
        if (!F[y][x]) M[y][x] ^= qrMaskBit(m, x, y);
    drawFmt(m);
    const sc = penalty();
    if (sc < bestScore) { bestScore = sc; best = M.map(r => r.slice()); bestMask = m; }
    for (let y = 0; y < size; y++)
      for (let x = 0; x < size; x++)
        if (!F[y][x]) M[y][x] ^= qrMaskBit(m, x, y);   // 异或还原试下一掩码
  }
  return {size, matrix: best, mask: bestMask};
}
function qrSvg(text) {
  const q = qrBuild(text);
  if (!q) return "";
  const s = q.size, qz = 2;                    // 四周 2 模块静区
  let d = "";
  for (let y = 0; y < s; y++)
    for (let x = 0; x < s; x++)
      if (q.matrix[y][x]) d += "M" + (x + qz) + "," + (y + qz) + "h1v1h-1z";
  return "<svg viewBox=\"0 0 " + (s + qz * 2) + " " + (s + qz * 2)
      + "\" xmlns=\"http://www.w3.org/2000/svg\" shape-rendering=\"crispEdges\">"
      + "<rect width=\"" + (s + qz * 2) + "\" height=\"" + (s + qz * 2)
      + "\" fill=\"#fff\"/><path d=\"" + d + "\" fill=\"#101418\"/></svg>";
}
window.__qr = {build: qrBuild, svg: qrSvg};   // 测试钩子（探针/控制台校验用）

// 连接地址展示区：网页端/APP端两列（地址随表单端口即时反映，无效端口不显）
function renderAppAddr() {
  const wrap = $("#addr-wrap");
  if (!wrap) return;
  const ip = stState && stState.webIp;
  const webA = ip && portOk("st-srv")
      ? "http://" + ip + ":" + $v("#st-srv") + "/" : "";
  const appA = ip && portOk("st-app")
      ? "http://" + ip + ":" + $v("#st-app") + "/" : "";
  wrap.hidden = !(webA || appA);
  const setCell = (cellId, btnId, qrId, addr) => {
    $("#" + cellId).hidden = !addr;
    const btn = $("#" + btnId);
    btn.textContent = addr;
    const qr = $("#" + qrId);
    if (addr && qr.dataset.addr !== addr) {
      qr.dataset.addr = addr;
      qr.innerHTML = qrSvg(addr);
    }
  };
  setCell("web-cell", "web-addr", "web-qr", webA);
  setCell("app-cell", "app-addr", "qr-box", appA);
}
$("#web-addr").addEventListener("click", () =>
    copyText($("#web-addr").textContent, "已复制：" + $("#web-addr").textContent));
$("#app-addr").addEventListener("click", () =>
    copyText($("#app-addr").textContent, "已复制：" + $("#app-addr").textContent));

// ---- 表单组键盘：Enter=该组主钮（disabled 放行），Esc=失焦让全局键回归
formKeys($("#pt-form"), $("#pt-save"));
formKeys($("#dt-endcard"), $("#dt-end-save"));
formKeys($("#p-vj"), $("#vj-save"));
formKeys($("#p-settings"), $("#st-save"));
formKeys($("#p-pedal"), null);    // 阈值即改即生效无提交钮，仅 Esc=失焦
$("#sl-search").addEventListener("keydown", e => {
  if (e.key === "Escape") { e.preventDefault(); e.target.blur(); }
});

// ---- 启动 ----
setInterval(poll, 500);
poll();
setInterval(() => {
  // 落地即放门已下沉到 refreshPlaylist 自身，这里只管拉取
  if (pageOn("console", "setlist"))
    refreshPlaylist().then(() => { if (!endBehDirty) refreshEndBeh(); });
}, 1500);
setInterval(() => {
  if (pageOn("setlist")) { refreshPoints(); refreshKbdDetail(); }
  if (pageOn("kbd")) { refreshKbd(); refreshInstCards(); }   // 状态行/移调徽标随切歌走
}, 1500);
setInterval(() => { if (pageOn("pedal")) refreshPedal(); }, 1500);
// 谱面服务器「上次信号」实时刷新：演出前就坐在设置页发测试音符看结果，
// 只在保存后/进页时才刷会一直停在旧值。只取状态行（不碰表单编辑值）。
setInterval(async () => {
  if (!pageOn("settings") || stBase === null) return;
  try {
    const d = await (await fetch("/settings")).json();
    renderScore(d.score, false);
  } catch { /* 瞬断 */ }
}, 2000);
setInterval(refreshLog, 1500);
// VJ 映射即放即扫：/vjmap 是 HTTP 线程直出的轻量快照（每次请求实时扫
// 目录），VJ 页打开或演出模式期间 5s 拉一次——放/删视频文件后网格与
// 演出模式 VJ 手动栏自动跟上，不再依赖重新进页或保存
setInterval(() => {
  if (pageOn("vj") && vjLoaded) { refreshVjMap(vjMapRoot, true); return; }
  if (!document.body.classList.contains("show")) return;
  if (vjLoaded) refreshVjMap(vjMapRoot, true);
  else refreshVj();
}, 5000);
refreshPlaylist();
refreshPoints();
refreshLog();
refreshPedal();
refreshKbd();
refreshVj();
refreshSettings();
refreshMr();
refreshInstCards();
booted = true;
