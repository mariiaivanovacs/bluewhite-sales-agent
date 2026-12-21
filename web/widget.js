/* BlueWhite Sales Agent: chat widget. One tag on any page:
     <script src="https://<host>/widget.js" defer></script>
   Optional: data-lang="ru|en|lv" (default: page <html lang>), data-api="https://<host>" (default: script origin).
   Everything lives in a Shadow DOM, so the host page's CSS does not leak in and ours does not leak out. */
(function () {
  "use strict";
  if (window.__bwWidget) return;
  window.__bwWidget = true;

  var me = document.currentScript;
  var API = (me && me.dataset.api) || (me ? new URL(me.src).origin : "");
  var LANG = ((me && me.dataset.lang) || document.documentElement.lang || "ru").slice(0, 2);
  if (LANG !== "en" && LANG !== "lv") LANG = "ru";
  var T = {
    ru: {
      title: "Blue White · ассистент", status: "ИИ, отвечает за несколько секунд", human: "С вами менеджер", open: "Открыть чат с ассистентом Blue White",
      close: "Свернуть чат", placeholder: "Напишите сообщение…", send: "Отправить", label: "Сообщение",
      teaser: "В какой нише вы работаете и на какой рынок хотите выйти? Покажу цены и следующий шаг.",
      tg: "Продолжить в Telegram",
      tgHint: "Откроется бот, переписка сохранится",
      tgFail: "Не получилось открыть Telegram. Попробуйте ещё раз через минуту.",
      tgLabel: "в Telegram",
      greeting: "Здравствуйте! Я ассистент Blue White. Чтобы не гадать: в какой нише ваша компания и на какой рынок хотите выйти?",
      legal: "Отвечает ИИ. Цены только из прайса сайта. Менеджер подключится по запросу.",
      typing: "Ассистент печатает", error: "Не удалось отправить. Проверьте соединение и попробуйте ещё раз.",
      today: "Сегодня", source: "Источник", dialog: "Чат с ассистентом Blue White",
      pick: "Выберите время для созвона", booked: "Встреча назначена", off: "Эта встреча отменена или перенесена", video: "Ссылка на видеовстречу",
      invite: "Приглашение отправлено на вашу почту", manager: "Менеджер"
    },
    lv: {
      title: "Blue White · asistents", status: "MI, atbild dažu sekunžu laikā", human: "Ar jums sarunājas menedžeris", open: "Atvērt tērzēšanu ar Blue White asistentu",
      close: "Aizvērt tērzēšanu", placeholder: "Rakstiet ziņu…", send: "Sūtīt", label: "Ziņa",
      teaser: "Kādā nozarē strādājat un kurā tirgū meklējat klientus? Parādīšu cenas un nākamo soli.",
      tg: "Turpināt Telegram",
      tgHint: "Atvērsies bots, sarakste saglabāsies",
      tgFail: "Neizdevās atvērt Telegram. Pēc minūtes mēģiniet vēlreiz.",
      tgLabel: "Telegram",
      greeting: "Labdien! Šeit Blue White asistents. Lai nav jāmin: kādā nozarē strādā Jūsu uzņēmums, un kurā tirgū vēlaties atrast klientus?",
      legal: "Atbild MI. Cenas tikai no mājaslapas cenrāža. Menedžeris pievienosies pēc pieprasījuma.",
      typing: "Asistents raksta", error: "Neizdevās nosūtīt. Pārbaudiet savienojumu un mēģiniet vēlreiz.",
      today: "Šodien", source: "Avots", dialog: "Tērzēšana ar Blue White asistentu",
      pick: "Izvēlieties zvana laiku", booked: "Tikšanās ir ieplānota", off: "Šis zvans ir atcelts vai pārcelts", video: "Videotikšanās saite",
      invite: "Ielūgums nosūtīts uz Jūsu e-pastu", manager: "Menedžeris"
    },
    en: {
      title: "Blue White · assistant", status: "AI, replies within seconds", human: "A manager is with you", open: "Open chat with the Blue White assistant",
      close: "Minimise chat", placeholder: "Type a message…", send: "Send", label: "Message",
      teaser: "What's your niche and which market do you want to reach? I'll show prices and the next step.",
      tg: "Continue in Telegram",
      tgHint: "Opens the bot, the conversation is kept",
      tgFail: "Couldn't open Telegram. Please try again in a minute.",
      tgLabel: "in Telegram",
      greeting: "Hi! I'm Blue White's assistant. To skip the guesswork: what's your company's niche, and which market do you want to reach?",
      legal: "Answered by AI. Prices only from the website price list. A manager joins on request.",
      typing: "Assistant is typing", error: "Couldn't send. Check your connection and try again.",
      today: "Today", source: "Source", dialog: "Chat with the Blue White assistant",
      pick: "Pick a time for the call", booked: "Meeting booked", off: "This call was cancelled or moved", video: "Video call link",
      invite: "The invitation was sent to your email", manager: "Manager"
    }
  }[LANG];

  function rnd(n) {
    var a = new Uint8Array(n); crypto.getRandomValues(a);
    return Array.prototype.map.call(a, function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
  }
  // ---------- session (one per browser; the server ties it to one lead)
  function sid() {
    var k = "bw_sid", v = null;
    try { v = localStorage.getItem(k); } catch (e) {}
    if (!v || !/^[A-Za-z0-9_-]{16,64}$/.test(v)) {
      v = rnd(18);
      try { localStorage.setItem(k, v); } catch (e) {}
    }
    return v;
  }
  var SID = sid();

  // ---------- fonts live in the page (font-face does not work inside shadow roots)
  if (!document.querySelector('link[data-bw-font]')) {
    var f = document.createElement("link");
    f.rel = "stylesheet"; f.dataset.bwFont = "1";
    f.href = "https://fonts.googleapis.com/css2?family=Montserrat:wght@400;500;600;700&display=swap";
    document.head.appendChild(f);
  }

  var CSS = [
    ":host{all:initial;font-family:Montserrat,system-ui,sans-serif;color:#082845;--navy:#0B2843;--navy9:#082845;--blue7:#09608E;--blue5:#3498CD;--blue1:#BEE9FF;--line:#CFE2EF;--muted:#467191;--bg:#F5F9FC}",
    "*{box-sizing:border-box}",
    ".launcher{position:fixed;right:24px;bottom:24px;z-index:2147483000;display:flex;align-items:flex-end;gap:12px}",
    ".teaser{background:#fff;border-radius:18px 18px 4px 18px;padding:12px 14px;max-width:250px;font-size:13px;line-height:1.45;box-shadow:0 10px 30px rgba(8,40,69,.18);cursor:pointer;border:0;text-align:left;font-family:inherit;color:inherit}",
    ".teaser b{display:block;font-size:12px;color:var(--blue7);margin-bottom:2px}",
    ".fab{width:60px;height:60px;border-radius:50%;border:0;background:var(--navy);color:#fff;display:grid;place-items:center;cursor:pointer;box-shadow:0 10px 30px rgba(8,40,69,.25),inset 0 0 0 2px var(--blue5)}",
    ".fab svg{width:26px;height:26px}",
    ".panel{position:fixed;right:24px;bottom:24px;z-index:2147483001;width:400px;height:min(680px,calc(100vh - 48px));background:#fff;border-radius:22px;box-shadow:0 20px 60px rgba(8,40,69,.35);display:flex;flex-direction:column;overflow:hidden}",
    ".panel[hidden],.launcher[hidden]{display:none}",
    ".head{background:var(--navy);color:#fff;padding:14px 14px 14px 18px;display:flex;align-items:center;gap:12px}",
    ".ava{width:40px;height:40px;border-radius:50%;background:var(--blue1);color:var(--navy9);display:grid;place-items:center;font-weight:700;font-size:13px;flex:none}",
    ".ttl{flex:1;min-width:0}.ttl strong{display:block;font-size:15px;font-weight:600}",
    ".ttl span{font-size:12px;color:var(--blue1)}.ttl span::before{content:'';display:inline-block;width:7px;height:7px;border-radius:50%;background:#5ad19a;margin-right:6px;vertical-align:1px}",
    ".x{width:36px;height:36px;border-radius:50%;border:0;background:rgba(255,255,255,.12);color:#fff;font-size:20px;line-height:1;cursor:pointer}",
    ".body{flex:1;overflow-y:auto;padding:16px;background:var(--bg);display:flex;flex-direction:column;gap:10px}",
    ".day{align-self:center;font-size:11px;color:var(--muted)}",
    ".msg{max-width:86%;padding:10px 13px;border-radius:16px;font-size:14px;line-height:1.5;overflow-wrap:anywhere}",
    ".msg p{margin:0 0 6px}.msg p:last-of-type{margin-bottom:0}",
    ".msg ul{margin:6px 0;padding:0;list-style:none;border:1px solid var(--line);border-radius:12px;overflow:hidden}",
    ".msg li{padding:7px 10px;font-size:13px}.msg li+li{border-top:1px solid var(--line)}",
    ".bot{align-self:flex-start;background:#fff;border:1px solid var(--line);border-bottom-left-radius:4px}",
    ".lead{align-self:flex-end;background:var(--blue7);color:#fff;border-bottom-right-radius:4px}",
    ".msg time{display:block;font-size:10px;color:var(--muted);margin-top:4px;text-align:right}",
    ".msg a{color:var(--blue7)}.lead a{color:#fff}.lead time{color:#DCEBF5}",
    ".src{display:inline-flex;gap:6px;font-size:11px;color:var(--muted)!important;text-decoration:none;margin-top:4px;word-break:break-all}.src::before{content:'↗'}",
    ".typing{align-self:flex-start;background:#fff;border:1px solid var(--line);border-radius:16px;border-bottom-left-radius:4px;padding:12px 14px;display:flex;gap:4px}",
    ".typing i{width:6px;height:6px;border-radius:50%;background:var(--muted);animation:b 1.2s infinite}.typing i:nth-child(2){animation-delay:.2s}.typing i:nth-child(3){animation-delay:.4s}",
    "@keyframes b{0%,60%,100%{opacity:.25}30%{opacity:1}}",
    "@media (prefers-reduced-motion:reduce){.typing i{animation:none;opacity:.6}}",
    ".slots{align-self:flex-start;display:flex;flex-wrap:wrap;gap:6px;max-width:92%;margin-top:-4px}",
    ".slots button{font:inherit;font-size:13px;font-weight:600;color:var(--blue7);background:#fff;border:1.5px solid var(--blue5);border-radius:999px;padding:7px 12px;cursor:pointer;min-height:36px}",
    ".slots button:hover{background:var(--blue1)}.slots button:focus-visible{outline:2px solid var(--navy);outline-offset:2px}",
    ".slots button:disabled{opacity:.45;cursor:default;background:#fff}",
    ".meet{align-self:flex-start;max-width:86%;background:#E8F6EE;border:1px solid #B5E0C5;color:#14532D;border-radius:14px;padding:10px 13px;font-size:13px;line-height:1.45}",
    ".meet.off{background:#F1F5F9;border-color:#CBD5E1;color:#475569}",
    ".meet b{display:block;font-size:13.5px;margin-bottom:2px}.meet a{color:#14532D;font-weight:600}",
    ".fail{opacity:.55}",
    ".err{align-self:center;font-size:12px;color:#9B1C1C;background:#FDECEC;border-radius:10px;padding:6px 10px}",
    ".foot{border-top:1px solid var(--line);padding:10px 12px 8px;background:#fff}",
    "form{display:flex;gap:8px;align-items:flex-end;margin:0}",
    "textarea{flex:1;min-width:0;min-height:42px;max-height:120px;resize:none;border:1px solid var(--line);border-radius:21px;padding:10px 16px;font:14px/1.45 Montserrat,system-ui,sans-serif;color:var(--navy9);outline:none}",
    "textarea:focus{border-color:var(--blue5)}textarea::placeholder{color:#6b87a0}",
    ".send{width:42px;height:42px;flex:none;border-radius:50%;border:0;background:var(--navy);color:#fff;cursor:pointer;font-size:17px}",
    ".send:disabled{opacity:.5;cursor:default}",
    "button:focus-visible,textarea:focus-visible,a:focus-visible{outline:3px solid var(--blue5);outline-offset:2px}",
    ".legal{font-size:10.5px;color:var(--muted);margin:6px 4px 0;line-height:1.4}",
    ".demo{display:inline-flex;align-items:center;gap:6px;border:1px dashed #B7791F;background:#FFF8E6;color:#7A4B00;border-radius:50px;padding:3px 10px;font-size:10.5px}",
    ".demo b{font-size:9px;letter-spacing:.06em}",
    ".sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}",
    ".tg{display:flex;align-items:center;gap:8px;width:100%;margin:0 0 8px;padding:8px 12px;border:1px solid #cfe3f5;border-radius:12px;background:#f2f8fd;color:var(--blue7);font:600 13px/1.2 inherit;font-family:inherit;cursor:pointer;text-align:left}",
    ".tg[hidden]{display:none}.tg:hover{background:#e6f1fb}.tg:focus-visible{outline:2px solid var(--blue7);outline-offset:2px}.tg[disabled]{opacity:.6;cursor:wait}",
    ".tg svg{width:18px;height:18px;flex:none}.tg small{display:block;font-weight:400;color:#5b6b7b;font-size:11px;margin-top:2px}",
    ".chan{margin-left:6px}",
    "@media (max-width:640px){.panel{inset:0;width:auto;height:auto;border-radius:0}.launcher{right:16px;bottom:16px}.teaser{max-width:210px}}"
  ].join("\n");

  var host = document.createElement("div");
  host.id = "bw-chat-widget";
  document.body.appendChild(host);
  var root = host.attachShadow({ mode: "open" });
  root.innerHTML =
    "<style>" + CSS + "</style>" +
    '<div class="launcher">' +
    '<button class="teaser" type="button"><b>' + T.title + "</b>" + T.teaser + "</button>" +
    '<button class="fab" type="button" aria-label="' + T.open + '"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M4 5h16v11H9l-5 4z" stroke-linejoin="round"/></svg></button>' +
    "</div>" +
    '<section class="panel" role="dialog" aria-label="' + T.dialog + '" hidden>' +
    '<div class="head"><div class="ava" aria-hidden="true">BW</div><div class="ttl"><strong>' + T.title + "</strong><span>" + T.status + "</span></div>" +
    '<button class="x" type="button" aria-label="' + T.close + '">×</button></div>' +
    '<div class="body" aria-live="polite"></div>' +
    '<div class="foot"><button class="tg" type="button" hidden><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="12" fill="#2AABEE"/><path d="M5.5 11.8l11-4.3c.5-.2 1 .1.8.9l-1.9 8.8c-.1.6-.5.8-1 .5l-2.9-2.1-1.4 1.3c-.2.2-.3.3-.6.3l.2-2.9 5.3-4.8c.2-.2 0-.3-.3-.1l-6.6 4.1-2.8-.9c-.6-.2-.6-.6.2-.8z" fill="#fff"/></svg><span>' + T.tg + "<small>" + T.tgHint + '</small></span></button><form><label class="sr" for="t">' + T.label + '</label><textarea id="t" rows="1" maxlength="4000" placeholder="' + T.placeholder + '"></textarea>' +
    '<button class="send" type="submit" aria-label="' + T.send + '">↑</button></form>' +
    '<p class="legal">' + T.legal + "</p>" +
    '<p class="legal"><span class="demo"><b>DEMO</b>Demo by Maria Ivanova, not an official Blue White product</span></p></div>' +
    "</section>";

  var $ = function (s) { return root.querySelector(s); };
  var launcher = $(".launcher"), panel = $(".panel"), body = $(".body"), form = $("form"), ta = $("textarea"), btn = $(".send");
  var loaded = false, busy = false, tg = $(".tg"), seen = {};

  // ---------- лента держится за низ, даже когда меняется высота (шрифты, кнопка Telegram, поле ввода)
  var stick = true, tall = 0;
  function bottom() { stick = true; body.scrollTop = body.scrollHeight; }
  body.addEventListener("scroll", function () {
    if (body.clientHeight !== tall) return;  // сдвинулась высота окна, а не человек: решит ResizeObserver
    stick = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
  });
  if (window.ResizeObserver) new ResizeObserver(function () { tall = body.clientHeight; if (stick) bottom(); }).observe(body);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { if (stick) bottom(); });
  function who(human) { $(".ttl span").textContent = human ? T.human : T.status; }

  // ---------- продолжить в Telegram: одноразовая ссылка на 15 минут
  tg.addEventListener("click", function () {
    if (tg.disabled) return;
    tg.disabled = true;
    var win = window.open("", "_blank");  // открываем сразу, иначе браузер заблокирует всплывающее окно
    fetch(API + "/api/handoff/telegram", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ session_id: SID }) })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) { if (win) win.location = d.url; else location.href = d.url; })
      .catch(function () { if (win) win.close(); note("err", T.tgFail); })
      .then(function () { tg.disabled = false; });
  });

  // ---------- safe rendering: escape first, then a tiny markdown subset
  function esc(s) { return s.replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function inline(s) {
    return esc(s)
      .replace(/\d+(?:[ \u00a0]\d{3})*(?:[–-]\d+(?:[ \u00a0]\d{3})*)? €/g, function (m) { return '<span style="white-space:nowrap">' + m + "</span>"; })  // сумма не рвётся между строк
      .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
      .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, function (m, pre, url) {
        var clean = url.replace(/[.,;:!?]+$/, ""), tail = url.slice(clean.length);
        return pre + '<a href="' + clean + '" target="_blank" rel="noopener noreferrer">' + clean.replace(/^https?:\/\//, "") + "</a>" + tail;
      });
  }
  function render(text) {
    var out = [], list = null;
    text.split(/\n/).forEach(function (raw) {
      var line = raw.trim();
      var src = line.match(/^(?:Источник|Source|Avots)\s*:\s*(https?:\/\/\S+)$/i);
      if (src) {
        if (list) { out.push("<ul>" + list.join("") + "</ul>"); list = null; }
        var u = src[1].replace(/[.,;]+$/, "");
        out.push('<a class="src" href="' + esc(u) + '" target="_blank" rel="noopener noreferrer">' + esc(u.replace(/^https?:\/\//, "").replace(/\/$/, "")) + "</a>");
        return;
      }
      var li = line.match(/^[-•*]\s+(.*)$/);
      if (li) { (list = list || []).push("<li>" + inline(li[1]) + "</li>"); return; }
      if (list) { out.push("<ul>" + list.join("") + "</ul>"); list = null; }
      if (line) out.push("<p>" + inline(line) + "</p>");
    });
    if (list) out.push("<ul>" + list.join("") + "</ul>");
    return out.join("");
  }
  function hhmm(d) { return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2); }
  function add(dir, text, at, chan, by) {
    var el = document.createElement("div");
    el.className = "msg " + (dir === "in" ? "lead" : "bot");
    var tag = chan && chan !== "web" ? '<span class="chan">' + (chan === "telegram" ? T.tgLabel : esc(chan)) + "</span>" : "";
    if (by === "manager") tag = '<span class="chan">' + T.manager + "</span>" + tag;
    el.innerHTML = (dir === "in" ? "<p>" + esc(text).replace(/\n/g, "<br>") + "</p>" : render(text)) + "<time>" + hhmm(at || new Date()) + tag + "</time>";
    body.appendChild(el);
    bottom();
    return el;
  }
  function slots(list) {
    body.querySelectorAll(".slots button").forEach(function (b) { b.disabled = true; });  // старые кнопки гаснут
    if (!list || !list.length) return;
    var box = note("slots", "");
    box.setAttribute("role", "group"); box.setAttribute("aria-label", T.pick);
    list.forEach(function (s) {
      var b = document.createElement("button");
      b.type = "button"; b.textContent = s.label;
      b.addEventListener("click", function () { if (busy) return; ta.value = s.label; form.requestSubmit(); });
      box.appendChild(b);
    });
    bottom();  // кнопки добавлены после сообщения: докрутить, чтобы их было видно
  }
  function meeting(m) {
    if (!m) return;
    if (m.off) { note("meet off", "<b>" + T.off + "</b><s>" + esc(m.label) + "</s>"); return; }
    note("meet", "<b>✓ " + T.booked + "</b>" + esc(m.label) +
      (m.url ? '<br><a href="' + esc(m.url) + '" target="_blank" rel="noopener noreferrer">' + T.video + " ↗</a>" : "") +
      "<br>" + T.invite);
  }
  function note(cls, html) {
    var el = document.createElement("div"); el.className = cls; el.innerHTML = html;
    body.appendChild(el); bottom(); return el;
  }

  function history() {
    return fetch(API + "/api/history", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ session_id: SID }) })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); });
  }

  var dayShown = "";
  function day(at) {  // разделитель, когда меняется дата: вчерашняя переписка не под словом «Сегодня»
    var d = at || new Date(), key = d.toDateString();
    if (key === dayShown) return;
    dayShown = key;
    note("day", (key === new Date().toDateString() ? T.today + ", " : "") +
      d.toLocaleDateString({ en: "en-GB", lv: "lv-LV", ru: "ru-RU" }[LANG], { day: "numeric", month: "long" }));
  }
  function show(m) {
    seen[m.id] = 1; day(new Date(m.at)); add(m.direction, m.text, new Date(m.at), m.channel, m.by);
    if (m.direction === "out") { slots(m.slots); meeting(m.meeting); }
  }
  var cards = "";  // какие встречи сейчас отменены: изменилось -> перерисовать
  function offs(msgs) { return msgs.filter(function (m) { return m.meeting && m.meeting.off; }).map(function (m) { return m.id; }).join(); }
  function draw(msgs) {
    msgs.forEach(show);
    cards = offs(msgs);
    if (msgs[msgs.length - 1].direction === "in") slots(null);  // на старые кнопки уже ответили
  }

  function load() {
    if (loaded) return;
    loaded = true;
    history().then(function (d) {
      var msgs = (d && d.messages) || [];
      who(d && d.human);
      if (!msgs.length) { day(); add("out", T.greeting); return; }
      draw(msgs);
      if (msgs.some(function (m) { return m.direction === "in"; })) tg.hidden = false;
    }).catch(function () { day(); add("out", T.greeting); });
  }

  // ---------- ответ менеджера и всё, что пришло без нашего вопроса
  function poll() {
    if (busy || panel.hidden || document.hidden) return;
    history().then(function (d) {
      if (busy) return;  // ответ на наш вопрос уже в пути: заберём в следующий раз
      who(d && d.human);
      if (failed && d.messages.some(function (m) { return m.key === failed.key; })) {  // на самом деле дошло
        if (ta.value.trim() === failed.text) { ta.value = ""; grow(); }
        failed.el.remove(); clearErr(); failed = null;
      }
      var msgs = (d && d.messages) || [], lastSeen = -1;
      msgs.forEach(function (m, i) { if (seen[m.id]) lastSeen = i; });
      var fresh = msgs.filter(function (m) { return !seen[m.id] && !m.greeting; });
      // Разговоры склеились (новое встало в середину) или встречу отменили: рисуем ленту заново, по порядку.
      // Своё сообщение, номер которого не вернулся, тоже сюда: так оно не появится дважды.
      var again = fresh.some(function (m) { return msgs.indexOf(m) < lastSeen || (m.direction === "in" && m.channel === "web"); });
      if (msgs.length && (again || offs(msgs) !== cards)) { body.textContent = ""; dayShown = ""; draw(msgs); return; }
      fresh.forEach(show);
    }).catch(function () {});
  }
  // Вебсокет только говорит «есть новое», сообщения берём обычным запросом. Нет связи: опрос, как раньше.
  var sock = null, up = false, wait = 1000;
  function hello() { if (up) sock.send(JSON.stringify({ sid: SID })); }
  function connect() {
    if (sock) return;
    try { sock = new WebSocket((API || location.origin).replace(/^http/, "ws") + "/api/live"); } catch (e) { return; }
    sock.onopen = function () { up = true; wait = 1000; hello(); };
    sock.onmessage = poll;
    sock.onclose = function () { sock = null; up = false; if (!panel.hidden) setTimeout(connect, wait); wait = Math.min(wait * 2, 30000); };
  }
  setInterval(function () { if (!up) { poll(); if (!panel.hidden) connect(); } }, 4000);
  setInterval(poll, 60000);
  document.addEventListener("visibilitychange", poll);

  function open() {
    launcher.hidden = true; panel.hidden = false; load(); connect();
    setTimeout(function () { ta.focus(); }, 30);
  }
  function close() { panel.hidden = true; launcher.hidden = false; $(".fab").focus(); }
  $(".fab").addEventListener("click", open);
  $(".teaser").addEventListener("click", open);
  $(".x").addEventListener("click", close);
  root.addEventListener("keydown", function (e) { if (e.key === "Escape" && !panel.hidden) close(); });

  function grow() { ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, 120) + "px"; }
  ta.addEventListener("input", grow);
  ta.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); form.requestSubmit(); }
  });

  var failed = null;  // последняя неудачная отправка: её повтор не должен стать вторым сообщением
  function clearErr() { body.querySelectorAll(".err").forEach(function (e) { e.remove(); }); }
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var text = ta.value.trim();
    if (!text || busy) return;
    busy = true; btn.disabled = true;
    clearErr();
    var send = failed && failed.text === text ? failed : { text: text, key: rnd(12) };  // повтор = та же отправка
    if (failed) failed.el.remove();
    failed = null;
    day(); send.el = add("in", text);
    body.querySelectorAll(".slots button").forEach(function (b) { b.disabled = true; });
    ta.value = ""; grow();
    var typing = note("typing", '<span class="sr">' + T.typing + "</span><i></i><i></i><i></i>");
    fetch(API + "/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: SID, text: text, key: send.key })
    }).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    }).then(function (d) {
      typing.remove(); tg.hidden = false; who(d.human);
      (d.ids || []).forEach(function (id) { seen[id] = 1; });
      if (!d.reply) return;  // разговор ведёт менеджер: его ответ придёт через poll
      add("out", d.reply); slots(d.slots); meeting(d.meeting);
    }).catch(function () {
      typing.remove(); failed = send; send.el.classList.add("fail"); ta.value = text; grow();
      note("err", T.error).setAttribute("role", "alert"); bottom();
    }).finally(function () { busy = false; btn.disabled = false; ta.focus(); hello(); poll(); });  // после первого сообщения у разговора появился лид
  });

  if (location.hash === "#chat") open();
})();
