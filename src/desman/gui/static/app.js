"use strict";

const $ = id => document.getElementById(id);
for (const id of ["prompt", "pending"]) {
  $(id).addEventListener("submit", event => event.preventDefault());
}

function readSession() {
  const fragment = location.hash.slice(1);
  if (fragment) {
    try { sessionStorage.setItem("desman-session", fragment); } catch {}
    history.replaceState(null, "", "/");
    return fragment;
  }
  try { return sessionStorage.getItem("desman-session"); } catch { return null; }
}

const session = readSession();
let sessionRejected = false;
let panelsTimer = null;
let words = {};
let after = 0;
let state = 0;
let promptId = null;
let pendingId = null;
let transcriptVersion = null;
let ended = false;
let sending = false;
let lineOpen = false;
let canAttach = false;
let attaching = false;
let attachmentList = "";
let terminalOpen = false;
// The person just sent a line: its output is shown even if they had scrolled up. Set before
// the answer is posted (its output may come back first) and kept only for a few seconds.
let followUntil = 0;
const FOLLOW_MS = 5000;
let shownSession = null;
let currentSession = null;
const expanded = new Set();

function text(tag, value, parent) {
  const node = document.createElement(tag);
  node.textContent = value;
  parent.append(node);
  return node;
}

// Linkify text nodes only; Rich HTML has already been escaped by the server.
// An address in prose ends before closing punctuation: "(https://a.b/c)." links a.b/c, while
// a bracket the address opened itself (wiki/Foo_(bar)) stays part of it.
function linkEnd(url) {
  for (;;) {
    const last = url.at(-1);
    if (".,;:!?。，、；：！？」』".includes(last)) url = url.slice(0, -1);
    else if (last === ")" && url.split("(").length < url.split(")").length) url = url.slice(0, -1);
    else if (last === "）" && url.split("（").length < url.split("）").length) url = url.slice(0, -1);
    else return url;
  }
}

function linkify(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) {
    if (!walker.currentNode.parentElement.closest("a")) {
      nodes.push(walker.currentNode);
    }
  }
  for (const node of nodes) {
    const regex = /https?:\/\/[^\s<>"']+/g;
    let match;
    let last = 0;
    const fragment = document.createDocumentFragment();
    while ((match = regex.exec(node.data))) {
      const url = linkEnd(match[0]);
      regex.lastIndex = match.index + url.length;
      fragment.append(document.createTextNode(node.data.slice(last, match.index)));
      const a = document.createElement("a");
      a.href = url;
      a.textContent = url;
      a.rel = "noopener noreferrer";
      a.target = "_blank";
      fragment.append(a);
      last = regex.lastIndex;
    }
    if (last) {
      fragment.append(document.createTextNode(node.data.slice(last)));
      node.replaceWith(fragment);
    }
  }
}

function rich(target, html) {
  target.innerHTML = html;
  linkify(target);
}

// A line icon in the text colour, so it matches the other buttons (an emoji has its own colours).
function lineIcon(d) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", d);
  svg.append(path);
  return svg;
}
const clipIcon = () => lineIcon("M21 11.5l-8.6 8.6a5.5 5.5 0 0 1-7.8-7.8l8.6-8.6a3.7 3.7 0 0 1 5.2 5.2l-8.6 8.6a1.8 1.8 0 0 1-2.6-2.6l7.9-7.9");
const micIcon = () => lineIcon("M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3zM5 11a7 7 0 0 0 14 0M12 18v3");

function button(parent, label, action) {
  const b = text("button", label, parent);
  b.type = "button";
  b.addEventListener("click", action);
  return b;
}

// One searchable picker for models, providers, keys, scopes and settings fields.
let openPicker = null;
let pickerSerial = 0;
function picker(parent, label, options = [], current = "") {
  const root = text("div", "", parent); root.className = "picker"; root.dataset.picker = "true";
  const title = text("span", label, root); title.id = `picker-label-${++pickerSerial}`;
  const trigger = button(root, "", () => root.open ? close() : show());
  trigger.setAttribute("role", "combobox"); trigger.setAttribute("aria-haspopup", "listbox");
  trigger.setAttribute("aria-labelledby", title.id); trigger.setAttribute("aria-expanded", "false");
  const panel = text("div", "", root); panel.className = "picker-panel"; panel.hidden = true;
  const search = document.createElement("input"); search.type = "search"; search.placeholder = words.search;
  search.setAttribute("aria-label", words.search); search.setAttribute("role", "combobox"); search.setAttribute("aria-autocomplete", "list");
  panel.append(search);
  const list = text("div", "", panel); list.id = `picker-list-${pickerSerial}`; list.setAttribute("role", "listbox");
  list.setAttribute("aria-labelledby", title.id);
  for (const input of [trigger, search]) input.setAttribute("aria-controls", list.id);
  let value = current, all = options, matches = [], index = -1;
  function active() {
    [...list.querySelectorAll("[role=option]")].forEach((node, i) => {
      node.classList.toggle("selected", i === index);
      if (i === index) { search.setAttribute("aria-activedescendant", node.id); node.scrollIntoView?.({block: "nearest"}); }
    });
    if (index < 0) search.removeAttribute("aria-activedescendant");
  }
  function choose(option) {
    if (option.disabled) return;
    root.value = option.value;
    close(); trigger.focus({preventScroll: true});
    root.dispatchEvent(new Event("change", {bubbles: true}));
  }
  function render() {
    // Every word of the query, in any order: "qwen 32b" finds "Qwen2.5-32B-Instruct".
    const terms = search.value.toLocaleLowerCase().split(/\s+/).filter(Boolean);
    matches = all.filter(o => { const t = `${o.label} ${o.hint || ""}`.toLocaleLowerCase(); return terms.every(w => t.includes(w)); });
    list.replaceChildren(); let group;
    for (const [i, option] of matches.entries()) {
      if (option.group && option.group !== group) { text("strong", option.group, list).className = "picker-group"; group = option.group; }
      const node = button(list, "", () => choose(option)); node.id = `${list.id}-${i}`;
      node.setAttribute("role", "option"); node.setAttribute("aria-selected", String(value === option.value));
      node.setAttribute("aria-disabled", String(!!option.disabled)); node.tabIndex = -1;
      text("span", option.label, node);
      if (option.hint) text("small", option.hint, node);
    }
    index = -1; active();
  }
  function close() {
    panel.hidden = true; root.open = false;
    trigger.setAttribute("aria-expanded", "false"); search.setAttribute("aria-expanded", "false");
    if (openPicker === root) openPicker = null;
  }
  function show() {
    openPicker?.close(); openPicker = root; root.open = true;
    panel.hidden = false; search.value = "";
    trigger.setAttribute("aria-expanded", "true"); search.setAttribute("aria-expanded", "true");
    render(); position(); search.focus(); root.onopen?.(); root.onsearch?.("");
  }
  function keys(e) {
    if (["ArrowDown", "ArrowUp"].includes(e.key)) {
      e.preventDefault(); if (!root.open) show();
      const delta = e.key === "ArrowDown" ? 1 : -1;
      for (let n = 0; n < matches.length; n++) {
        index = (index + delta + matches.length) % matches.length;
        if (!matches[index].disabled) break;
      }
      active();
    } else if (e.key === "Enter" && root.open) {
      e.preventDefault(); if (index >= 0) choose(matches[index]);
    } else if (e.key === "Escape" && root.open) {
      e.preventDefault(); e.stopPropagation(); close(); trigger.focus();
    } else if (e.key === "Tab") close();
  }
  trigger.addEventListener("keydown", keys); search.addEventListener("keydown", keys);
  search.addEventListener("change", e => e.stopPropagation());
  search.addEventListener("input", () => { render(); root.onsearch?.(search.value); });
  Object.defineProperty(root, "value", {get: () => value, set: next => {
    value = next ?? ""; trigger.textContent = all.find(o => o.value === value)?.label || value || words.auto;
  }});
  root.setOptions = next => { all = next; root.value = value; if (root.open) render(); };
  function position() {
    if (!trigger.getBoundingClientRect) return;
    const rect = trigger.getBoundingClientRect();
    const width = Math.min(Math.max(rect.width, 280), innerWidth - 16);
    panel.style.width = `${width}px`;
    panel.style.left = `${Math.max(8, Math.min(rect.left, innerWidth - width - 8))}px`;
    const below = innerHeight - rect.bottom;
    panel.style.top = below >= 200 ? `${rect.bottom + 4}px` : "auto";
    panel.style.bottom = below >= 200 ? "auto" : `${innerHeight - rect.top + 4}px`;
  }
  root.position = position;
  root.close = close; root.checkValidity = () => true; root.value = current;
  return root;
}
document.addEventListener("pointerdown", e => { if (openPicker && !openPicker.contains(e.target)) openPicker.close(); });
document.addEventListener("scroll", () => openPicker?.position(), true);
globalThis.addEventListener?.("resize", () => openPicker?.position());
function preserveEditor(root) {
  return !!root.querySelector('.module-editor:not([hidden])') ||
    !!(openPicker && root.contains(openPicker)) ||
    !!document.activeElement?.closest?.('.picker') && root.contains(document.activeElement);
}

// Shared source/model editor. Only fingerprints and model labels leave this component.
function rolePickers(parent, role, chosen, fingerprint) {
  const providers = role.providers || [];
  const sources = [{value: "", label: words.auto}];
  for (const p of providers) {
    for (const k of p.keys) sources.push({value: k.fingerprint, label: `${p.name} · ${k.label}`, provider: p});
    if (p.id === "ollama") sources.push({value: "ollama", label: "Ollama", provider: p});
  }
  const provider = picker(parent, words.source, sources);
  const model = picker(parent, words.model);
  // Existing action contracts receive the selected source's fingerprint.
  const key = {get value() { return provider.value === "ollama" ? "" : provider.value; }};
  const note = text("small", "", parent); note.className = "model-note";
  let generation = 0, searchTimer, localChoices = [], previousModel = chosen || "";
  // Auto stays Auto for a key (the router asks that key's provider first); Auto with the
  // Ollama source means Ollama's own default model, so the choice stays on the machine.
  Object.defineProperty(model, "requestValue", {get: () => model.value ||
    (provider.value === "ollama" ? sources.find(s => s.value === "ollama")?.provider?.models?.[0] || "" : "")});
  function fill(preferred = "", rows = null) {
    const p = sources.find(s => s.value === provider.value)?.provider;
    const models = rows || (p?.models || []).map(m => ({value: m, label: m.slice(m.indexOf("/") + 1)}));
    if (preferred && !models.some(m => m.value === preferred)) models.push({value: preferred, label: preferred.slice(preferred.indexOf("/") + 1)});
    model.setOptions([{value: "", label: words.auto}, ...models.map(m => ({...m, label: m.label + (m.known ? ` · ${words.known}` : "")}))]);
    model.value = preferred;
  }
  async function load(query = "") {
    const source = sources.find(s => s.value === provider.value);
    const p = source?.provider;
    if (!p) return;
    const current = ++generation;
    try {
      const url = p.id === "ollama" ? `/local-models?q=${encodeURIComponent(query)}${query ? "" : "&installed=1"}` : `/source-models?provider=${encodeURIComponent(p.id)}&fingerprint=${encodeURIComponent(source.value)}`;
      const response = await api(url);
      if (!response.ok || current !== generation) return;
      const data = await response.json();
      if (current !== generation) return;
      localChoices = p.id === "ollama" ? data.options || [] : [];
      const rows = p.id === "ollama" ? localChoices.map(m => ({...m, value: m.downloaded ? `ollama/${m.value}` : `hf:${m.value}`})) : data.models;
      fill(model.value, rows);
      note.textContent = data.note || (data.notes || []).join(" · ");
    } catch {}
  }
  function set(modelValue, keyValue) {
    ++generation; previousModel = modelValue || "";
    const pid = modelValue?.split("/", 1)[0];
    provider.value = pid === "ollama" ? "ollama" : keyValue || "";
    if (pid === "ollama" && !sources.some(s => s.value === "ollama")) { sources.push({value: "ollama", label: "Ollama", provider: {id: "ollama", models: [modelValue]}}); provider.setOptions(sources); }
    if (keyValue && !sources.some(s => s.value === keyValue)) {
      sources.push({value: keyValue, label: words.missing}); provider.setOptions(sources);
    }
    fill(modelValue || "");
  }
  provider.onchange = () => { fill(); note.textContent = ""; load(); };
  provider.onopen = async () => {
    if (sources.some(s => s.value === "ollama")) return;
    try {
      const response = await api("/local-models?installed=1");
      if (!response.ok) return;
      const data = await response.json();
      if (!(data.options || []).some(m => m.downloaded)) return;
      const p = {id: "ollama", models: data.options.filter(m => m.downloaded).map(m => `ollama/${m.value}`)};
      sources.push({value: "ollama", label: "Ollama", provider: p}); provider.setOptions(sources);
    } catch {}
  };
  model.onopen = () => load();
  model.onsearch = query => {
    if (provider.value !== "ollama") return;
    clearTimeout(searchTimer); searchTimer = setTimeout(() => load(query), 300);
  };
  model.onchange = event => {
    if (model.value.startsWith("hf:")) {
      event.stopImmediatePropagation();
      const name = model.value.slice(3); model.value = previousModel;
      if (lineOpen && !sending && !settingsPending) {
        const id = crypto.randomUUID();
        act({type: "settings", id, change: {section: "models", operation: "add", model: name, server: "ollama"}});
      }
    } else previousModel = model.value;
  };
  set(chosen, fingerprint);
  return {provider, model, key, set};
}

function rejectSession() {
  sessionRejected = true;
  clearInterval(panelsTimer);
  clearInterval(settingsTimer);
  clearInterval(operatorTimer);
  const message = words.reopen || "Open the address printed in the terminal that started DESMAN again.";
  $("status").textContent = message;
  if (operatorOpen) $("settings-result").textContent = message;
}

async function api(path, options = {}) {
  if (!session || sessionRejected) throw new Error();
  const headers = new Headers(options.headers);
  headers.set("X-Desman-Session", session);
  const response = await fetch(path, {...options, headers});
  if (response.status === 401) rejectSession();
  return response;
}

async function post(path, body) {
  return api(path, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
}

async function editAttachments(prompt, files, remove = null) {
  if (!canAttach || attaching || sending || prompt !== promptId) return;
  attaching = true;
  updateActions();
  const errors = [];
  try {
    for (const file of remove ? [null] : files) {
      if (file && file.size > Number(words.max_attachment_bytes)) {
        errors.push(words.attachment_too_large.replace("{file}", () => file.name));
        continue;
      }
      const headers = {"X-Desman-Prompt": String(prompt)};
      if (remove) headers["X-Desman-File"] = remove;
      else headers["X-Desman-Filename"] = encodeURIComponent(file.name);
      const response = await api(remove ? "/detach" : "/attach", {
        method: "POST", headers, body: file,
      });
      if (!response.ok) {
        const reply = await response.json().catch(() => ({}));
        errors.push(reply.error || words.attachment_failed);
      }
    }
  } catch {
    errors.push(words.attachment_failed);
  } finally {
    attaching = false;
    $("attachment-error").textContent = errors.join("\n");
    updateActions();
  }
}

function showAttachments(files, prompt) {
  const list = $("attached-files");
  const key = JSON.stringify([prompt, words.lang, files]);
  if (key === attachmentList) return;
  attachmentList = key;
  list.replaceChildren();
  list.hidden = !files.length;
  list.setAttribute("aria-label", words.attached_files);
  for (const file of files) {
    const item = text("li", file.name, list);
    const remove = button(item, "×", () => editAttachments(prompt, [], file.id));
    remove.dataset.attachment = "true";
    const label = words.remove_attachment.replace("{file}", () => file.name);
    remove.title = label;
    remove.setAttribute("aria-label", label);
  }
  updateActions();
}

// Windows reflect server prompts; only the server validates and applies answers.
async function answer(p, value, cancel = false) {
  if (sending || (attaching && p.kind === "line")) return;
  sending = true;
  try {
    const body = cancel ? {id: p.id, cancel: true} : {id: p.id, value};
    if (!cancel && p.kind === "line") followUntil = Date.now() + FOLLOW_MS;
    const response = await post("/answer", body);
    if (!response.ok) { followUntil = 0; throw new Error(); }
    if (pendingId === p.id) {
      $("pending").replaceChildren();
      pendingId = null;
    }
    if (promptId === p.id) {
      lineOpen = false;
      updateActions();
      $("prompt").replaceChildren();
      promptId = null;
    }
  } catch {
    if (!ended && !sessionRejected && !uninstallPending) $("status").textContent = words.invalid;
  } finally {
    sending = false;
  }
}

function showPrompt(p, pending = false) {
  const target = pending ? "pending" : "prompt";
  let shownId = pending ? pendingId : promptId;
  if (!pending) lineOpen = !!p && p.kind === "line";
  if (!pending) document.body.classList.toggle("settings-prompt", !!p && p.kind !== "line");
  updateActions();
  if (!p) {
    $(target).replaceChildren();
    if (pending) pendingId = null; else promptId = null;
    return;
  }
  if (p.id === shownId) return;
  if (!pending) $("attachment-error").textContent = "";
  if (pending) pendingId = p.id; else promptId = p.id;
  const form = $(target);
  form.replaceChildren();
  form.classList.toggle("line-prompt", p.kind === "line");
  if (p.question) text("h2", p.question, form);
  let input;
  if (p.kind === "select" || p.kind === "checkbox") {
    let index = 0;
    const checked = [];
    for (const item of p.items) {
      if ("heading" in item) {
        text("h2", item.heading, form);
        continue;
      }
      const i = index++;
      if (p.kind === "select") {
        const b = button(form, item.label, () => answer(p, i));
        b.className = "choice";
        if (item.hint) text("small", item.hint, b);
      } else {
        const label = text("label", "", form);
        const tick = document.createElement("input");
        tick.type = "checkbox";
        tick.checked = (p.default || []).includes(i);
        label.append(tick);
        label.append(document.createTextNode(item.label));
        if (item.hint) text("small", item.hint, label);
        checked.push(tick);
      }
    }
    if (p.kind === "checkbox") {
      button(form, words.ok, () => answer(p, checked.flatMap((c, i) => c.checked ? [i] : [])));
    }
  } else if (p.kind === "confirm") {
    button(form, words.yes, () => answer(p, true));
    button(form, words.no, () => answer(p, false));
  } else {
    input = document.createElement(p.kind === "line" ? "textarea" : "input");
    if (p.kind === "secret") {
      input.type = "password";
      input.autocomplete = "off";
    } else {
      input.value = p.default || "";
    }
    input.maxLength = 20000;
    input.setAttribute("aria-label", p.question || "DESMAN");
    if (p.kind === "line") {
      input.rows = 1;
      input.placeholder = terminalOpen ? words.terminal_input : words.answer;
    }
    form.append(input);
    const submit = () => {
      const value = input.value;
      if (p.kind === "secret") input.value = "";
      answer(p, value);
    };
    let complete = () => false;
    input.addEventListener("keydown", e => {
      if (complete(e)) return;
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        submit();
      }
    });
    const send = button(form, p.kind === "line" ? "↑" : words.send, () => {
      // Judged by the line as it is now: code may have filled it since the last update.
      if (p.kind === "line" && busyNow && !input.value.trim()) { void post("/stop", {}); return; }
      submit();
    });
    send.title = words.send;
    send.setAttribute("aria-label", words.send);
    if (p.kind === "line") {
      lineSend = send;
      lineInput = input;
      const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (Recognition) {
        // Browser speech recognition: nothing is sent to DESMAN until the person presses send.
        let heard = null;
        const mic = button(form, "", () => {
          if (heard) { heard.stop(); return; }
          heard = new Recognition();
          heard.lang = words.lang;
          heard.interimResults = false;
          heard.onresult = ev => {
            if (!input.isConnected) { heard.abort(); return; }  // the prompt was replaced
            const said = Array.from(ev.results).map(r => r[0].transcript).join(" ").trim();
            if (said) input.value = (input.value ? input.value + " " : "") + said;
            updateSend();
          };
          heard.onerror = ev => { mic.title = `${words.voice}: ${ev.error}`; };
          heard.onend = () => { heard = null; mic.classList.remove("on"); };
          mic.classList.add("on");
          try { heard.start(); } catch (err) { heard = null; mic.classList.remove("on"); mic.title = `${words.voice}: ${err.name}`; }
        });
        mic.className = "mic";
        mic.append(micIcon());
        send.before(mic);
        mic.title = words.voice;
        mic.setAttribute("aria-label", words.voice);
      }
      input.addEventListener("input", updateSend);
      updateSend();
      if (Object.hasOwn(p.commands || {}, "/file")) {
        const picker = document.createElement("input");
        picker.type = "file";
        picker.multiple = true;
        picker.hidden = true;
        picker.setAttribute("aria-label", words.attach_files);
        const attach = button(form, "", () => picker.click());
        attach.classList.add("attach");
        attach.append(clipIcon());
        attach.dataset.attachment = "true";
        attach.title = words.attach_files;
        attach.setAttribute("aria-label", words.attach_files);
        send.before(attach);
        form.append(picker);
        picker.onchange = () => {
          const files = Array.from(picker.files);
          picker.value = "";
          void editAttachments(p.id, files);
        };
      }
      const suggestions = text("div", "", form);
      suggestions.id = "suggestions";
      const resize = () => {
        input.rows = 1;
        const height = parseFloat(getComputedStyle(input).lineHeight);
        input.rows = Math.min(8, Math.max(1, Math.ceil((input.scrollHeight - 24) / height)));
      };
      input.addEventListener("input", resize);
      resize();
      let matches = [];
      let selected = -1;
      const close = () => { matches = []; selected = -1; suggestions.replaceChildren(); };
      const choose = name => { input.value = name; resize(); close(); updateSend(); input.focus(); };
      const draw = () => {
        suggestions.replaceChildren();
        matches.forEach(([name, hint], i) => {
          const b = button(suggestions, "", () => choose(name));
          text("span", name, b).className = "command-name";
          text("span", hint, b).className = "command-hint";
          b.classList.toggle("selected", i === selected);
          if (i === selected) b.scrollIntoView({block: "nearest"});
        });
      };
      input.addEventListener("input", () => {
        const value = input.value.toLowerCase();
        const bare = terminalOpen && value.length > 0 && !/^[!/]|\s/.test(value);
        const commands = Object.entries(p.commands || {}).sort((a, b) =>
          Number(a[0].includes(" ")) - Number(b[0].includes(" ")) || a[0].localeCompare(b[0]));
        matches = bare ?
          commands.filter(([name]) => name.startsWith("!"))
            .map(([name, hint]) => [name.slice(1), hint])
            .filter(([name]) => name.startsWith(value)) :
          (value.startsWith("!") || (value.startsWith("/") && !/\s/.test(value))) ?
            commands.filter(([name]) => name.startsWith(value)) : [];
        selected = -1;
        draw();
      });
      complete = e => {
        if (!matches.length || e.isComposing) return false;
        if (e.key === "Escape") { close(); e.preventDefault(); return true; }
        if (e.key === "ArrowDown" || e.key === "ArrowUp") {
          selected = selected < 0 ? (e.key === "ArrowDown" ? 0 : matches.length - 1) :
            (selected + (e.key === "ArrowDown" ? 1 : -1) + matches.length) % matches.length;
          draw(); e.preventDefault(); return true;
        }
        if (e.key === "Tab") {
          selected = selected < 0 ? (e.shiftKey ? matches.length - 1 : 0) :
            (selected + (e.shiftKey ? -1 : 1) + matches.length) % matches.length;
          input.value = matches[selected][0]; resize(); draw(); updateSend();
          e.preventDefault(); return true;
        }
        return false;
      };
    }
    if (p.kind === "line" && !$("settings-window").hidden) {
      $("settings-dialog").focus({preventScroll: true});
    } else input.focus();
  }
  if (p.kind !== "line") button(form, p.kind === "confirm" && p.later ? words.later : words.cancel, () => {
    if (input && p.kind === "secret") input.value = "";
    answer(p, null, true);
  });
  // Enter on the handover window means "later", as its question says: focus that button.
  if (p.kind !== "line" && !input) {
    const buttons = form.querySelectorAll("button");
    (p.kind === "confirm" && p.later ? buttons[buttons.length - 1] : buttons[0])
      ?.focus({preventScroll: true});
  }
}

// While DESMAN answers, the send button of an empty line stops it, as in other chat apps;
// typed text turns it back into send (the message waits for its turn).
let busyNow = false;
let lineSend = null;
let lineInput = null;

function updateSend() {
  if (!lineSend?.isConnected) return;
  const stop = busyNow && !lineInput.value.trim();
  lineSend.textContent = stop ? "" : "↑";
  if (stop) {
    const square = text("span", "", lineSend);
    square.className = "stop-square";
  }
  lineSend.classList.toggle("stop-send", stop);
  lineSend.dataset.stop = stop ? "true" : "";
  lineSend.title = stop ? words.stop : words.send;
  lineSend.setAttribute("aria-label", lineSend.title);
  // A draft typed during an answer keeps the separate Stop in view.
  $("stop").hidden = !busyNow || stop;
}

function copyIcon() {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  for (const [x, y] of [[8, 8], [4, 4]]) {
    const rect = document.createElementNS(ns, "rect");
    rect.setAttribute("x", x); rect.setAttribute("y", y);
    rect.setAttribute("width", 12); rect.setAttribute("height", 12); rect.setAttribute("rx", 2);
    svg.append(rect);
  }
  return svg;
}

async function copyText(value, b) {
  try {
    await navigator.clipboard.writeText(value);
  } catch {
    const area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "");
    area.className = "copy-buffer";
    document.body.append(area);
    area.select();
    const copied = document.execCommand("copy");
    area.remove();
    if (!copied) return;  // nothing reached the clipboard: no "Copied"
  }
  b.classList.add("copied");
  b.title = words.copied;
  setTimeout(() => { b.classList.remove("copied"); b.title = words.copy; }, 1500);
}

// One transcript entry: a person's message or DESMAN's reply gets a copy button under it.
function transcriptEntry(parent, html, meta) {
  const node = text("div", "", parent);
  if (!meta) {
    rich(node, html);
    return;
  }
  node.className = meta.role === "user" ? "entry entry-user" : "entry entry-reply";
  const body = text("div", "", node);
  if (meta.role === "user") body.className = "user";
  rich(body, meta.role === "user" ? html.replace(/\n$/, "") : html);
  const copy = button(node, "", () => copyText(meta.copy, copy));
  copy.className = "copy";
  copy.append(copyIcon());
  copy.title = words.copy;
  copy.setAttribute("aria-label", words.copy);
}

function removeGreeting() {
  document.querySelectorAll(".greeting").forEach(n => n.remove());
}

function event(e) {
  if (e.type === "reset") $("messages").replaceChildren();
  if (e.type === "prompt_closed") {
    if (e.kind === "line" && e.echo !== null) removeGreeting();
    refreshPanels();
  }
  if (e.type === "out") {
    const node = text("div", "", $("messages"));
    node.className = e.context ? "out context-output" : e.greeting ? "out greeting" : "out";
    rich(node, e.html);
  }
  if (e.type === "prompt_closed" && e.echo !== null) {
    const value = Array.isArray(e.echo) ? e.echo.join(", ") :
      (typeof e.echo === "boolean" ? (e.echo ? words.yes : words.no) : String(e.echo));
    const node = text("div", value, $("messages"));
    node.className = "user";
    linkify(node);
  }
  if (e.type === "end") ended = true;
}

// Poll events with their cursor and transient state with its separate revision.
async function poll() {
  let thinkingSince = null;
  let thinkingLine = null;
  let thinkingActivity = null;

  function showThinking(started, activity = null) {
    thinkingSince = started;
    thinkingActivity = activity;
    const transcript = $("messages");
    if (started == null) {
      thinkingLine?.remove();
      thinkingLine = null;
      return;
    }
    if (!thinkingLine?.isConnected) {
      thinkingLine = text("div", "", transcript);
      thinkingLine.className = "thinking";
      const dots = text("span", "", thinkingLine);
      for (let i = 0; i < 3; i++) text("span", "●", dots);
      dots.setAttribute("aria-hidden", "true");
      text("span", "", thinkingLine);
    }
    transcript.append(thinkingLine);
    updateThinking();
  }

  function updateThinking() {
    if (sessionRejected || !thinkingLine || thinkingSince == null) return;
    const seconds = Math.max(0, Math.floor(Date.now() / 1000 - thinkingSince));
    // Functions, so "$&" or "{seconds}" inside the activity stay as they are.
    thinkingLine.lastElementChild.textContent = words.thinking
      .replace("{seconds}", () => String(seconds))
      .replace("{activity}", () => thinkingActivity || words.thinking_default);
  }

  const thinkingTimer = setInterval(updateThinking, 250);

  while (!ended && !sessionRejected) {
    try {
      const response = await api(`/events?after=${after}&state=${state}`);
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (sessionRejected) break;
      $("status").textContent = "";
      // Setup and language commands can change labels during the session.
      if (data.events.length && !data.ended) {
        try {
          const labels = await fetch("/strings.json");
          if (labels.ok) { await applyStrings(await labels.json()); }
        } catch {}
        $("stop").textContent = words.stop;
      }
      const transcript = $("messages");
      const nearBottom = nearTranscriptBottom();
      for (const e of data.events) {
        event(e);
        after = Math.max(after, e.seq);
      }
      state = data.state;
      // A stored chat (General Terminal included) comes back as a whole new transcript.
      let replaced = false;
      if (data.transcript && data.transcript_version !== transcriptVersion) {
        replaced = true;
        transcriptVersion = data.transcript_version;
        transcript.replaceChildren();
        data.transcript.forEach((html, i) => transcriptEntry(transcript, html, data.transcript_meta?.[i]));
      }
      let live = data.session_live || data.live || "";
      if (data.turn?.state === "queued") {
        $("live").textContent = data.turn.reason || words.waiting_module.replace("{n}", data.turn.ahead);
      } else rich($("live"), live);
      showThinking(data.pending || data.ended ? null :
        (data.turn ? data.turn.thinking_since : data.thinking_since),
        data.turn ? data.turn.activity : data.activity);
      canAttach = !!data.can_attach;
      showPrompt(data.pending || null, true);
      showPrompt(data.prompt);
      showAttachments(data.attached_files || [], data.prompt?.id);
      busyNow = !!data.busy && !data.ended;
      // The big Stop is left for when no message line is open, or it holds a draft.
      $("stop").hidden = !busyNow;
      updateSend();
      ended ||= data.ended;
      if (ended) clearInterval(settingsTimer);
      const result = data.settings_result;
      if ((ended || (uninstallPending && !result?.ok)) &&
          settingsPending && result?.id === settingsPending) {
        settingsPending = null;
        uninstallPending = false;
        $("settings-result").textContent = result.message;
        $("settings-result").className = result.ok ? "good" : "bad";
        updateActions();
        if (!ended && !$("settings-window").hidden) startSettingsTimer();
      }
      // Another chat opened: start at its latest message, wherever the last one was read.
      const opened = replaced && data.session_id !== shownSession;
      if (replaced) shownSession = data.session_id;
      // Another chat: its own waiting steps at once, not the last chat's until the next poll.
      if (opened && data.session_id && data.session_id !== currentSession && waitingData) {
        currentSession = data.session_id;
        showWaiting(waitingData);
      }
      const follow = Date.now() < followUntil;
      if ((opened || ((data.events.length || replaced || thinkingLine) && (nearBottom || follow))) && !document.querySelector(".greeting")) {
        transcript.scrollTop = transcript.scrollHeight;
      }
      updateBottomButton();
    } catch {
      if (sessionRejected) break;
      $("status").textContent = words.offline;
      await new Promise(resolve => setTimeout(resolve, 1500));
    }
  }
  showThinking(null);
  clearInterval(thinkingTimer);
  if (!sessionRejected) $("status").textContent = words.ended;
  $("prompt").replaceChildren();
  busyNow = false;
  $("stop").hidden = true;
}

(async () => {
  try {
    const response = await fetch("/strings.json");
    if (response.ok) words = await response.json();
    if (!session || response.status === 403) {
      rejectSession();
      return;
    }
    if (!response.ok) throw new Error();
    // Stop asks the main chat thread to use its ordinary cancellation path.
    $("stop").textContent = words.stop;
    $("stop").onclick = () => post("/stop", {});
    setupPanels();
    refreshPanels();
    panelsTimer = setInterval(refreshPanels, 4000);
    document.addEventListener("visibilitychange", refreshPanels);
    await poll();
  } catch {
    $("status").textContent = "DESMAN";
  }
})();


function updateActions() {
  if (lineOpen && !sending && !settingsPending) {
    for (const save of settingsDeferred) queueMicrotask(save);
    settingsDeferred.clear();
  }
  $("settings-wait").textContent = lineOpen ? "" : words.wait;
  document.querySelectorAll("[data-action]").forEach(b => {
    b.disabled = !lineOpen || (!!b.closest("#settings-window") && !!settingsPending) || (b.canAct && !b.canAct());
    b.title = lineOpen ? (b.dataset.label || "") : words.wait;
  });
  document.querySelectorAll("[data-attachment]").forEach(b => {
    b.disabled = !canAttach || !lineOpen || attaching;
  });
}

function actionButton(parent, label, value) {
  const b = button(parent, label, () => act(typeof value === "function" ? value() : value));
  b.dataset.action = "true";
  b.dataset.label = label;
  return b;
}

async function act(action) {
  if (!action || !lineOpen || sending || attaching) return;
  const uninstall = action.type === "settings" && action.change.section === "uninstall";
  if (uninstall) {
    uninstallPending = true;
    clearInterval(settingsTimer);
  }
  sending = true;
  try {
    const response = await post("/action", action);
    if (!response.ok) throw new Error();
    lineOpen = false;
    updateActions();
  } catch {
    const showInvalid = !ended && !sessionRejected && !uninstallPending;
    if (action.type === "settings") {
      settingsPending = null;
      settingsReceipt?.settled?.(false);
      if (showInvalid) $("settings-result").textContent = words.invalid;
    }
    if (showInvalid) $("status").textContent = words.invalid;
    if (uninstall) {
      uninstallPending = false;
      if (!ended && !$("settings-window").hidden) startSettingsTimer();
    }
  } finally { sending = false; }
}

async function applyStrings(next) {
  const changed = words.lang !== next.lang;
  words = next;
  setupPanels();
  if (!changed) return;
  showModules();
  for (const label of document.querySelectorAll("[data-module-role]")) {
    label.textContent = words[`role_${label.dataset.moduleRole}`] || label.textContent;
  }
  if (!$("settings-window").hidden) await refreshSettings(true, true);
}

function nearTranscriptBottom() {
  const transcript = $("messages");
  return transcript.scrollTop + transcript.clientHeight >= transcript.scrollHeight - 120;
}
function updateBottomButton() {
  $("to-bottom").hidden = nearTranscriptBottom();
}
function setupPanels() {
  $("to-bottom").title = words.to_bottom;
  $("to-bottom").setAttribute("aria-label", words.to_bottom);
  $("to-bottom").onclick = () => $("messages").scrollTo({top: $("messages").scrollHeight, behavior: "smooth"});
  $("messages").onscroll = updateBottomButton;
  updateBottomButton();
  document.documentElement.lang = words.lang;
  $("panel-switch").replaceChildren();
  for (const mode of ["tasks", "modules"]) {
    const control = button($("panel-switch"), words[mode], () => {
      panelMode = mode;
      $("tasks").hidden = mode !== "tasks";
      $("modules").hidden = mode !== "modules";
      setupPanels();
    });
    control.setAttribute("aria-pressed", String(panelMode === mode));
  }
  const search = $("panel-search");
  search.placeholder = words.search; search.setAttribute("aria-label", words.search);
  search.oninput = filterPanels;
  filterPanels();
  $("panel-footer").replaceChildren();
  actionButton($("panel-footer"), panelMode === "tasks" ? words.delete_tasks : words.stop_modules,
    {type: panelMode === "tasks" ? "hide_finished" : "pause_tasks"});
  $("sidebar").setAttribute("aria-label", words.sessions);
  $("tasks-panel").setAttribute("aria-label", words.tasks);
  $("session-tools").replaceChildren();
  actionButton($("session-tools"), words.new_chat, {type: "new_session", temporary: false});
  actionButton($("session-tools"), words.temporary_chat, {type: "new_session", temporary: true});
  const terminal = actionButton($("session-tools"), words.terminal, {type: "terminal"});
  terminal.id = "terminal-button";
  $("sidebar-bottom").replaceChildren();
  actionButton($("sidebar-bottom"), `✕ ${words.delete_chats}`, {type: "delete_all"});
  actionButton($("sidebar-bottom"), `⚑ ${words.report_problem}`, {type: "report_problem"});
  if (words.messenger) actionButton($("sidebar-bottom"), `✉ ${words.messenger}`, {type: "messenger"});
  button($("sidebar-bottom"), `◔ ${words.usage}`, openUsage);
  const operator = button($("sidebar-bottom"), words.operator, openOperator);
  operator.id = "operator-button";
  operator.hidden = !operatorPresent;
  button($("sidebar-bottom"), `⚙ ${words.settings}`, () => openSettings());
  $("topbar").replaceChildren();
  for (const [label, id] of [[words.sessions, "sidebar"], [words.tasks, "tasks-panel"]]) {
    const b = button($("topbar"), label, () => {
      const open = $(id).classList.toggle("open");
      b.setAttribute("aria-expanded", String(open));
    });
    b.setAttribute("aria-expanded", String($(id).classList.contains("open")));
    b.setAttribute("aria-controls", id);
  }
  updateActions();
}

function relativeDate(value) {
  const date = new Date(value);
  const now = new Date();
  const day = d => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  const days = (day(date) - day(now)) / 86400000;
  if (days === 0) return new Intl.DateTimeFormat(words.lang, {hour: "2-digit", minute: "2-digit", hourCycle: "h23"}).format(date);
  if (days === -1) return new Intl.RelativeTimeFormat(words.lang, {numeric: "auto"}).format(-1, "day");
  return new Intl.DateTimeFormat(words.lang, {dateStyle: "short"}).format(date);
}

function iconAction(parent, icon, label, value) {
  const b = actionButton(parent, label, value);
  b.textContent = icon;
  b.className = "icon-action";
  b.setAttribute("aria-label", label);
  return b;
}

function showSessions(data) {
  showOperatorButton(data.operator_key);
  currentSession = data.current || null;
  terminalOpen = !!data.terminal && !!data.terminal.id && data.current === data.terminal.id;
  $("session-title").textContent = terminalOpen ? words.terminal : "";
  const terminal = $("terminal-button");
  if (terminal) {
    terminal.textContent = words.terminal;
    if (data.terminal && data.terminal.unread) {
      text("span", String(data.terminal.unread), terminal).className = "unread";
    }
    terminal.classList.toggle("current", terminalOpen);
    if (terminalOpen) terminal.setAttribute("aria-current", "true");
    else terminal.removeAttribute("aria-current");
  }
  const input = $("prompt").querySelector("textarea");
  if (input && lineOpen) input.placeholder = terminalOpen ? words.terminal_input : words.answer;
  const root = $("sessions");
  root.replaceChildren();
  for (const pinned of [true, false]) {
    const sessions = data.sessions.filter(s => s.pinned === pinned);
    if (pinned && !sessions.length) continue;
    text("h2", pinned ? words.pinned : words.sessions, root);
    for (const s of sessions) {
      const row = text("div", "", root);
      row.className = s.id === data.current ? "session current" : "session";
      const open = actionButton(row, (s.unread ? "● " : "") + (s.name || "…"), {type: "open_session", id: s.id});
      open.className = "session-name";
      if (s.state) {
        const label = s.state === "pending" ? words.waits_for_you :
          s.state === "queued" ? words.queued_turns.replace("{n}", s.queued) : words.answering;
        text("small", label + (s.state === "answering" && s.queued ? " · " + words.queued_turns.replace("{n}", s.queued) : ""), row);
      }
      if (s.id === data.current) open.setAttribute("aria-current", "true");
      text("time", relativeDate(s.last_at), row).dateTime = new Date(s.last_at).toISOString();
      iconAction(row, "⌖", s.pinned ? words.unpin : words.pin, {type: s.pinned ? "unpin" : "pin", id: s.id});
      iconAction(row, "×", words.delete, {type: "delete_session", id: s.id});
    }
  }

  updateActions();
}

function showTasks(data) {
  // Preserve unsent answers and keyboard focus when a poll updates task state.
  const drafts = new Map([...$("tasks").querySelectorAll("textarea")].map(n => [n.dataset.ref, n.value]));
  const root = $("tasks");
  const active = document.activeElement;
  // Only this panel's own field: the one under the chat has the same ref.
  const focused = active && root.contains(active) && active.dataset.ref;
  const selection = focused ? [active.selectionStart, active.selectionEnd] : null;
  // moduleCard reattaches open editors from moduleEditors; redraw the live task state.
  // A list leaves the page for a moment and loses its scroll: put it back afterwards.
  const scrolled = [...root.querySelectorAll("[role=listbox]")].map(n => [n, n.scrollTop]);
  root.replaceChildren();
  let section;
  for (const task of [...data.tasks].sort((a, b) => Number(b.pinned) - Number(a.pinned))) {
    const heading = task.pinned ? words.pinned : words.tasks;
    if (heading !== section) { text("h2", heading, root); section = heading; }
    const card = text("article", "", root);
    card.className = `task ${task.needs_human ? "waiting" : task.status}`;
    card.dataset.search = [task.ref, task.goal, ...task.subtasks.map(s => s.title || "")].join(" ");
    const titleRow = text("div", "", card);
    titleRow.className = "task-title-row";
    const toggle = button(titleRow, "", () => {
      if (expanded.has(task.id)) expanded.delete(task.id); else expanded.add(task.id);
      showTasks(data);
    });
    toggle.className = "task-toggle";
    text("span", "●", toggle).className = "status-dot";
    text("span", task.goal, toggle).className = "task-goal";
    text("span", `${task.done}/${task.total}`, toggle);
    text("span", expanded.has(task.id) ? "⌃" : "⌄", toggle);
    toggle.title = task.goal + " · " + words[`status_${task.status}`];
    toggle.setAttribute("aria-expanded", String(expanded.has(task.id)));
    const pin = iconAction(titleRow, "⌖", task.pinned ? words.unpin : words.pin, {type: "task_control", operation: task.pinned ? "unpin" : "pin", id: task.id});
    pin.title = task.pinned ? words.unpin : words.pin;
    pin.setAttribute("aria-pressed", String(!!task.pinned));
    iconAction(titleRow, task.paused_at ? "▶" : "⏸", task.paused_at ? words.continue_task : words.stop,
      {type: "task_control", operation: task.paused_at ? "resume" : "pause", id: task.id});
    iconAction(titleRow, "✕", words.remove, {type: "task_control", operation: "remove", id: task.id});
    if (task.queued) text("span", words.worker_queue, card).className = "status-chip";
    if (task.paused_at) {
      text("span", words.paused, card).className = "status-chip";
      actionButton(card, words.continue_task, {type: "task_control", operation: "resume", id: task.id});
    }
    if (!expanded.has(task.id)) continue;
    for (const sub of task.subtasks) {
      const row = text("div", "", card);
      row.className = "subtask";
      text("span", words[`status_${sub.status}`], row).className = "status-chip";
      const heading = text("span", `${sub.seq} · ${sub.title}${sub.part_of ? ` · ${sub.part_of}` : ""}`, row);
      heading.title = sub.description;
      text("p", sub.description, card);
      if (sub.version === null) continue;
      text("p", sub.reason, card);
      const input = document.createElement("textarea");
      input.rows = 3;
      input.maxLength = 20000;
      input.placeholder = words.answer;
      input.setAttribute("aria-label", words.answer);
      input.dataset.ref = sub.ref;
      input.value = drafts.get(sub.ref) || "";
      card.append(input);
      const decisions = text("div", "", card);
      decisions.className = "decisions";
      for (const decision of ["retry", "accept", "fail"]) {
        const b = actionButton(decisions, words[decision], () => {
          input.setCustomValidity("");
          return {type: "decide", ref: sub.ref, version: sub.version, decision, note: input.value};
        });
        if (decision === "fail") b.className = "danger";
      }
    }
    const modules = task.cards || [];
    if (modules.length) text("h3", words.modules, card);
    for (const m of modules) moduleCard(card, m, "task");

  }
  showWaiting(data);
  filterPanels();
  updateActions();
  for (const [list, top] of scrolled) if (top && root.contains(list)) list.scrollTop = top;
  if (openPicker && root.contains(openPicker)) openPicker.position();
  if (active && root.contains(active) && !focused) active.focus({preventScroll: true});
  if (focused) {
    const input = [...root.querySelectorAll("textarea")].find(n => n.dataset.ref === focused);
    if (input) { input.focus({preventScroll: true}); input.setSelectionRange(...selection); }
  }
}

// Under the chat: the steps of its own tasks that wait for the person, with the same answer
// and decisions as the Tasks panel (a field rendered by code, never by the model).
let waitingData = null;
function showWaiting(data) {
  waitingData = data;
  const root = $("waiting");
  const drafts = new Map([...root.querySelectorAll("textarea")].map(n => [n.dataset.ref, n.value]));
  const active = document.activeElement;
  const focused = active && root.contains(active) && active.dataset.ref;
  const selection = focused ? [active.selectionStart, active.selectionEnd] : null;
  root.replaceChildren();
  const steps = terminalOpen || !currentSession ? [] : data.tasks
    .filter(task => task.session_id === currentSession)
    .flatMap(task => task.subtasks.filter(sub => sub.version !== null && sub.status === "needs_human").map(sub => [task, sub]));
  root.hidden = !steps.length;
  if (!steps.length) return;
  text("h3", words.waits_for_you, root);
  for (const [task, sub] of steps) {
    const item = text("article", "", root);
    item.className = "waiting-step";
    const heading = text("strong", `${sub.ref} · ${sub.title}`, item);
    heading.title = `${task.goal}\n${sub.description}`;
    if (sub.reason) text("p", sub.reason, item);
    const input = document.createElement("textarea");
    input.rows = 2;
    input.maxLength = 20000;
    input.placeholder = words.answer;
    input.setAttribute("aria-label", words.answer);
    input.dataset.ref = sub.ref;
    input.value = drafts.get(sub.ref) || "";
    item.append(input);
    const decisions = text("div", "", item);
    decisions.className = "decisions";
    for (const decision of ["retry", "accept", "fail"]) {
      const b = actionButton(decisions, words[decision],
        () => ({type: "decide", ref: sub.ref, version: sub.version, decision, note: input.value}));
      if (decision === "fail") b.className = "danger";
    }
    if (focused === sub.ref) { input.focus({preventScroll: true}); input.setSelectionRange(...selection); }
  }
}

// The search over Tasks and Modules: every word, in any order, in what a card names (built
// when it is drawn: a task's ref, goal and steps; a module's #id, model, source and work), never
// in the hidden editor's lists or the buttons' labels.
function filterPanels() {
  const terms = ($("panel-search")?.value || "").toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const matches = node => terms.every(w => [node, ...node.querySelectorAll("[data-search]")]
    .map(n => n.dataset.search || "").join(" ").toLocaleLowerCase().includes(w));
  let heading = null, shown = 0;
  const closeGroup = () => { if (heading) heading.hidden = !shown && terms.length > 0; };
  for (const node of $("tasks").children) {
    if (node.tagName === "H2") { closeGroup(); heading = node; shown = 0; continue; }
    if (node.tagName !== "ARTICLE") continue;
    node.hidden = !matches(node); if (!node.hidden) shown++;
  }
  closeGroup();
  for (const section of $("modules").querySelectorAll("section")) {
    let shown = 0;
    for (const card of section.querySelectorAll("article.module-card")) { card.hidden = !matches(card); if (!card.hidden) shown++; }
    section.hidden = !shown && terms.length > 0;
  }
}

let panelsLoading = false;
async function refreshPanels() {
  if (document.visibilityState !== "visible" || panelsLoading || ended || sessionRejected) return;
  panelsLoading = true;
  try {
    const responses = await Promise.all([api("/sessions"), api("/tasks"), api("/modules")]);
    if (responses.every(r => r.ok)) {
      moduleSnapshot = await responses[2].json();
      showSessions(await responses[0].json());
      showModules();
      showTasks(await responses[1].json());
    }
  } catch {} finally { panelsLoading = false; }
}


let panelMode = "tasks";
let moduleSnapshot = {modules: [], roles: [], interlocutor: null};
// Keep open editors intact across snapshot polls, including their unsent selections.
const moduleEditors = new Map();

function moduleCard(parent, m, placement = "modules") {
  if (m.provider === "searxng") {
    const card = text("article", "", parent);
    card.className = "module-card";
    card.dataset.search = m.label;
    const box = text("div", "", card); box.className = "module-box";
    const info = text("div", "", box); info.className = "module-info";
    text("strong", m.label, info).className = "module-model";
    const facts = text("dl", "", card); facts.className = "module-facts";
    text("dd", m.usage, facts).className = "module-usage wide";
    return card;
  }
  const identity = `${placement}:${m.scope}:${m.scope_id}:${m.role}${placement === "modules" ? `:${m.section}:${m.module_source}:${m.model}` : ""}`;
  const card = text("article", "", parent);
  card.className = "module-card";
  const stopped = m.hold_state === "stopped";
  card.classList.toggle("module-stopped", stopped);
  // Main rectangle: portrait and role | model and key | Change, Pause, Replace.
  const box = text("div", "", card); box.className = "module-box";
  const face = text("div", "", box); face.className = "module-face";
  const portrait = document.createElement("img");
  const served = [...new Set((m.work || []).map(w => w.role))];
  // Portraits by role (server.MODULE_ICONS serves the same files); any other role gets module.png.
  const MODULE_ICONS = ["planner", "decomposer", "executor", "reviewer", "interlocutor",
    "network_planner", "code", "text", "analysis"];
  const shownRole = served[0] || m.role;
  portrait.src = `/img/${MODULE_ICONS.includes(shownRole) ? shownRole : m.icon || "module"}.png`;
  portrait.alt = ""; face.append(portrait);
  const roles = (served.length ? served : [m.role]).map(r => words[`role_${r}`] || r);
  const roleLabel = text("span", roles.length > 1 ? `${roles[0]} +${roles.length - 1}` : roles[0], face);
  roleLabel.className = "module-role"; roleLabel.title = roles.join("\n");
  const info = text("div", "", box); info.className = "module-info";
  if (m.module_id) text("small", `#${m.module_id}`, info).className = "module-id";
  card.dataset.search = [m.module_id && `#${m.module_id}`, m.model, m.provider_name, m.key_label,
    ...(m.work || []).map(w => w.title)].filter(Boolean).join(" ");
  const name = text("strong", m.model ? m.model.split("/").at(-1) : words.auto, info);
  name.className = "module-model"; name.title = m.model || words.auto; name.dataset.moduleRole = m.role;
  const local = ["ollama", "llamacpp"].includes(m.provider);
  const keyLine = text("span", [m.provider_name || m.provider || words.auto,
    local ? null : (m.key_label && m.key_label !== "auto" ? m.key_label : words.auto)].filter(Boolean).join(" · "), info);
  keyLine.className = "module-key"; keyLine.title = keyLine.textContent;
  if (stopped) text("span", m.state, info).className = "module-state";
  const controls = text("div", "", box); controls.className = "module-controls";
  const change = button(controls, words.change, () => {
    moduleEditors.set(identity, editor); editor.hidden = false;
  });
  change.className = "module-control"; change.dataset.action = "true";
  const source = m.module_source;
  const action = operation => ({type: "module_hold", operation, source, model: m.model,
    scope: operation === "continue" && m.hold_scope ? m.hold_scope : placement === "modules" && !m.hold_state ? (m.section === "network" ? "network" : "all") : m.scope,
    scope_id: operation === "continue" && m.hold_scope ? m.hold_scope_id : placement === "modules" && !m.hold_state ? "" : m.scope_id || ""});
  for (const [label, operation] of [[stopped ? words.resume : words.pause, stopped ? "continue" : "stop"], [words.replace, "remove"]]) {
    const control = actionButton(controls, label, action(operation));
    control.className = "module-control";
    if (operation === "continue") control.dataset.resume = "true";
    if (!source || !m.model) { control.disabled = true; delete control.dataset.action; }
  }
  // Below the rectangle: usage, then the chats and live tasks this module serves.
  const facts = text("dl", "", card); facts.className = "module-facts";
  function fact(template, value, title = value) {
    const at = template.indexOf("{");
    const label = at > 0 && template.endsWith("}") ? template.slice(0, at).trim().replace(/:$/, "") : "";
    if (label) {
      text("dt", label, facts);
      const dd = text("dd", value, facts); dd.title = title; return dd;
    }
    const dd = text("dd", template.replace(/\{\w+\}/, value), facts); dd.className = "wide"; dd.title = title; return dd;
  }
  const number = n => Number(n || 0).toLocaleString(words.lang || undefined);
  const usage = text("dd", words.model_usage.replace("{calls}", number(m.model_calls)).replace("{tokens}", number(m.model_tokens)), facts);
  usage.className = "module-usage wide";
  usage.title = (m.scope === "session" ? words.role_usage_chat : words.role_usage_task)
    .replace("{calls}", m.calls).replace("{tokens}", m.tokens);
  for (const [kind, label] of [["chat", words.chats_label], ["task", words.tasks_label]]) {
    const names = [...new Set((m.work || []).filter(w => kind === "chat" ? w.kind === "chat" : ["task", "network job"].includes(w.kind)).map(w => w.title))];
    const value = fact(label, names.join(" · ") || words.none, names.join("\n"));
    if (!names.length) value.className = [value.className, "none"].filter(Boolean).join(" ");
  }
  const editor = moduleEditors.get(identity) || text("div", "", card);
  if (moduleEditors.has(identity)) {
    card.append(editor);
    return card;
  }
  editor.className = "module-editor";
  editor.hidden = true;
  const role = moduleSnapshot.roles.find(r => r.role === m.role);
  if (!role) return card;
  const allowedHere = (moduleSnapshot.roles_by_scope?.[m.scope] || []).includes(m.role);
  const scopeLabel = text("label", "", editor);
  const everywhere = document.createElement("input"); everywhere.type = "checkbox";
  everywhere.checked = !allowedHere; everywhere.disabled = !allowedHere;
  if (!allowedHere) everywhere.title = words.scope_unavailable;
  scopeLabel.append(everywhere, document.createTextNode(m.scope === "session" ? words.every_chat : words.every_task));
  const scope = {get value() { return everywhere.checked ? "role" : m.scope; }};
  const choices = rolePickers(editor, role, null, null);
  const {model, key} = choices;
  function defaults() {
    const global = scope.value === "role";
    choices.set(global ? role.model : m.choice_model, global ? role.key_fingerprint : m.choice_key);
  }
  everywhere.onchange = defaults;
  defaults();
  actionButton(editor, words.apply, () => {
    moduleEditors.delete(identity);
    editor.hidden = true;
    return {type: "module", role: m.role, scope: scope.value,
      scope_id: scope.value === "role" ? null : m.scope_id,
      model: model.requestValue || null, key: key.value || null};
  });
  button(editor, words.cancel, () => {
    moduleEditors.delete(identity);
    editor.hidden = true;
  });
  return card;
}

function showModules() {
  const root = $("modules");
  if (!preserveEditor(root)) {
  root.replaceChildren();
  for (const section of ["network", "local"]) {
    if (section === "network" && !moduleSnapshot.network_visible) continue;
    const group = text("section", "", root);
    text("h3", section === "network" ? words.for_global : words.for_tasks_chats, group);
    if (section === "network" && moduleSnapshot.network_suspended) text("p", words.global_suspended, group);
    for (const m of moduleSnapshot.modules.filter(m => m.section === section && m.hold_state !== "removed")) moduleCard(group, m);
  }
  }
  filterPanels();
  $("chat-module").hidden = terminalOpen || !moduleSnapshot.interlocutor;
  $("chat-module-title").textContent = words.role_interlocutor;
  $("chat-module-title").onclick = e => {
    e.preventDefault();
    const collapsed = $("chat-module").classList.toggle("collapsed");
    $("chat-module-title").setAttribute("aria-expanded", String(!collapsed));
  };
  if (!preserveEditor($("chat-module-card"))) {
  $("chat-module-card").replaceChildren();
  if (!terminalOpen && moduleSnapshot.interlocutor) {
    moduleCard($("chat-module-card"), moduleSnapshot.interlocutor, "chat");
  }
  }
  updateActions();
}

// Settings are local UI state; authority stays with the chat's open line.
let settingsData = null;
let settingsRedraw = false;
let settingsSection = "general";
let registryOptionsRequest = null;
let settingsPending = null;
let settingsTimer = null;
let uninstallPending = false;
let settingsFocus = null;
let settingsReceipt = null;
let settingsReceiptTimer = null;
const settingsDeferred = new Set();
const settingsSections = ["general", "keys", "roles", "permissions", "personalize", "behaviour", "limits", "models", "network", "protected"];

function closeSettings() {
  registryOptionsRequest = null;
  operatorOpen = false;
  operatorEpoch++;
  operatorStatusRequest = null;
  clearInterval(operatorTimer);
  $("settings-window").classList.remove("operator-mode");
  $("settings-window").hidden = true;
  document.body.classList.remove("settings-open");
  clearInterval(settingsTimer);
  settingsFocus?.focus({preventScroll: true});
}

async function refreshSettings(redraw = false, languageChanged = false) {
  if (ended || sessionRejected || uninstallPending) return;
  try {
    const response = await api("/settings");
    if (!response.ok) throw new Error();
    const snapshot = await response.json();
    if (ended || sessionRejected || uninstallPending) return;
    const keyChanged = settingsData?.operator_key !== snapshot.operator_key;
    showOperatorButton(snapshot.operator_key);
    if (keyChanged && !operatorOpen) redraw = true;
    settingsData = snapshot;
    const result = settingsData.result;
    if (settingsPending && result?.id === settingsPending) {
      settingsPending = null;
      settingsReceipt?.settled?.(result.ok);
      clearTimeout(settingsReceiptTimer);
      if (settingsReceipt?.isConnected) {
        settingsReceipt.textContent = result.ok ? `✓ ${words.saved}` : result.message;
        settingsReceipt.className = `setting-receipt ${result.ok ? "good" : "bad"}`;
        const receipt = settingsReceipt;
        settingsReceiptTimer = setTimeout(() => { receipt.textContent = ""; }, 2000);
      }
      $("settings-result").textContent = settingsReceipt?.isConnected ? "" : result.message;
      $("settings-result").className = result.ok ? "good" : "bad";
      updateActions();
      redraw ||= !settingsReceipt?.isConnected;
      if (result.ok) {
        if (operatorOpen) {
          $("settings-form").querySelector("[data-operator-list]")?.reloadOperator?.();
        }
        $("settings-form").querySelector("[data-local-models]")?.reload?.();
        const labels = await fetch("/strings.json");
        if (labels.ok) { await applyStrings(await labels.json()); }
      }
    }
    if (operatorOpen) {
      if (languageChanged) drawOperator();
      return;
    }
    settingsRedraw ||= redraw;
    if (settingsRedraw && (languageChanged || !preserveEditor($("settings-form")))) {
      settingsRedraw = false;
      const focused = $("settings-window").contains(document.activeElement);
      drawSettings();
      if (languageChanged && focused) $("settings-nav").querySelector('[aria-current="true"]')?.focus({preventScroll: true});
    }
  } catch { if (!ended && !sessionRejected && !uninstallPending) $("settings-result").textContent = words.invalid; }
}

function startSettingsTimer() {
  clearInterval(settingsTimer);
  if (ended || sessionRejected || uninstallPending) return;
  settingsTimer = setInterval(() => {
    if (!document.hidden && (!operatorOpen || settingsPending)) refreshSettings();
  }, 1500);
}

function openSettings() {
  settingsFocus = document.activeElement;
  $("settings-window").hidden = false;
  document.body.classList.add("settings-open");
  if (document.body.classList.contains("settings-prompt")) {
    $("prompt").querySelector("input, textarea, button")?.focus({preventScroll: true});
  } else $("settings-close").focus();
  if (!operatorOpen) refreshSettings(true);
  startSettingsTimer();
}

function settingSelect(parent, label, options, current) {
  return picker(parent, label, options, current ?? "auto");
}

function settingInput(parent, label, value, type = "text") {
  const row = text("label", "", parent);
  row.className = "setting-row";
  text("span", label, row);
  const input = document.createElement(type === "textarea" ? "textarea" : "input");
  if (type !== "textarea") input.type = type;
  if (type === "checkbox") { input.checked = value; input.setAttribute("role", "switch"); }
  else input.value = value ?? "";
  row.append(input);
  return input;
}

function settingAuto(parent, change, controls = null) {
  controls ||= [...parent.querySelectorAll("[data-picker], input:not(.picker input), select, textarea")].filter(c => !c.dataset.autosave);
  const receipt = text("small", "", controls.at(-1)?.parentElement || parent);
  receipt.className = "setting-receipt";
  let previous = JSON.stringify(change());
  const save = () => {
    if (!receipt.isConnected) return;
    const value = change();
    const next = JSON.stringify(value);
    if (next === previous || controls.some(c => !c.checkValidity())) return;
    if (!lineOpen || sending || settingsPending) { settingsDeferred.add(save); return; }
    const id = crypto.randomUUID();
    settingsPending = id;
    settingsReceipt = receipt;
    const before = previous;
    receipt.settled = ok => { if (!ok) previous = before; };
    previous = next;
    act({type: "settings", id, change: value});
  };
  for (const control of controls) {
    control.dataset.autosave = "true";
    if (control.dataset.picker || control.tagName === "SELECT" || control.type === "checkbox") control.addEventListener("change", save);
    else {
      control.addEventListener("blur", save);
      control.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); save(); } });
    }
  }
}

function settingSave(parent, change, label = words.save) {
  const b = actionButton(parent, label, () => {
    if (!lineOpen || sending || attaching || settingsPending) return null;
    const id = crypto.randomUUID();
    settingsPending = id;
    settingsReceipt = null;
    $("settings-result").textContent = "";
    return {type: "settings", id, change: typeof change === "function" ? change() : change};
  });
  if ([words.add_key, words.join, words.lend, words.download, words.approve, words.add_node].includes(label)) b.classList.add("primary");
  return b;
}

function drawSettings() {
  if (!settingsData) return;
  const d = settingsData;
  if (settingsSection === "protected" && !d.protected.blocked) settingsSection = "general";
  const root = $("settings-form");
  root.replaceChildren();
  $("settings-nav").replaceChildren();
  $("settings-heading").textContent = words.settings;
  $("settings-close").setAttribute("aria-label", words.close);
  for (const section of settingsSections) {
    if (section === "protected" && !d.protected.blocked) continue;
    const b = button($("settings-nav"), words[`settings_${section}`], () => {
      if (settingsSection !== section) registryOptionsRequest = null;
      settingsSection = section; drawSettings();
    });
    b.setAttribute("aria-current", String(section === settingsSection));
  }
  text("h2", words[`settings_${settingsSection}`], root);
  if (settingsSection === "general") {
    const language = settingSelect(root, words.language, d.general.languages, d.general.language);
    settingAuto(root, () => ({section: "general", language: language.value}));
    const mode = settingSelect(root, words.default_interface, d.general.interfaces, d.general.interface);
    settingAuto(root, () => ({section: "interface", mode: mode.value}), [mode]);
    settingSave(root, {section: "wizard"}, words.setup_wizard);
    if (d.uninstall.available) {
      text("h3", words.remove_desman, root);
      const preview = text("div", "", root);
      const purge = settingInput(root, words.purge_desman, false, "checkbox");
      const drawPreview = () => {
        preview.replaceChildren();
        for (const line of purge.checked ? d.uninstall.purge_lines : d.uninstall.lines) {
          text("small", line, preview).className = "uninstall-line";
        }
      };
      purge.addEventListener("change", drawPreview);
      drawPreview();
      settingSave(root, () => ({section: "uninstall", purge: purge.checked}), words.remove_desman)
        .classList.add("danger");
    }
  } else if (settingsSection === "keys") {
    const others = text("details", "", root);
    text("summary", words.other_providers, others);
    for (const p of [...d.providers].sort((a, b) => Number(b.ready) - Number(a.ready))) {
      const card = text("section", "", p.ready ? root : others);
      card.className = "provider-block";
      const heading = text("div", "", card); heading.className = "provider-heading";
      text("strong", p.name, heading);
      text("small", p.ready ? words.status_ready : words.missing, heading).className = "setting-badge";
      if (/^https?:\/\//.test(p.url)) {
        const a = text("a", words.get_key, heading);
        a.href = p.url; a.target = "_blank"; a.rel = "noopener noreferrer";
      }
      for (const key of p.keys) {
        const row = text("div", "", card); row.className = "key-row";
        text("span", `${key.label} ${key.mask}`, row);
        settingSave(row, {section: "keys", operation: "check", provider: p.id}, words.check);
        settingSave(row, {section: "keys", operation: "remove", provider: p.id, key: key.fingerprint}, words.delete);
      }
      if (p.keyed) button(heading, `+ ${words.add_key}`, () => {
        if (card.querySelector(".key-entry")) return;
        const entry = text("div", "", card); entry.className = "key-entry";
        const label = settingInput(entry, words.key_label, ""); label.maxLength = 60;
        settingSave(entry, () => ({section: "keys", operation: "add", provider: p.id, label: label.value}), words.add_key);
        label.focus();
      });
      for (const field of p.settings) {
        const value = settingInput(card, field.label, field.value); value.maxLength = 1000;
        settingAuto(card, () => ({section: "provider", provider: p.id, setting: field.name, value: value.value || "-"}), [value]);
      }
    }
    root.append(others);
  } else if (settingsSection === "roles") {
    const head = text("div", "", root); head.className = "role-row role-head";
    for (const label of [words.settings_roles, words.source, words.model]) text("small", label, head);
    for (const role of d.roles) {
      const card = text("section", "", root); card.className = "role-row"; text("strong", role.label, card);
      const {provider, model, key} = rolePickers(card, role, role.model, role.key_fingerprint);
      settingAuto(card, () => ({section: "roles", role: role.role, model: model.requestValue || null, key: key.value || null}), [provider, model]);
    }
  } else if (settingsSection === "permissions") {
    for (const p of d.permissions) {
      const on = settingInput(root, p.label, p.on, "checkbox");
      settingAuto(root, () => ({section: "permissions", name: p.name, on: on.checked}));
    }
  } else if (settingsSection === "personalize") {
    text("p", d.personalize.consent, root);
    const on = settingInput(root, words.settings_personalize, d.personalize.on, "checkbox");
    settingAuto(root, () => ({section: "personalize", on: on.checked}));
    const diagnostics = settingInput(root, words.settings_diagnostics, d.diagnostics, "checkbox");
    settingAuto(root, () => ({section: "diagnostics", on: diagnostics.checked}), [diagnostics]);
    for (const note of d.personalize.notes) {
      const row = text("div", note.text, root);
      settingSave(row, {section: "forget", note: note.id, text: note.text}, words.forget);
    }
    if (d.personalize.on || d.personalize.nodes.length) text("h3", words.your_nodes, root);
    for (const node of d.personalize.nodes) {
      const row = text("div", "", root);
      row.className = "setting-node";
      text("strong", node.path, row);
      text("small", node.untrusted ? `${node.about} · ${words.from_task}` : node.about, row);
      settingSave(row, {section: "node", operation: "remove", path: node.path}, words.remove);
    }
    if (d.personalize.on) {
      const form = text("section", "", root);
      const path = settingInput(form, words.node_path, ""); path.maxLength = 200;
      const about = settingInput(form, words.node_about, ""); about.maxLength = 100;
      const body = settingInput(form, words.node_text, "", "textarea"); body.maxLength = 6000;
      settingSave(form, () => ({section: "node", operation: "add", path: path.value, about: about.value, text: body.value}), words.add_node);
    }
  } else if (settingsSection === "behaviour") {
    const values = {};
    for (const part of ["length", "tone", "style"]) values[part] = settingSelect(root, d.behaviour.labels[part], d.behaviour.choices[part], d.behaviour.values[part]);
    const custom = settingInput(root, d.behaviour.labels.custom, d.behaviour.values.custom, "textarea"); custom.maxLength = 500;
    settingAuto(root, () => ({section: "behaviour", ...Object.fromEntries(Object.entries(values).map(([k, v]) => [k, v.value])), custom: custom.value}));
    settingSave(root, {section: "behaviour", reset: true}, words.reset);
  } else if (settingsSection === "limits") {
    for (const limit of d.limits) {
      const row = text("section", "", root);
      const input = settingInput(row, limit.label, limit.value, "number");
      input.placeholder = String(limit.default);
      text("small", `${limit.min}–${limit.max} · ${words.auto}: ${limit.default}`, input.parentElement.firstChild).className = "setting-description";
      input.min = limit.min; input.max = limit.max; input.step = 1;
      settingAuto(row, () => ({section: "limits", name: limit.name, value: input.value === "" ? "auto" : Number(input.value)}));
      const reset = settingSave(input.parentElement, {section: "limits", name: limit.name, value: "auto"}, "↺");
      reset.title = words.auto; reset.setAttribute("aria-label", words.auto);
    }
  } else if (settingsSection === "models") {
    const p = d.providers.find(p => p.id === "ollama");
    const state = text("p", `Ollama · ${p?.settings.find(s => s.name === "OLLAMA_HOST")?.value || ""}`, root);
    const notes = text("small", "", root);
    const downloaded = text("div", "", root);
    const model = picker(root, words.model); model.dataset.localModels = "true";
    model.reload = () => load("");
    let choices = [], timer, request = 0;
    async function load(q) {
      const id = ++request;
      try {
        const response = await api(`/local-models?q=${encodeURIComponent(q)}`);
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (id !== request || !model.isConnected) return;
        choices = data.options;
        downloaded.replaceChildren();
        for (const option of choices.filter(o => o.downloaded)) {
          const row = text("div", "", downloaded); row.className = "setting-row";
          text("span", `${option.label} · ${option.hint}`, row);
          settingSave(row, {section: "models", operation: "remove", model: option.value}, words.delete);
        }
        model.setOptions(choices.map(o => ({...o, hint: `${o.selected ? "✓ · " : ""}${o.hint}`})));
        model.value ||= data.selected;
        state.textContent = `Ollama · ${data.host} · ${data.reachable ? words.status_ready : words.off}`;
        notes.textContent = data.notes.join(" · ");
      } catch { if (id === request) notes.textContent = words.local_unreachable; }
    }
    model.onsearch = q => { clearTimeout(timer); timer = setTimeout(() => load(q), 300); };
    model.onchange = () => {
      const option = choices.find(o => o.value === model.value);
      if (!option || !lineOpen || sending || settingsPending) return;
      const id = crypto.randomUUID(); settingsPending = id; settingsReceipt = null;
      act({type: "settings", id, change: {section: "models", operation: option.downloaded ? "use" : "add", model: option.value, server: "ollama"}});
    };
    load("");
  } else if (settingsSection === "network") {
    operatorKeySettings(root, d.operator_key);
    const status = text("div", "desman-global", root); status.className = "provider-heading";
    text("small", d.network.enabled ? words.status_active : words.off, status).className = "setting-badge";
    let registryAddress = () => null;
    if (!d.network.enabled) {
      const registryRow = text("label", "", root);
      registryRow.className = "setting-row";
      text("span", words.registry, registryRow);
      const select = text("select", "", registryRow);
      const prompt = text("option", words.registry_choose, select); prompt.value = "";
      prompt.disabled = true;
      const saved = d.network.registry;
      if (saved) { const option = text("option", saved, select); option.value = saved; }
      const other = text("option", words.registry_other, select); other.value = "other";
      select.value = saved || "";
      const custom = settingInput(root, words.registry, "");
      custom.maxLength = 200;
      custom.parentElement.hidden = true;
      const notice = text("small", "", root);
      registryAddress = () => select.value === "other" ? custom.value.trim() : select.value;
      function syncRegistryInput() {
        const manual = select.value === "other";
        custom.parentElement.hidden = !manual;
        custom.required = manual;
        updateActions();
      }
      select.addEventListener("change", () => {
        syncRegistryInput();
        if (custom.required) custom.focus();
      });
      custom.addEventListener("input", updateActions);
      if (!$("settings-window").hidden) {
        registryOptionsRequest ||= api("/registries").then(response => {
          if (!response.ok) throw new Error();
          return response.json();
        }).catch(error => { registryOptionsRequest = null; throw error; });
      }
      registryOptionsRequest?.then(data => {
        if (!select.isConnected) return;
        const answering = data.registries.filter(item => item.answers);
        const bare = url => (url || "").replace(/\/+$/, "");
        for (const item of answering) {
          const latency = words.registry_latency.replace("{ms}", item.latency_ms);
          const label = `${item.name} · ${item.url} · ${latency}`;
          const same = !!saved && bare(item.url) === bare(saved);
          const option = same ? select.options[1] : text("option", label, select);
          option.textContent = label;
          option.value = same ? saved : item.url;
          if (!same) select.insertBefore(option, other);
        }
        notice.textContent = data.error || (answering.length ? "" : words.registry_none);
        if (!select.value && !answering.length) { select.value = "other"; syncRegistryInput(); }
      }).catch(() => {
        if (!select.isConnected) return;
        notice.textContent = words.registry_unreachable;
        if (!select.value) { select.value = "other"; syncRegistryInput(); }
      });
    } else if (d.network.registry) {
      text("small", d.network.registry, status);
    }
    const lead = document.createElement("input");
    lead.type = "checkbox";
    lead.checked = d.network.lead;
    const leadRow = text("label", d.network.lead_label, status);
    leadRow.append(lead);
    settingAuto(leadRow, () => ({section: "network", operation: "lead", state: lead.checked ? "on" : "off"}), [lead]);
    if (d.network.cluster_text) text("small", d.network.cluster_text, status);
    const join = settingSave(status, () => ({section: "network", operation: d.network.enabled ? "leave" : "join", ...(d.network.enabled ? {} : {registry: registryAddress()})}), d.network.enabled ? words.leave : words.join);
    if (!d.network.enabled) join.canAct = () => Boolean(registryAddress());
    const cloud = settingInput(root, d.network.cloud_label, d.network.lend_cloud, "checkbox");
    settingAuto(root, () => ({section: "network", operation: "cloud", state: cloud.checked ? "on" : "off"}), [cloud]);
    for (const line of d.network.cloud_warnings) text("p", line, root);
    for (const p of d.providers.filter(p => p.lendable || Object.hasOwn(d.network.donated, p.id))) {
      const card = text("section", "", root); card.className = "lending-row"; text("strong", p.lending_label, card);
      if (p.terms_url) {
        const terms = text("small", "", card); terms.className = "lending-terms";
        if (p.lending_text) terms.append(`${d.network.lending_word}: ${p.lending_text} · `);
        const link = text("a", d.network.terms_word, terms);
        link.href = p.terms_url; link.target = "_blank"; link.rel = "noopener noreferrer";
      }
      const quota = d.network.donated[p.id];
      const calls = settingInput(card, words.calls_daily, quota?.calls_per_day ?? d.network.default_quota.calls_per_day, "number"); calls.min = 1; calls.max = 100000;
      const tokens = p.id === "searxng" ? null : settingInput(card, words.tokens_daily, quota?.tokens_per_day ?? d.network.default_quota.tokens_per_day, "number");
      if (tokens) { tokens.min = 1000; tokens.max = 100000000; }
      const change = () => ({section: "network", operation: quota ? "quota" : "donate", provider: p.id, calls: Number(calls.value), ...(tokens ? {tokens: Number(tokens.value)} : {})});
      if (quota) settingAuto(card, change);
      else settingSave(card, change, words.lend);
      if (quota) settingSave(card, {section: "network", operation: "undonate", provider: p.id}, words.unlend);
    }
  } else if (settingsSection === "protected") {
    for (const line of d.protected.lines) text("p", line, root);
    for (const op of ["show", "approve"]) settingSave(root, {section: "protected", operation: op}, words[op]);
  }
  updateActions();
}

$("settings-close").addEventListener("click", closeSettings);
document.addEventListener("keydown", e => {
  if ($("settings-window").hidden || document.body.classList.contains("settings-prompt")) return;
  if (e.key === "Escape") { e.preventDefault(); closeSettings(); }
  if (e.key === "Tab") {
    const controls = [...$("settings-dialog").querySelectorAll("button, input, select, textarea, a[href]")].filter(n => !n.disabled && n.getClientRects().length);
    const first = controls[0], last = controls[controls.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }
});

let usageFocus = null;
let usageRequest = 0;
function closeUsage() {
  usageRequest++;
  $("usage-window").hidden = true;
  document.body.classList.remove("settings-open");
  usageFocus?.focus({preventScroll: true});
}
function openUsage() {
  usageFocus = document.activeElement;
  $("usage-window").hidden = false;
  document.body.classList.add("settings-open");
  $("usage-heading").textContent = words.usage;
  $("usage-close").setAttribute("aria-label", words.close);
  const root = $("usage-form"); root.replaceChildren();
  // The window is a segmented control: one press re-reads the call log for that period.
  const selector = text("div", "", root); selector.className = "usage-window";
  selector.setAttribute("role", "radiogroup"); selector.setAttribute("aria-label", words.usage_window);
  const content = text("div", "", root);
  for (const value of ["24h", "7d", "30d", "all"]) {
    const option = text("button", value === "all" ? words.all_time : value, selector);
    option.type = "button"; option.value = value; option.setAttribute("role", "radio");
    option.onclick = () => {
      for (const o of selector.children) o.setAttribute("aria-checked", String(o === option));
      refreshUsage(value, content);
    };
    option.setAttribute("aria-checked", String(value === "24h"));
  }
  refreshUsage("24h", content);
  $("usage-close").focus();
}
async function refreshUsage(since, root) {
  const request = ++usageRequest;
  try {
    const response = await api(`/usage?since=${encodeURIComponent(since)}`);
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (request !== usageRequest) return;
    root.replaceChildren();
    if (!data.rows.length) {
      text("p", since === "all" ? words.no_calls : words.no_calls_since.replace("{since}", since), root).className = "usage-empty"; return;
    }
    const number = n => Number(n || 0).toLocaleString(words.lang || undefined);
    const totals = text("div", "", root); totals.className = "usage-totals";
    for (const [label, field] of [["usage_calls", "calls"], ["tokens_in", "tokens_in"], ["tokens_out", "tokens_out"]]) {
      const tile = text("div", "", totals);
      text("strong", number(data.rows.reduce((sum, r) => sum + (r[field] || 0), 0)), tile);
      text("span", words[label], tile);
    }
    // Cells: [value, class]; a provider is named once, on the first row of its keys.
    function table(headers, numeric, rows) {
      const scroll = text("div", "", root); scroll.className = "table-scroll";
      const table = text("table", "", scroll), head = text("tr", "", text("thead", "", table));
      headers.forEach((h, i) => { text("th", words[h], head).className = numeric.includes(i) ? "num" : ""; });
      const body = text("tbody", "", table);
      let provider = null;
      for (const [cells, style] of rows) {
        const row = text("tr", "", body);
        const first = cells[0][0] !== provider; provider = cells[0][0];
        row.className = [style, first ? "group-start" : ""].filter(Boolean).join(" ");
        cells.forEach(([value, cls], i) => {
          const cell = text("td", i === 0 && !first ? "" : String(value ?? ""), row);
          cell.className = [numeric.includes(i) ? "num" : "", cls || ""].filter(Boolean).join(" ");
        });
      }
    }
    table(["usage_provider", "key", "usage_calls", "usage_failed", "usage_limited", "tokens_in", "tokens_out", "last_call"], [2, 3, 4, 5, 6],
      data.rows.map(r => [[[r.provider, "provider"], [r.key, "key"], [number(r.calls)], [number(r.failed), r.failed ? "bad" : "muted"],
        [number(r.limited), r.limited ? "warn" : "muted"], [number(r.tokens_in)], [number(r.tokens_out)],
        [(r.last_call || "—").slice(0, 16).replace("T", " "), "muted"]], r.calls ? "" : "idle"]));
    if (data.removed) text("p", words.removed_keys_note, root).className = "usage-note";
    if (data.limits.length) {
      text("h2", words.reported_limits, root);
      table(["usage_provider", "key", "usage_limit", "usage_left", "resets_in"], [3, 4],
        data.limits.map(r => [[[r.provider, "provider"], [r.key, "key"], [r.name], [r.left], [r.reset, "muted"]],
          !r.limits_current ? "older" : r.exhausted_for_good ? "bad" : ""]));
      if (data.limits.some(r => !r.limits_current)) text("p", words.older_limits, root).className = "usage-note";
      for (const who of new Set(data.limits.filter(r => r.exhausted_for_good).map(r => `${r.provider} ${r.key}`))) text("p", words.zero_limit.replace("{key}", who), root).className = "usage-note bad";
    }
  } catch { if (request === usageRequest && !ended && !uninstallPending) root.textContent = words.invalid; }
}
$("usage-close").addEventListener("click", closeUsage);
document.addEventListener("keydown", e => {
  if ($("usage-window").hidden) return;
  if (e.key === "Escape") { e.preventDefault(); closeUsage(); }
  if (e.key === "Tab") {
    const controls = [...$("usage-dialog").querySelectorAll("button")].filter(n => !n.disabled && n.getClientRects().length);
    const first = controls[0], last = controls.at(-1);
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }
});

// Operator uses the Settings dialog and its catalog action receipts.
let operatorOpen = false;
let operatorPresent = false;
let operatorStatus = {};
let operatorTab = "status";
let operatorTimer = null;
let operatorEpoch = 0;
let operatorStatusRequest = null;

function showOperatorButton(present) {
  operatorPresent = Boolean(present);
  $("operator-button").hidden = !operatorPresent;
  if (!operatorPresent && operatorOpen) closeSettings();
}

function operatorChange(parent, label, operation, args = {}) {
  return settingSave(parent, () => ({
    section: "operator", operation, args: typeof args === "function" ? args() : args,
  }), label);
}

function operatorKeySettings(root, installed) {
  const area = text("section", "", root);
  text("h3", words.operator_key, area);
  const path = settingInput(area, words.op_file, "");
  const registry = settingInput(area, words.registry, "");
  operatorChange(area, words.op_import, "key import", () => ({
    file: path.value, registry: registry.value || null, replace: installed,
  }));
  if (installed) operatorChange(area, words.remove, "key remove");
  else operatorChange(area, words.op_create, "key create", () => ({registry: registry.value || null}));
}

async function operatorRead(view, params = {}) {
  const query = new URLSearchParams({view, ...params});
  const response = await api(`/operator?${query}`);
  if (!response.ok) throw new Error();
  return response.json();
}

function openOperator() {
  if (!operatorPresent || operatorOpen || sessionRejected) return;
  operatorOpen = true;
  operatorStatus = {};
  operatorTab = "status";
  openSettings();
  $("settings-window").classList.add("operator-mode");
  $("settings-result").textContent = "";
  drawOperator();
  refreshOperatorStatus();
  operatorTimer = setInterval(() => {
    if (ended || sessionRejected) clearInterval(operatorTimer);
    else if (!document.hidden && operatorOpen) refreshOperatorStatus();
  }, 30000);
}

async function refreshOperatorStatus() {
  if (sessionRejected || operatorStatusRequest) return;
  const epoch = operatorEpoch;
  const request = operatorRead("status");
  operatorStatusRequest = request;
  let status;
  try { status = await request; }
  catch { status = {has_key: operatorPresent, error: words.invalid}; }
  finally {
    if (operatorStatusRequest === request) operatorStatusRequest = null;
  }
  if (sessionRejected || !operatorOpen || epoch !== operatorEpoch) return;
  // A failed poll (timeout, 429) says nothing about the assignment: keep what was known, so
  // the panel is not redrawn and nothing typed in it is lost.
  if (status.has_key && status.error && !status.scopes && operatorStatus.scopes) {
    status = {...operatorStatus, error: status.error};
  }
  const previous = (operatorStatus.scopes || []).join();
  const statusChanged = JSON.stringify(operatorStatus) !== JSON.stringify(status);
  operatorStatus = status;
  if (!status.has_key) { showOperatorButton(false); return; }
  if (previous !== (status.scopes || []).join()) {
    if (operatorTab === "moderation" && !operatorCan("moderation")) operatorTab = "status";
    drawOperator();
  } else if (operatorTab === "status" && statusChanged) {
    const body = $("settings-form").querySelector("[data-operator-status]");
    body.replaceChildren();
    operatorStatusPanel(body);
  }
}

function operatorCan(scope) {
  return operatorStatus.scopes?.includes(scope);
}

function drawOperator() {
  const nav = $("settings-nav"), root = $("settings-form");
  $("settings-heading").textContent = words.operator;
  $("settings-close").setAttribute("aria-label", words.close);
  nav.replaceChildren();
  root.replaceChildren();
  const tabs = ["status", "inbox", "work", "moderation", "network"];
  for (const tab of tabs) {
    if (tab === "moderation" && !operatorCan("moderation")) continue;
    const control = button(nav, words[`op_${tab}`], () => {
      operatorTab = tab;
      drawOperator();
      nav.querySelector('[aria-current="true"]')?.focus();
    });
    control.setAttribute("aria-current", String(tab === operatorTab));
  }
  text("h2", words[`op_${operatorTab}`], root);
  switch (operatorTab) {
    case "status": {
      const body = text("div", "", root);
      body.dataset.operatorStatus = "";
      operatorStatusPanel(body);
      break;
    }
    case "inbox": operatorList(root, "inbox", operatorInbox); break;
    case "work": operatorWork(root); break;
    case "moderation": operatorModeration(root); break;
    case "network": operatorNetwork(root); break;
  }
  updateActions();
}

function operatorDate(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString(words.lang);
}

function operatorFacts(parent, facts) {
  const list = text("dl", "", parent);
  list.className = "operator-facts";
  for (const [label, value] of facts) {
    text("dt", label, list);
    text("dd", value ?? "—", list);
  }
}

function operatorStatusPanel(root) {
  const s = operatorStatus;
  if (s.error) text("p", s.error, root).className = "bad";
  operatorFacts(root, [
    [words.op_fingerprint, s.fingerprint],
    [words.op_public, s.public_key],
    [words.registry, s.registry],
    [words.op_scopes, s.scopes?.join(", ")],
    [words.op_until, operatorDate(s.until)],
  ]);
  if (s.public_key) button(root, words.op_copy, async () => {
    try { await navigator.clipboard.writeText(s.public_key); }
    catch { $("settings-result").textContent = words.invalid; }
  });
  button(root, words.op_refresh, refreshOperatorStatus);
}

function operatorSelect(parent, label, options, changed) {
  const row = text("label", label, parent);
  const control = text("select", "", row);
  for (const [value, title] of options) text("option", title, control).value = value;
  if (changed) control.onchange = () => changed(control.value);
  return control;
}

function operatorList(root, view, draw, options = []) {
  const tools = text("div", "", root);
  const body = text("div", "", root);
  let serial = 0;
  const load = async () => {
    const id = ++serial;
    try {
      const result = await operatorRead(view, filter ? {status: filter.value} : {});
      if (id !== serial || !body.isConnected || !operatorOpen) return;
      body.replaceChildren();
      if (result.error) text("p", result.error, body).className = "bad";
      else if (!result.has_key) showOperatorButton(false);
      else if (Array.isArray(result[view]) && !result[view].length) {
        text("p", words[`op_empty_${view}`], body);
      } else draw(body, result);
      updateActions();
    } catch {
      if (id === serial && body.isConnected) {
        body.replaceChildren();
        text("p", words.invalid, body).className = "bad";
      }
    }
  };
  const filter = options.length ? operatorSelect(tools, words.op_status, options, load) : null;
  button(tools, words.op_refresh, load);
  body.reloadOperator = load;
  body.dataset.operatorList = "";
  load();
}

function operatorQuote(parent, label, content) {
  if (content == null) return;
  text("strong", label, parent);
  text("pre", content, parent).className = "operator-quote";
}

function operatorInbox(root, data) {
  if (!data.jobs.length && !data.clusters.length) text("p", words.op_empty_inbox, root);
  for (const [kind, items] of [["job", data.jobs], ["cluster", data.clusters]]) {
    for (const row of items) {
      const card = text("section", "", root);
      const cluster = kind === "cluster";
      const id = cluster ? row.task : row.job;
      text("h3", cluster ? row.goal.goal : row.task.description, card);
      text("small", id, card);
      const why = row.why ?? row.reason;
      if (why) text("p", `${words.op_reason}: ${words[`op_why_${why}`] || why}`, card);
      text("p", words.op_untrusted, card);
      const results = cluster ? data.cluster_results : data.job_results;
      const preview = results?.[id];
      if (results) operatorQuote(card, words.op_result, preview == null ? "—" : operatorText(preview));
      if (!results || preview == null || preview.length >= 2000) {
        operatorDetail(card, kind, id, cluster ? operatorClusterResult : operatorJobResult);
      }
      if (!operatorCan("tasks")) continue;
      const note = cluster ? settingInput(card, words.op_note, "", "textarea") : null;
      if (note) note.maxLength = 2000;
      for (const decision of ["accept", "again", "drop"]) {
        operatorChange(card, words[`op_${decision}`], `${kind} settle`, () => ({
          id, decision, ...(note && note.value ? {note: note.value} : {}),
        }));
      }
    }
  }
}

// A result as the CLI prints it: the text of {"text": ...}, other JSON indented, the rest as is.
function operatorText(raw) {
  if (typeof raw !== "string") return raw == null ? null : JSON.stringify(raw, null, 2);
  let parsed;
  try { parsed = JSON.parse(raw); } catch { return raw; }
  if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    const keys = Object.keys(parsed);
    if (keys.length === 1 && typeof parsed.text === "string") return parsed.text;
  }
  return typeof parsed === "string" ? parsed : JSON.stringify(parsed, null, 2);
}

function operatorJobResult(detail) {
  return operatorText(detail.handed_in.find(item => item.id === detail.result)?.body.output ?? null);
}

function operatorClusterResult(detail) {
  return operatorText(detail.output ?? detail.result?.summary ?? null);
}

function operatorDays(parent, value, max) {
  const field = settingInput(parent, words.op_days, value, "number");
  field.min = 1;
  field.max = max;
  return field;
}

function operatorOffer(parent, cluster) {
  const form = text("details", "", parent);
  const title = cluster ? words.op_cluster_offer : words.op_job_offer;
  text("summary", title, form);
  const goal = settingInput(form, cluster ? words.op_goal : words.op_description, "", "textarea");
  goal.maxLength = 4000;
  const acceptance = settingInput(form, words.op_acceptance, "", "textarea");
  acceptance.maxLength = 2000;
  const inputs = settingInput(form, words.op_inputs, "", "textarea");
  const kind = cluster ? null : operatorSelect(form, words.op_kind,
    ["text", "code", "analysis"].map(value => [value, words[`op_${value}`]]));
  const runs = settingInput(form, cluster ? words.op_allow_code : words.op_runs_code, false, "checkbox");
  const days = operatorDays(form, 7, cluster ? 30 : 90);
  operatorChange(form, title, cluster ? "cluster add" : "job add", () => ({
    [cluster ? "goal" : "description"]: goal.value, acceptance: acceptance.value,
    inputs: inputs.value.split(/\r?\n/).filter(line => line.trim()), days: Number(days.value),
    ...(cluster ? {code: runs.checked} : {kind: kind.value, runs_code: runs.checked}),
  }));
}

function operatorWork(root) {
  const content = text("div", "", root);
  const show = view => {
    content.replaceChildren();
    const cluster = view === "clusters";
    if (operatorCan("tasks")) operatorOffer(content, cluster);
    const states = [
      ...(cluster ? ["waiting", "running"] : ["execute", "recheck"]),
      "operator", "accepted", "dropped", "expired",
    ];
    operatorList(content, view, (body, data) => {
      const rows = data[view].map(row => [
        cluster ? row.goal.goal : row.task.description,
        cluster ? row.task : row.job,
        words[`op_${row.status}`], operatorDate(row.expires_at),
        cell => operatorDetail(cell, cluster ? "cluster" : "job",
          cluster ? row.task : row.job, cluster ? operatorClusterResult : operatorJobResult),
      ]);
      operatorTable(body, [cluster ? words.op_goal : words.op_description, words.op_id, words.op_status,
        words.op_until, words.op_result], rows);
    }, [["", words.op_all], ...states.map(value => [value, words[`op_${value}`]])]);
    updateActions();
  };
  const select = operatorSelect(root, words.op_kind,
    [["jobs", words.op_jobs], ["clusters", words.op_clusters]], show);
  root.append(content);
  show(select.value);
}

function operatorDetail(parent, view, id, display) {
  const panel = text("details", "", parent);
  text("summary", words.op_details, panel);
  const body = text("div", "", panel);
  let loading = false;
  let loaded = false;
  panel.addEventListener("toggle", async () => {
    if (!panel.open || loading || loaded || !operatorOpen) return;
    loading = true;
    body.replaceChildren();
    try {
      const data = await operatorRead(view, {id});
      if (!body.isConnected || !operatorOpen) return;
      if (data.error) {
        text("p", data.error, body).className = "bad";
      } else if (!data.has_key) showOperatorButton(false);
      else {
        text("small", id, body);
        text("p", words.op_untrusted, body);
        const value = display(data, body);
        if (value !== undefined) operatorQuote(body, words.op_result, value ?? "—");
        loaded = true;
      }
      updateActions();
    } catch { text("p", words.invalid, body).className = "bad"; }
    finally { loading = false; }
  });
}

function operatorModeration(root) {
  const content = text("div", "", root);
  const show = view => {
    content.replaceChildren();
    if (view === "complaints") operatorList(content, view, operatorComplaints,
      [["open", words.op_open], ["all", words.op_all]]);
    else operatorList(content, view, operatorSuspensions);
  };
  const select = operatorSelect(root, words.op_kind,
    [["complaints", words.op_complaints], ["suspensions", words.op_suspensions]], show);
  root.append(content);
  show(select.value);
}

function operatorComplaints(root, data) {
  for (const row of data.complaints) {
    const card = text("section", "", root);
    operatorFacts(card, [
      [words.op_from, row.from_name || row.from_node], [words.op_about, row.about_name || row.about_node],
      [words.op_created, operatorDate(row.created_at)], [words.op_status, words[`op_${row.status}`] || row.status],
    ]);
    operatorDetail(card, "complaint", row.id, (detail, body) => {
      operatorQuote(body, words.op_complaint, detail.text);
      operatorQuote(body, words.op_message, detail.message_text);
      if (detail.status !== "open") return;
      operatorChange(body, words.op_dismiss, "complaint dismiss", {id: detail.id});
      const form = text("details", "", body);
      text("summary", words.op_suspend, form);
      const complaint = settingInput(form, words.op_complaints, detail.id);
      complaint.readOnly = true;
      const reason = settingInput(form, words.op_reason, "", "textarea");
      reason.maxLength = 500;
      const days = operatorDays(form, 30, 365);
      operatorChange(form, words.op_suspend, "suspend", () => ({
        node: detail.about_node, reason: reason.value, days: Number(days.value), complaints: [complaint.value],
      }));
    });
  }
}

function operatorSuspensions(root, data) {
  for (const row of data.suspensions) {
    const card = text("section", "", root);
    operatorFacts(card, [
      [words.op_node, row.node],
      [words.op_action, words[`op_${row.action}`]],
      [words.op_until, operatorDate(row.expires_at)],
      [words.op_lifted, row.lifted ? words.op_yes : words.op_no],
    ]);
    const inForce = row.in_force ?? (!row.lifted && new Date(row.expires_at) > new Date());
    if (row.action === "suspend" && inForce) {
      const reason = settingInput(card, words.op_reason, "", "textarea");
      reason.maxLength = 500;
      operatorChange(card, words.op_lift, "lift", () => ({node: row.node, reason: reason.value}));
    }
  }
}

function operatorTable(root, labels, rows) {
  if (!rows.length) { text("p", words.op_empty, root); return; }
  const scroll = text("div", "", root);
  scroll.className = "operator-table";
  const table = text("table", "", scroll);
  const head = text("tr", "", text("thead", "", table));
  labels.forEach(label => { text("th", label, head).scope = "col"; });
  const body = text("tbody", "", table);
  for (const values of rows) {
    const row = text("tr", "", body);
    for (const value of values) {
      const cell = text("td", "", row);
      if (typeof value === "function") value(cell);
      else if (typeof value === "string" && /^[0-9a-f]{32,64}$/.test(value)) {
        // Ids and fingerprints: the first 12 characters, the whole one on hover and copy.
        cell.textContent = value.slice(0, 12);
        cell.title = value;
        cell.className = "operator-id";
      } else if (typeof value === "string" && value.length > 160) {
        // Long descriptions: four lines, the rest on click.
        const box = text("div", value, cell);
        box.className = "operator-long";
        box.addEventListener("click", () => box.classList.toggle("open"));
      } else cell.textContent = value ?? "—";
    }
  }
}

function operatorNetwork(root) {
  const content = text("div", "", root);
  const show = view => {
    content.replaceChildren();
    operatorList(content, view, {
      nodes: operatorNodes, reports: operatorReports, log: operatorLog,
    }[view]);
  };
  const select = operatorSelect(root, words.op_kind,
    ["nodes", "reports", "log"].map(value => [value, words[`op_${value}`]]), show);
  root.append(content);
  show(select.value);
}

function operatorNodes(root, data) {
  const rows = data.nodes.map(row => [
    row.name, row.node,
    cell => {
      if (!operatorCan("tasks")) { cell.textContent = row.owner ?? "—"; return; }
      const form = text("details", "", cell);
      text("summary", row.owner ?? words.op_owner, form);
      const name = settingInput(form, words.op_name, row.owner);
      name.maxLength = 64;
      operatorChange(form, words.save, "owner", () => ({node: row.node, name: name.value.trim()}));
      operatorChange(form, words.op_clear, "owner", {node: row.node, clear: true});
    },
    words[`op_${row.status}`] || row.status,
    row.capabilities.map(c => c.model ? `${c.provider}/${c.model}` : c.provider).join(", ") || "—",
    operatorDate(row.last_seen),
  ]);
  operatorTable(root, [words.op_name, words.op_fingerprint, words.op_owner,
    words.op_status, words.op_lends, words.op_last_seen], rows);
}

function operatorReports(root, data) {
  operatorTable(root, [words.op_node, words.op_kind, words.op_created, words.op_details],
    data.reports.map(row => [row.node, row.kind, operatorDate(row.created_at),
      cell => operatorDetail(cell, "report", row.id,
        d => JSON.stringify(d.kind === "diagnostic" ? d.report : d.report.report, null, 2))]));
}

function operatorLog(root, data) {
  operatorTable(root, [words.op_time, words.op_action, words.op_node, words.op_details],
    data.entries.map(row => [operatorDate(row.ts), row.action, row.node, JSON.stringify(row.details)]));
}
