(function () {
  const $ = (id) => document.getElementById(id);
  const signout = $("signout"), tabPages = $("tabPages"), tabPrompts = $("tabPrompts"),
        loginView = $("loginView"), loginForm = $("loginForm"), loginKey = $("loginKey"), loginBtn = $("loginBtn"), loginNote = $("loginNote"),
        appView = $("appView"), promptsView = $("promptsView"), promptList = $("promptList"), foot = $("foot"),
        form = $("form"), dropBar = $("dropBar"), result = $("result"), statusEl = $("status"),
        fileInput = $("file"), slug = $("slug"), password = $("password"), submit = $("submit"),
        resultLink = $("resultLink"), openLink = $("openLink"),
        pageList = $("pageList"), pagesTitle = $("pagesTitle"), rep = $("rep"),
        statsView = $("statsView"), statsTitle = $("statsTitle"), statsNote = $("statsNote"), statsBody = $("statsBody"), period = $("period"),
        folderList = $("folderList"), foldersTitle = $("foldersTitle"), folderForm = $("folderForm"), folderSlug = $("folderSlug");

  let selectedFile = null, repSlug = null;
  let files = [], total = 0, folders = [];
  let authed = false, loaded = false, loads = 0;
  let order = "name"; // or "opens"
  let highlight = ""; // the page just published or replaced
  let loadError = ""; // what the status line says about the last load, if it failed

  // Every API call carries X-HS-Auth so cookie auth is honored (and CSRF isn't).
  const api = (path, opts = {}) => {
    opts.headers = Object.assign({ "X-HS-Auth": "1" }, opts.headers || {});
    return fetch(path, opts);
  };
  const filePath = (s) => "/api/files/" + encodeURIComponent(s);
  const folderPath = (s) => "/api/folders/" + encodeURIComponent(s);
  const fmtSize = (n) => {
    if (n < 1024) return n + " B";
    const [value, unit] = n < 1048576 ? [n / 1024, " KB"] : [n / 1048576, " MB"];
    return (value < 10 ? value.toFixed(1) : Math.round(value)) + unit;
  };
  const fmt = (n) => n.toLocaleString("en");
  const plural = (n, word) => fmt(n) + " " + word + (n === 1 ? "" : "s");

  // Names and file names only ever go in as text.
  function el(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.append(...children);
    return node;
  }
  function icon(name, className) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#i-" + name);
    svg.setAttribute("class", className || "ic");
    svg.setAttribute("aria-hidden", "true");
    svg.append(use);
    return svg;
  }
  function button(className, label, onClick) {
    const node = el("button", className, label);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
  }

  let clearing = 0;
  function setStatus(m, isErr) {
    clearTimeout(clearing);
    statusEl.textContent = m || ""; statusEl.classList.toggle("err", !!isErr);
    form.classList.remove("bad");
    if (m && !isErr && !m.endsWith("…")) clearing = setTimeout(() => setStatus(""), 6000);
  }
  // A problem with what is in the address bar.
  function setFormError(m) { setStatus(m, true); form.classList.add("bad"); }
  const LOGIN_NOTE = "You stay signed in on this browser. The CLI and your agents keep using the key itself.";
  function setLoginNote(m, isErr) {
    loginNote.textContent = m || LOGIN_NOTE;
    loginNote.classList.toggle("err", !!isErr); loginForm.classList.toggle("bad", !!isErr);
  }

  const NETWORK = "Network error. Is the server reachable?";
  function friendly(st, data, ctx) {
    // A 400 can be about the password rather than the name: show the server's words.
    if (st === 400 && data && String(data.detail).includes("password")) return "Error: " + data.detail;
    const m = {
      400: "Use only letters, numbers, - and _ in the name.",
      409: "That name is taken. Pick another one, or use Replace file on the existing page.",
      413: "That file is over the size limit.",
      507: "Storage is full (file limit reached).",
    };
    return m[st] || (data && data.detail ? "Error: " + data.detail : (ctx || "Request") + " failed (" + st + ").");
  }
  function onAuthLost() {
    if (!authed) return; // signed out while the request was on its way
    showLogin(); setLoginNote("Session expired. Sign in again.", true);
  }

  // Send a change, say how it went, and load the lists again. True when it worked.
  async function change(path, opts, ctx, busy, done) {
    setStatus(busy);
    try {
      const res = await api(path, opts);
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) { onAuthLost(); return false; }
      if (!res.ok) { setStatus(friendly(res.status, data, ctx), true); return false; }
      setStatus(done);
      await loadPages();
      return true;
    } catch (_) { setStatus(NETWORK, true); return false; }
  }

  // --- views ---------------------------------------------------------------
  // "#prompts" is always reachable. Anything else is the app, or the sign-in form.
  const statsSlug = () => (location.hash.match(/^#stats\/([\w-]+)$/) || ["", ""])[1];
  function applyView() {
    const onPrompts = location.hash === "#prompts", onStats = !!statsSlug();
    promptsView.hidden = !onPrompts;
    loginView.hidden = onPrompts || authed;
    statsView.hidden = onPrompts || !authed || !onStats;
    appView.hidden = onPrompts || !authed || onStats;
    signout.hidden = !authed;
    foot.hidden = !onPrompts && (!authed || onStats || (loaded && !files.length));
    [[tabPages, !onPrompts], [tabPrompts, onPrompts]].forEach(([tab, on]) => {
      if (on) tab.setAttribute("aria-current", "page"); else tab.removeAttribute("aria-current");
    });
    if (!loginView.hidden) loginKey.focus();
  }
  window.addEventListener("hashchange", () => {
    const from = stats.slug;
    closeMenu(); applyView(); window.scrollTo(0, 0);
    if (!statsView.hidden) return openStats();
    closeStats();
    if (!from || appView.hidden) return;
    // Back in the list, at the page we came from, with its newest count.
    ($("page-opens-" + from) || pagesTitle).focus();
    loadPages();
  });

  function setHost(host) { document.querySelectorAll(".host").forEach((node) => { node.textContent = host + "/"; }); }

  function showLogin() {
    authed = false;
    setStatus(""); setLoginNote("");
    setFile(null); slug.value = ""; password.value = "";
    files = []; folders = []; loaded = false; highlight = "";
    closeMenu(); closePanel(); closeStats(); pageList.replaceChildren(); folderList.replaceChildren();
    applyView();
  }
  function showApp() {
    authed = true;
    pageList.replaceChildren(el("p", "msg", "Loading…"));
    $("pagesSome").hidden = false; $("pagesNone").hidden = true; $("order").hidden = true;
    applyView();
    loadPages();
    if (!statsView.hidden) openStats();
  }

  // --- login / logout ------------------------------------------------------
  loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const key = loginKey.value.trim();
    if (!key) return setLoginNote("Enter your API key.", true);
    loginBtn.disabled = true; setLoginNote("Signing in…");
    try {
      const res = await api("/api/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key }) });
      if (res.ok) { loginKey.value = ""; setLoginNote(""); showApp(); }
      else if (res.status === 401) setLoginNote("That key didn't match.", true);
      else setLoginNote("Sign in failed (" + res.status + ").", true);
    } catch (_) { setLoginNote(NETWORK, true); }
    finally { loginBtn.disabled = false; }
  });

  signout.addEventListener("click", async () => {
    try { await api("/api/logout", { method: "POST" }); } catch (_) {}
    showLogin();
  });

  // --- choose a file -------------------------------------------------------
  function showBar(bar) { [form, dropBar, result].forEach((node) => { node.hidden = node !== bar; }); }
  function setFile(f) {
    selectedFile = f || null;
    form.classList.toggle("ready", !!f);
    $("noFile").hidden = !!f; $("hasFile").hidden = !f;
    showBar(form);
    if (!f) { fileInput.value = ""; return; }
    setStatus("");
    $("fileName").textContent = f.name; $("fileSize").textContent = fmtSize(f.size);
    const base = f.name.replace(/\.html?$/i, "");
    if (!slug.value && /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(base)) slug.value = base;
  }
  slug.addEventListener("input", () => { if (form.classList.contains("bad")) setStatus(""); });
  $("choose").addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => { if (fileInput.files[0]) { setFile(fileInput.files[0]); submit.focus(); } });
  $("clearFile").addEventListener("click", () => { setFile(null); $("choose").focus(); });
  $("another").addEventListener("click", () => { showBar(form); setStatus(""); $("choose").focus(); });

  // A file can be dropped anywhere. "dragover" repeats while it is over the window,
  // and browsers disagree on "dragleave", so the drop state ends when the repeats stop.
  let dragging = 0, barBefore = form;
  function endDrag() {
    clearTimeout(dragging); dragging = 0;
    if (!dropBar.hidden) showBar(barBefore); // unless a result has arrived meanwhile
  }
  window.addEventListener("dragover", (e) => {
    if (appView.hidden || !e.dataTransfer.types.includes("Files")) return;
    e.preventDefault();
    if (!dragging) { barBefore = result.hidden ? form : result; showBar(dropBar); }
    clearTimeout(dragging); dragging = setTimeout(endDrag, 600);
  });
  window.addEventListener("drop", (e) => {
    if (!dragging) return;
    e.preventDefault(); endDrag();
    if (e.dataTransfer.files[0]) { setFile(e.dataTransfer.files[0]); submit.focus(); }
  });

  // --- publish -------------------------------------------------------------
  async function copyText(text, btn) {
    const label = btn.dataset.label || (btn.dataset.label = btn.lastChild.textContent);
    btn.style.minWidth = btn.offsetWidth + "px"; // "Copied" is shorter: don't let the row jump
    try { await navigator.clipboard.writeText(text); btn.lastChild.textContent = $("said").textContent = "Copied"; }
    catch (_) {
      btn.lastChild.textContent = "Copy failed"; setStatus("Couldn't copy. This needs HTTPS and your browser's permission.", true);
      if (appView.hidden) $("said").textContent = statusEl.textContent; // the status line is hidden with the app
    }
    setTimeout(() => { btn.lastChild.textContent = label; btn.style.minWidth = ""; $("said").textContent = ""; }, 1400);
  }
  $("copy").addEventListener("click", (e) => copyText(resultLink.href, e.currentTarget));

  function showResult(page) {
    const url = new URL(page.url, location.href);
    resultLink.replaceChildren(url.host + url.pathname.slice(0, -page.slug.length), el("span", "", page.slug));
    resultLink.href = openLink.href = page.url;
    $("resultNote").textContent = page.protected ? "Visitors need the password to open it." : "Anyone with the link can open it.";
    showBar(result);
    $("copy").focus();
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!selectedFile) return setFormError("Choose an HTML file first.");
    submit.disabled = true; setStatus("Publishing…");
    const fd = new FormData();
    fd.append("file", selectedFile, selectedFile.name);
    if (slug.value.trim()) fd.append("slug", slug.value.trim());
    if (password.value) fd.append("password", password.value);
    try {
      const res = await api("/api/upload", { method: "POST", body: fd });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) return onAuthLost();
      if (!res.ok) return setFormError(friendly(res.status, data, "Upload"));
      setFile(null); slug.value = ""; password.value = "";
      setStatus(""); showResult(data);
      highlight = data.slug;
      loadPages();
    } catch (_) { setFormError(NETWORK); }
    finally { submit.disabled = false; }
  });

  // --- menus ---------------------------------------------------------------
  // One menu at a time, next to the button that opened it.
  let menu = null;
  function closeMenu(refocus) {
    if (!menu) return;
    const { box, opener } = menu;
    menu = null;
    box.remove();
    opener.setAttribute("aria-expanded", "false");
    if (refocus) opener.focus();
  }
  // An item is null for a dividing line, or has a label and one of `href` and `run`.
  function toggleMenu(opener, side, label, items) {
    const wasOpen = menu && menu.opener === opener;
    closeMenu();
    if (wasOpen) return;
    const box = el("div", "mn " + side);
    box.setAttribute("role", "menu"); box.setAttribute("aria-label", label);
    items.forEach((item) => {
      if (!item) { const line = el("div", "hr"); line.setAttribute("role", "separator"); box.append(line); return; }
      const node = el(item.href ? "a" : "button", "mi" + (item.danger ? " rd" : ""));
      if (item.href) node.href = item.href; else node.type = "button";
      if (item.href && !item.href.startsWith("#")) { node.target = "_blank"; node.rel = "noopener"; }
      node.tabIndex = -1;
      if ("checked" in item) {
        node.setAttribute("role", "menuitemradio"); node.setAttribute("aria-checked", String(item.checked));
        node.append(item.checked ? icon("tick", "ic tick") : el("span", "tick"));
      } else {
        node.setAttribute("role", "menuitem"); node.append(icon(item.icon));
      }
      node.append(el("span", "", item.label));
      node.addEventListener("click", () => { closeMenu(true); if (item.run) item.run(); });
      box.append(node);
    });
    opener.after(box);
    opener.setAttribute("aria-expanded", "true");
    menu = { box, opener };
    const at = opener.getBoundingClientRect(), need = box.offsetHeight + 16;
    if (at.bottom + need > window.innerHeight && at.top > need) box.classList.add("up");
    (box.querySelector('[aria-checked="true"]') || box.querySelector(".mi")).focus({ preventScroll: true });
  }
  document.addEventListener("pointerdown", (e) => {
    if (menu && !menu.box.contains(e.target) && !menu.opener.contains(e.target)) closeMenu();
  });
  document.addEventListener("keydown", (e) => {
    if (!menu) { if (e.key === "Escape") closePanel(true); return; }
    const items = [...menu.box.querySelectorAll(".mi")], at = items.indexOf(document.activeElement);
    const to = { ArrowDown: (at + 1) % items.length, ArrowUp: (at < 1 ? items.length : at) - 1, Home: 0, End: items.length - 1 }[e.key];
    if (to !== undefined) { e.preventDefault(); items[to].focus(); }
    else if (e.key === " " && at >= 0 && items[at].href) { e.preventDefault(); items[at].click(); } // links ignore Space
    else if (e.key === "Escape") { e.preventDefault(); closeMenu(true); }
    else if (e.key === "Tab") closeMenu(true);
  });

  // --- manage --------------------------------------------------------------
  // One panel at a time: a page's password form, or the question before deleting.
  let panel = null; // { opener: id of the button it came from, close() }
  function closePanel(refocus) {
    if (!panel) return;
    const { opener, close } = panel;
    panel = null;
    close();
    if (refocus && $(opener)) $(opener).focus();
  }

  function menuButton(className, id, label) {
    const node = button(className, "", () => {});
    node.id = id;
    node.setAttribute("aria-label", label);
    node.setAttribute("aria-haspopup", "menu"); node.setAttribute("aria-expanded", "false");
    return node;
  }
  function link(text, url) {
    const a = el("a", "m", text);
    a.href = url; a.target = "_blank"; a.rel = "noopener"; a.title = text;
    return a;
  }
  // "Copy link" and the "•••" menu, at the end of every row.
  function rowActions(item, what, menuId, menuItems) {
    const copy = button("b b2 bt sm", "Copy link", () => copyText(item.url, copy));
    copy.setAttribute("aria-label", "Copy link to " + what);
    const more = menuButton("b b2 sm dots", menuId, "More actions for " + what);
    more.append(icon("dots"));
    more.addEventListener("click", () => toggleMenu(more, "right", "Actions for " + what, menuItems));
    return el("span", "ac", copy, more);
  }

  // The question takes the row's place until it is answered.
  function askDelete(row, opener, name, text, keep, go, run) {
    closePanel();
    const words = el("span", "", el("b", "", "Delete ", el("span", "m", name), "?"), " " + text);
    words.id = "askText";
    // Close only this question: another may be open by the time the answer is in.
    let mine = null;
    const yes = button("b b3", go, async () => {
      yes.disabled = no.disabled = true;
      const ok = await run();
      if (panel === mine) closePanel(!ok);
    });
    const no = button("b b2", keep, () => closePanel(true));
    const box = el("div", "ask", words, el("span", "pair", no, yes));
    box.setAttribute("role", "alertdialog"); box.setAttribute("aria-labelledby", words.id);
    row.replaceWith(box);
    panel = mine = { opener, close: () => box.replaceWith(row) };
    no.focus();
  }

  function folderRow(item) {
    const name = "/f/" + item.slug, more = "folder-more-" + item.slug;
    const row = el("div", "f", link(name, item.url), el("span", "sz", plural(item.pages.length, "page")));
    row.append(rowActions(item, "folder " + item.slug, more, [
      { label: "Open folder", icon: "open", href: item.url },
      null,
      { label: "Delete folder", icon: "bin", danger: true, run: () => askDelete(row, more, name,
        "The folder link stops working. " + ({ 0: "It has no pages.", 1: "Its page stays online." }[item.pages.length] || "Its " + item.pages.length + " pages stay online."),
        "Keep folder", "Delete folder", async () => {
          const ok = await change(folderPath(item.slug), { method: "DELETE" }, "Delete folder", "Deleting " + name + "…", "Deleted " + name + ".");
          if (ok) foldersTitle.focus();
          return ok;
        }) },
    ]));
    return row;
  }

  function folderPicker(item, current) {
    const pick = menuButton("pop", "page-folder-" + item.slug, "Folder for " + item.slug + ": " + (current || "No folder"));
    pick.append(el("span", current ? "" : "no", current || "No folder"), icon("updown", "ic s"));
    const move = (next) => () => {
      if (next === current) return;
      change(folderPath(next || current) + "/pages/" + encodeURIComponent(item.slug), { method: next ? "PUT" : "DELETE" }, "Move page",
        "Moving /" + item.slug + "…", next ? "Moved /" + item.slug + " to " + next + "." : "Took /" + item.slug + " out of " + current + ".")
        .then((ok) => { if (!ok && authed) loadPages(); }); // the lists may be out of date
    };
    const items = [{ label: "No folder", checked: !current, run: move("") }];
    folders.forEach((folder) => items.push({ label: folder.slug, checked: folder.slug === current, run: move(folder.slug) }));
    if (!folders.length) items.push(null, { label: "Create a folder", icon: "plus", run: () => folderSlug.focus() });
    pick.addEventListener("click", () => toggleMenu(pick, "left", "Folder for " + item.slug, items));
    return el("span", "fs", pick);
  }

  // How often a page was opened, as a link to its stats. Without counts, its size.
  const counted = (item) => typeof item.opens === "number";
  function opensOrSize(item) {
    if (!counted(item)) return el("span", "sz", fmtSize(item.size));
    const node = el("a", "g op" + (item.opens ? "" : " zero"), icon("bars"), item.opens ? plural(item.opens, "open") : "None yet");
    node.id = "page-opens-" + item.slug; node.href = "#stats/" + item.slug;
    node.setAttribute("aria-label", "Stats for " + item.slug + ": " + plural(item.opens, "open"));
    return node;
  }

  function pageRow(item) {
    const name = "/" + item.slug, more = "page-more-" + item.slug;
    const title = el("span", "name", link(name, item.url));
    if (item.protected) {
      const lock = icon("lock");
      lock.removeAttribute("aria-hidden"); lock.setAttribute("role", "img"); lock.setAttribute("aria-label", "Has a password");
      title.append(lock);
    }
    const folder = folders.find((f) => f.pages.some((page) => page.slug === item.slug));
    const row = el("div", "p" + (item.slug === highlight ? " new" : ""), title, opensOrSize(item), folderPicker(item, folder ? folder.slug : ""));
    row.append(rowActions(item, item.slug, more, [
      { label: "Open page", icon: "open", href: item.url },
      ...(counted(item) ? [{ label: "See stats", icon: "bars", href: "#stats/" + item.slug }] : []),
      { label: "Replace file", icon: "replace", run: () => { repSlug = item.slug; rep.value = ""; rep.click(); } },
      { label: item.protected ? "Change password" : "Set a password", icon: "lock", run: () => editPassword(item, row, more) },
      null,
      { label: "Delete page", icon: "bin", danger: true, run: () => askDelete(row, more, name,
        "Its link stops working and the file is gone for good.", "Keep page", "Delete page", async () => {
          const ok = await change(filePath(item.slug), { method: "DELETE" }, "Delete", "Deleting " + name + "…", "Deleted " + name + ".");
          if (ok) (pagesTitle.offsetParent ? pagesTitle : $("choose")).focus();
          return ok;
        }) },
    ]));
    return row;
  }

  function editPassword(item, row, opener) {
    closePanel();
    const ed = el("form", "edit"), label = el("label", "", "New password"), input = el("input", "i");
    const hint = el("span", "hint", "8 characters or more." + (item.protected ? " If you remove it, anyone with the link can open the page." : ""));
    label.htmlFor = input.id = "newPassword"; hint.id = "newPasswordHint";
    input.type = "password"; input.autocomplete = "new-password"; input.minLength = 8; input.required = true;
    input.setAttribute("aria-describedby", hint.id);
    const save = el("button", "b b1", "Save password"); save.type = "submit";
    // A null password removes the one the page has.
    const send = async (value) => {
      buttons.forEach((b) => { b.disabled = true; });
      const opts = value === null
        ? { method: "DELETE" }
        : { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password: value }) };
      const ok = await change(filePath(item.slug) + "/password", opts, "Password change", "Updating /" + item.slug + "…",
        value === null ? "Removed the password from /" + item.slug + "." : "Set the password for /" + item.slug + ".");
      if (ok && $(opener)) $(opener).focus();
      buttons.forEach((b) => { b.disabled = false; });
    };
    ed.addEventListener("submit", (e) => { e.preventDefault(); send(input.value); });
    const cancel = button("b b2", "Cancel", () => closePanel(true));
    const buttons = item.protected ? [save, button("b b2", "Remove password", () => send(null)), cancel] : [save, cancel];
    ed.append(label, input, el("span", "pair", ...buttons), hint);
    row.after(ed);
    panel = { opener, close: () => ed.remove() };
    input.focus();
  }

  function render() {
    // Closing a menu or panel removes what has the focus, so return to its button.
    const focused = menu ? menu.opener.id : panel ? panel.opener : document.activeElement && document.activeElement.id;
    closeMenu(); closePanel();
    $("pagesSome").hidden = !files.length; $("pagesNone").hidden = !!files.length;
    $("order").hidden = !files.some(counted);
    const byOpens = (a, b) => (b.opens || 0) - (a.opens || 0);
    pageList.replaceChildren(...(order === "opens" ? [...files].sort(byOpens) : files).map(pageRow));
    if (total > files.length) pageList.append(el("p", "msg", "Showing " + files.length + " of " + total + "."));
    folderList.hidden = !folders.length;
    folderList.replaceChildren(...folders.map(folderRow));
    $("foldersNote").textContent = folders.length && files.length
      ? "One public link for several pages. Pick a folder beside a page to add it."
      : "A folder is one public link for several pages. Create one, then add pages to it from your page list.";
    applyView();
    // The rows are new, so put the focus back where it was.
    if (focused && $(focused) && document.activeElement === document.body) $(focused).focus({ preventScroll: true });
  }

  async function loadPages() {
    const mine = ++loads;
    // A newer load is on its way, or we signed out.
    const stale = () => mine !== loads || !authed;
    const failed = (m) => {
      if (loaded) setStatus(loadError = m, true); else pageList.replaceChildren(el("p", "msg", m));
    };
    try {
      const [res, folderRes] = await Promise.all([api("/api/files?limit=1000"), api("/api/folders")]);
      if (stale()) return;
      if (res.status === 401 || folderRes.status === 401) return onAuthLost();
      const data = await res.json().catch(() => ({}));
      const folderData = await folderRes.json().catch(() => ({}));
      if (stale()) return;
      if (!res.ok || !folderRes.ok) return failed("Couldn't load pages or folders.");
      files = data.files || []; total = data.total || 0; folders = folderData.folders || [];
      loaded = true;
      const first = files[0] || folders[0];
      if (first) setHost(new URL(first.url, location.href).host); // the public address, if it isn't this one
      render();
      highlight = "";
      if (loadError && statusEl.textContent === loadError) setStatus("");
      loadError = "";
    } catch (_) { if (!stale()) failed(NETWORK); }
  }
  document.querySelectorAll(".refresh").forEach((node) => node.addEventListener("click", loadPages));

  // Buttons of which one is on. `pick` gets the button that was clicked.
  function choice(group, pick) {
    group.addEventListener("click", (e) => {
      const chosen = e.target.closest("button");
      if (!chosen) return;
      group.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b === chosen)));
      pick(chosen);
    });
  }
  choice($("order"), (chosen) => { order = chosen.dataset.by; render(); });

  rep.addEventListener("change", () => {
    const f = rep.files[0], target = repSlug;
    repSlug = null;
    if (!f || !target) return;
    highlight = target;
    change(filePath(target), { method: "PUT", headers: { "Content-Type": "text/html" }, body: f }, "Update", "Updating /" + target + "…", "Replaced the file behind /" + target + ".")
      .then((ok) => { if (!ok) highlight = ""; });
  });

  folderForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = folderSlug.value.trim();
    if (!name) return;
    try {
      const res = await api("/api/folders", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ slug: name }) });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) return onAuthLost();
      if (res.status === 409) return setStatus("A folder with that name already exists.", true);
      if (!res.ok) return setStatus(friendly(res.status, data, "Create folder"), true);
      folderSlug.value = ""; setStatus("Created /f/" + name + ".");
      loadPages();
    } catch (_) { setStatus(NETWORK, true); }
  });

  // --- stats ---------------------------------------------------------------
  // A year is 52 whole weeks, so that no bar stands for a single day.
  const PERIODS = [[7, "7 days"], [30, "30 days"], [90, "90 days"], [364, "1 year", "year"]];
  const stats = { slug: "", url: "", days: 30, loads: 0 };
  const countsUtm = document.body.dataset.utm === "on";

  PERIODS.forEach(([days, label]) => {
    const node = button("", label, () => {});
    node.dataset.days = days;
    node.setAttribute("aria-pressed", String(days === stats.days));
    period.append(node);
  });
  choice(period, (chosen) => { stats.days = Number(chosen.dataset.days); loadStats(); });
  // The button goes away while loading, and so does what was said before.
  $("statsRetry").addEventListener("click", () => { statsBody.replaceChildren(); statsTitle.focus(); loadStats(); });
  $("statsCopy").addEventListener("click", (e) => copyText(stats.url, e.currentTarget));

  // Days come as "2027-01-01" and are in UTC.
  const inUtc = (day, options) => new Date(day + "T00:00:00Z").toLocaleDateString("en-GB", { timeZone: "UTC", ...options });
  const fmtDay = (day) => inUtc(day, { day: "numeric", month: "short" });

  function closeStats() { stats.slug = ""; stats.loads++; statsBody.replaceChildren(); }
  function openStats() {
    closeStats();
    stats.slug = $("statsSlug").textContent = statsSlug();
    const page = files.find((file) => file.slug === stats.slug);
    setStatsUrl(page ? page.url : new URL("/" + stats.slug, location.href).href);
    period.hidden = true;
    statsTitle.focus();
    loadStats();
  }
  function setStatsUrl(url) { stats.url = $("statsOpen").href = url; }

  async function loadStats() {
    const mine = ++stats.loads, { slug: name, days } = stats;
    const stale = () => mine !== stats.loads || !authed;
    const say = (text, bad) => { statsNote.textContent = text; statsNote.classList.toggle("bad-news", !!bad); };
    const failed = (text, retry, ...body) => {
      const hadFocus = period.contains(document.activeElement);
      say(text, true); period.hidden = true; $("statsRetry").hidden = !retry;
      statsBody.replaceChildren(...body);
      if (hadFocus) (retry ? $("statsRetry") : statsTitle).focus();
    };
    if (!statsBody.firstChild) say("Loading…");
    $("statsLinks").hidden = false; $("statsRetry").hidden = true;
    statsBody.setAttribute("aria-busy", "true");
    try {
      // The second answer goes back twice as far, to compare with the period before.
      const path = filePath(name) + "/stats?days=";
      const [res, longer] = await Promise.all([api(path + days), api(path + days * 2)]);
      const data = await res.json().catch(() => ({}));
      const both = longer.ok ? await longer.json() : null;
      if (stale()) return;
      if (res.status === 401) return onAuthLost();
      if (res.status === 404 || res.status === 400) { // 400: no page can have this name
        const off = res.status === 404 && data.detail !== "not found";
        $("statsLinks").hidden = !off;
        return failed(off ? "This server doesn't count opens." : "There is no page with this name.");
      }
      if (!res.ok) {
        return failed("The stats can't be read right now.", true,
          card("The page itself still works", el("p", "", "Visitors can open it as usual. Only its numbers are missing for the moment.")));
      }
      setStatsUrl(data.url);
      period.hidden = !data.total_opens;
      say(data.total_opens ? plural(data.total_opens, "open") + " in all. Last opened " + lastOpened(data) + "." : "No opens yet.");
      // Only with still older opens: otherwise counting may have begun within that period.
      const before = both && both.total_opens > both.opens
        ? both.daily.reduce((sum, d) => sum + (d.day < data.daily[0].day ? d.opens : 0), 0) : null;
      // Another period of the same page: the open table and a typed name stay.
      const tableOpen = !!statsBody.querySelector("details[open]"), typed = $("utmSource") ? $("utmSource").value : "";
      statsBody.replaceChildren(...(data.total_opens ? statsParts(data, before) : neverOpened()));
      if (tableOpen && statsBody.querySelector("details")) statsBody.querySelector("details").open = true;
      if (typed && $("utmSource")) $("utmSource").value = typed;
    } catch (_) { if (!stale()) failed(NETWORK, true); }
    finally { if (!stale()) statsBody.removeAttribute("aria-busy"); }
  }

  function lastOpened({ last_opened: last, daily }) {
    const today = daily[daily.length - 1].day;
    if (last === today) return "today";
    if (daily.length > 1 && last === daily[daily.length - 2].day) return "yesterday";
    return "on " + fmtDay(last) + (last.slice(0, 4) === today.slice(0, 4) ? "" : " " + last.slice(0, 4));
  }

  const card = (title, ...children) => el("section", "cd", el("h2", "", title), ...children);
  const NOT_COUNTED = "Bots and your own opens while you are signed in are not counted, and a repeat open within a minute may not be. Days are in UTC. Nothing that identifies a visitor is stored.";

  function neverOpened() {
    const cards = [card("Nobody has opened it yet",
      el("p", "", "Send somebody the link and come back. Each open shows up here straight away."),
      el("p", "", "Your own opens don't count while you are signed in. To see one counted, open the link in a private window."))];
    if (countsUtm) cards.push(card("Find out which link works", el("p", "", "Name the link for each place you share it, and you see the opens of each one."), tagForm()));
    return [el("div", "two", ...cards), el("p", "small", NOT_COUNTED)];
  }

  function statsParts(data, before) {
    const [, label, name = label] = PERIODS.find(([days]) => days === data.days);
    const weekly = data.days > 30, every = weekly ? "week" : "day";
    const bars = inGroups(data.daily, weekly ? 7 : 1);
    const change = data.opens - before;
    const than = before === null || !(before || data.opens) ? "" : (change ? fmt(Math.abs(change)) + (change > 0 ? " more than" : " fewer than") : "As many as") + " the " + name + " before";
    const opens = el("div", "", el("span", "", "Opens"), el("b", data.opens < 1e5 ? "h" : "h long", fmt(data.opens)));
    if (than) opens.append(el("p", "than near", than));
    const figures = el("div", "fig", opens, el("div", "", el("span", "", "Visitors"), el("b", "", fmt(data.visitors))));
    const main = el("section", "cd");
    main.setAttribute("aria-label", "Opens in the last " + name);
    main.append(el("div", "big", figures, data.opens ? chart(bars, every) : el("p", "none", "Nobody opened this page in the last " + name + ".")));
    if (than) main.append(el("p", "than far", than)); // under the chart on a phone
    const note = el("p", "small", "Visitors are approximate: somebody who comes back on another day counts again. " + NOT_COUNTED);
    if (!data.opens) return [main, note];

    main.append(table(bars, every));
    const named = data.referrers.reduce((sum, entry) => sum + entry.opens, 0);
    // The server sends the 20 most frequent names, so a full list may leave some out.
    const rest = data.referrers.length < 20 ? "Opened directly, or not known" : "All others, or not known";
    const links = [card("Linked from", ...ranked(data.referrers, "m", [rest, data.opens - named]))];
    if (countsUtm || data.utm_sources.length) {
      links.push(card("Your tagged links", ...ranked(data.utm_sources, "m"),
        ...(countsUtm ? [el("p", "", "Name the link you share, and its opens are counted here."), tagForm()] : [])));
    }
    const parts = [main, el("div", "two", ...links)];
    const devices = data.devices.map(({ name, opens }) => ({ name: name[0].toUpperCase() + name.slice(1), opens }));
    const kinds = [["Devices", devices], ["Browsers", data.browsers], ["Systems", data.systems]].filter(([, names]) => names.length);
    if (kinds.length) parts.push(el("div", "three", ...kinds.map(([title, names]) => card(title, ...ranked(names, "")))));
    return [...parts, note];
  }

  // Days, or weeks counted back from today. The first week can be a shorter one.
  function inGroups(daily, size) {
    const groups = [];
    for (let end = daily.length; end > 0; end -= size) {
      const days = daily.slice(Math.max(0, end - size), end), first = days[0].day, last = days[days.length - 1].day;
      const sum = (key) => days.reduce((total, d) => total + d[key], 0);
      groups.unshift({
        start: fmtDay(first), opens: sum("opens"), visitors: sum("visitors"),
        when: size === 1 ? inUtc(first, { weekday: "long" }) + ", " + fmtDay(first) : fmtDay(first) + " to " + fmtDay(last),
      });
    }
    return groups;
  }

  // The round number at the top of the chart. Half of it is a whole number, too.
  function roundUp(most) {
    for (let unit = 1; ; unit *= 10) {
      const top = [2, 4, 6, 8, 10, 12, 16].find((n) => n * unit >= most);
      if (top) return top * unit;
    }
  }

  let hideTip = () => {};
  function chart(bars, every) {
    const n = bars.length, top = roundUp(Math.max(...bars.map((bar) => bar.opens)));
    const peak = bars.reduce((best, bar, i) => (bar.opens > bars[best].opens ? i : best), 0);
    const labelEvery = { 7: 1, 30: 7, 13: 3, 52: 8 }[n];
    const plot = el("div", "pl" + (n > 7 ? " many" : "")), tip = el("div", "tp");
    bars.forEach((bar, i) => {
      const column = el("div", "br"), slot = el("div", "sl", column);
      column.style.height = bar.opens / top * 100 + "%";
      if (i === peak) {
        const label = el("span", "pk", fmt(bar.opens));
        label.style.bottom = "calc(" + bar.opens / top * 100 + "% + 6px)";
        slot.append(label);
      }
      if ((n - 1 - i) % labelEvery === 0) slot.append(el("span", "x", bar.start));
      if (i === 0 || i === n - 1) slot.append(el("span", "x end", bar.start)); // all a phone has room for
      plot.append(slot);
    });
    const axis = [1, 0.5, 0].map((part) => {
      const line = el("div", "y", el("span", "", fmt(top * part)));
      line.style.top = "calc(22px + (100% - 48px) * " + (1 - part) + ")";
      return line;
    });
    const box = el("div", "ch", ...axis, plot);
    box.style.setProperty("--axis", Math.max(20, fmt(top).length * 8) + "px");
    box.setAttribute("role", "img");
    box.setAttribute("aria-label", "Opens each " + every + ". Most: " + fmt(bars[peak].opens) + ", " + bars[peak].when + ". All numbers are in the table below.");

    // Works for a mouse and for a finger that slides over the bars.
    const point = (e) => {
      const area = plot.getBoundingClientRect(), width = area.width / n;
      const i = Math.min(n - 1, Math.max(0, Math.floor((e.clientX - area.left) / width))), slot = plot.children[i];
      if (slot.classList.contains("on")) return;
      hideTip();
      slot.classList.add("on"); plot.classList.add("at");
      tip.replaceChildren(el("b", "", plural(bars[i].opens, "open")), el("span", "", bars[i].when), el("span", "", plural(bars[i].visitors, "visitor")));
      plot.after(tip);
      // Above the bar, or beside it where the totals are above the chart.
      const middle = (i + 0.5) * width, beside = width / 2 + 8, room = plot.offsetLeft;
      let left = middle - tip.offsetWidth / 2;
      if (window.innerWidth <= 1099) left = middle + beside + tip.offsetWidth <= area.width ? middle + beside : middle - beside - tip.offsetWidth;
      tip.style.left = Math.min(Math.max(left + room, 0), room + area.width - tip.offsetWidth) + "px";
      hideTip = () => { slot.classList.remove("on"); plot.classList.remove("at"); tip.remove(); hideTip = () => {}; };
    };
    plot.addEventListener("pointermove", point);
    plot.addEventListener("pointerdown", point);
    plot.addEventListener("pointercancel", () => hideTip()); // the finger scrolls the page instead
    plot.addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") hideTip(); });
    return box;
  }
  // A finger leaves no "pointerleave" worth acting on: the next tap elsewhere hides the tip.
  document.addEventListener("pointerdown", (e) => { if (!e.target.closest(".pl")) hideTip(); }, true);

  function table(bars, every) {
    const title = every === "day" ? "Day" : "Week";
    const head = el("tr", "", ...[title, "Opens", "Visitors"].map((name) => { const th = el("th", "", name); th.scope = "col"; return th; }));
    const lines = [...bars].reverse().map((bar) => el("tr", "", el("td", "", bar.when), el("td", "", fmt(bar.opens)), el("td", "", fmt(bar.visitors))));
    return el("details", "", el("summary", "", "Show the numbers for each " + every), el("table", "", el("thead", "", head), el("tbody", "", ...lines)));
  }

  // Names with a bar each, the longest first. `rest` is the opens that have no name.
  function ranked(names, className, rest) {
    const most = Math.max(...names.map((entry) => entry.opens), rest ? rest[1] : 0);
    const line = (name, opens, kind) => {
      const fill = el("i"), text = el("span", kind, name);
      fill.style.width = Math.max(opens / most * 100, 2) + "%"; text.title = name;
      return el("li", "", fill, text, el("span", "", fmt(opens)));
    };
    const lines = names.map(({ name, opens }) => line(name === "other" ? "Other" : name, opens, className));
    const SHOWN = 6, extra = lines.length > SHOWN ? lines.slice(SHOWN - 1) : [];
    extra.forEach((node) => { node.hidden = true; });
    if (rest && rest[1] > 0) { lines.push(line(rest[0], rest[1], "")); lines[lines.length - 1].className = "rest"; }
    const parts = lines.length ? [el("ul", "rk", ...lines)] : [];
    if (extra.length) {
      const more = button("g more", "Show " + extra.length + " more", () => {
        extra.forEach((node) => { node.hidden = false; });
        more.remove();
        extra[0].tabIndex = -1; extra[0].focus(); // the button had the focus
      });
      parts.push(more);
    }
    return parts;
  }

  // Copies the page's link with a name on it, which the server then counts.
  function tagForm() {
    const ask = el("form", "ff tg"), label = el("label", "m", "?utm_source="), input = el("input", "m"), copy = el("button", "b b2", "Copy link");
    const wrong = el("p", "err");
    label.htmlFor = input.id = "utmSource"; wrong.id = "utmWrong"; wrong.setAttribute("role", "alert");
    input.type = "text"; input.placeholder = "newsletter"; input.autocomplete = "off"; input.autocapitalize = "off"; input.spellcheck = false;
    input.setAttribute("aria-label", "Name for this link"); input.setAttribute("aria-describedby", wrong.id);
    copy.type = "submit";
    input.addEventListener("input", () => { wrong.textContent = ""; });
    ask.addEventListener("submit", (e) => {
      e.preventDefault();
      const name = input.value.trim();
      // The same names as the server counts: see _SOURCE in app/analytics.py.
      const ok = /^[\p{L}\p{N}_][\p{L}\p{N}_ .-]{0,59}$/u.test(name);
      wrong.textContent = ok ? "" : name ? "Use up to 60 letters, numbers, spaces, dots, - and _." : "Give the link a name first, such as newsletter.";
      if (!ok) return input.focus();
      copyText(stats.url + "?utm_source=" + encodeURIComponent(name), copy);
    });
    ask.append(label, input, copy);
    return el("div", "", ask, wrong);
  }

  // --- prompts -------------------------------------------------------------
  const PROMPTS = [
    {
      title: "Explain unfamiliar code",
      desc: "Turn a subsystem into a page you read once.",
      body: `I don't understand how our rate limiter actually works. Read the relevant code and produce a single HTML explainer page: a diagram of the token-bucket flow, the 3–4 key code snippets annotated, and a "gotchas" section at the bottom. Optimize it for someone reading it once.`,
    },
    {
      title: "Prioritize a backlog",
      desc: "Draggable Now / Next / Later / Cut board.",
      body: `I need to reprioritize these 30 Linear tickets. Make me an HTML file with each ticket as a draggable card across Now / Next / Later / Cut columns. Pre-sort them by your best guess. Add a "copy as markdown" button that exports the final ordering with a one-line rationale per bucket.`,
    },
    {
      title: "Edit a config safely",
      desc: "Form editor that warns on broken dependencies.",
      body: `Here's our feature flag config. Build a form-based editor for it, group flags by area, show dependencies between them, warn me if I enable a flag whose prerequisite is off. Add a "copy diff" button that gives me just the changed keys.`,
    },
    {
      title: "Tune a prompt",
      desc: "Side-by-side editor with live template preview.",
      body: `I'm tuning this system prompt. Make a side-by-side editor: editable prompt on the left with the variable slots highlighted, three sample inputs on the right that re-render the filled template live. Add a character/token counter and a copy button.`,
    },
    {
      title: "Compare directions",
      desc: "Six labeled variations, side by side.",
      body: `I'm not sure what direction to take the onboarding screen. Generate 6 distinctly different approaches — vary layout, tone, and density — and lay them out as a single HTML file in a grid so I can compare them side by side. Label each with the tradeoff it's making.`,
    },
    {
      title: "Plan a feature",
      desc: "Readable plan with mockups and snippets.",
      body: `Create a thorough implementation plan in a HTML file, be sure to make some mockups, show data flow and add important code snippets I might want to review. Make it easy to read and digest.`,
    },
    {
      title: "Review a PR",
      desc: "Annotated diff, findings by severity.",
      body: `Help me review this PR by creating an HTML artifact that describes it. I'm not very familiar with the streaming/backpressure logic so focus on that. Render the actual diff with inline margin annotations, color-code findings by severity and whatever else might be needed to convey the concept well.`,
    },
    {
      title: "Tweak an animation",
      desc: "Live sliders for a checkout-button effect.",
      body: `I want to prototype a new checkout button, when clicked it does a play animation and then turns purple quickly. Create a HTML file with several sliders and options for me to try different options on this animation, give me a copy button to copy the parameters that worked well.`,
    },
  ];

  PROMPTS.forEach((p) => {
    const copy = button("b b2 bt", icon("copy"), () => copyText(p.body, copy));
    copy.append("Copy");
    copy.setAttribute("aria-label", "Copy the prompt " + p.title);
    promptList.append(el("article", "card", el("div", "", el("div", "", el("h2", "", p.title), el("p", "", p.desc)), copy), el("p", "", p.body)));
  });

  // --- start ---------------------------------------------------------------
  setHost(location.host);
  document.querySelectorAll(".origin").forEach((node) => { node.textContent = location.origin; });
  (async function init() {
    try {
      const res = await api("/api/session");
      const data = await res.json();
      data.authenticated ? showApp() : showLogin();
    } catch (_) { showLogin(); }
  })();
})();
