(function () {
  const $ = (id) => document.getElementById(id);
  const signout = $("signout"), tabPages = $("tabPages"), tabPrompts = $("tabPrompts"),
        loginView = $("loginView"), loginForm = $("loginForm"), loginKey = $("loginKey"), loginBtn = $("loginBtn"), loginNote = $("loginNote"),
        appView = $("appView"), promptsView = $("promptsView"), promptList = $("promptList"), foot = $("foot"),
        form = $("form"), dropBar = $("dropBar"), result = $("result"), statusEl = $("status"),
        fileInput = $("file"), slug = $("slug"), password = $("password"), submit = $("submit"),
        resultLink = $("resultLink"), openLink = $("openLink"),
        pageList = $("pageList"), pagesTitle = $("pagesTitle"), rep = $("rep"),
        folderList = $("folderList"), foldersTitle = $("foldersTitle"), folderForm = $("folderForm"), folderSlug = $("folderSlug");

  let selectedFile = null, repSlug = null;
  let files = [], total = 0, folders = [];
  let authed = false, loaded = false, loads = 0;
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
  const plural = (n, word) => n + " " + word + (n === 1 ? "" : "s");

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
  function applyView() {
    const onPrompts = location.hash === "#prompts";
    promptsView.hidden = !onPrompts;
    loginView.hidden = onPrompts || authed;
    appView.hidden = onPrompts || !authed;
    signout.hidden = !authed;
    foot.hidden = !onPrompts && (!authed || (loaded && !files.length));
    [[tabPages, !onPrompts], [tabPrompts, onPrompts]].forEach(([tab, on]) => {
      if (on) tab.setAttribute("aria-current", "page"); else tab.removeAttribute("aria-current");
    });
    if (!loginView.hidden) loginKey.focus();
  }
  window.addEventListener("hashchange", () => { closeMenu(); applyView(); window.scrollTo(0, 0); });

  function setHost(host) { document.querySelectorAll(".host").forEach((node) => { node.textContent = host + "/"; }); }

  function showLogin() {
    authed = false;
    setStatus(""); setLoginNote("");
    setFile(null); slug.value = ""; password.value = "";
    files = []; folders = []; loaded = false; highlight = "";
    closeMenu(); closePanel(); pageList.replaceChildren(); folderList.replaceChildren();
    applyView();
  }
  function showApp() {
    authed = true;
    pageList.replaceChildren(el("p", "msg", "Loading…"));
    $("pagesSome").hidden = false; $("pagesNone").hidden = true;
    applyView();
    loadPages();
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
    catch (_) { btn.lastChild.textContent = "Copy failed"; setStatus("Couldn't copy. This needs HTTPS and your browser's permission.", true); }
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
      if (item.href) { node.href = item.href; node.target = "_blank"; node.rel = "noopener"; } else node.type = "button";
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

  function pageRow(item) {
    const name = "/" + item.slug, more = "page-more-" + item.slug;
    const title = el("span", "name", link(name, item.url));
    if (item.protected) {
      const lock = icon("lock");
      lock.removeAttribute("aria-hidden"); lock.setAttribute("role", "img"); lock.setAttribute("aria-label", "Has a password");
      title.append(lock);
    }
    const folder = folders.find((f) => f.pages.some((page) => page.slug === item.slug));
    const row = el("div", "p" + (item.slug === highlight ? " new" : ""), title, el("span", "sz", fmtSize(item.size)), folderPicker(item, folder ? folder.slug : ""));
    row.append(rowActions(item, item.slug, more, [
      { label: "Open page", icon: "open", href: item.url },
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
    pageList.replaceChildren(...files.map(pageRow));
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
