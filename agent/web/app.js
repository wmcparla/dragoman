// The web page (docs/web.md). Everything from the switch, UniFi or the server goes in as text, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
let state = null, tab = "status", seen = "", setup = null;

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v === null || v === undefined) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

// What the page shows now, without the parts that are not there.
const put = (el, ...children) => el.replaceChildren(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false));

const link = (url, words, attrs) => h("a", { href: /^https:\/\//.test(url) ? url : "#", target: "_blank", rel: "noopener noreferrer", ...attrs }, words);

const LABELS = { INFORM_URL: "Controller", DEVICE_HOSTNAME: "Name before adoption", CONTROLLER_URL: "Controller's web address", CONTROLLER_API_KEY: "Controller's API key" };
const PARTS = [[/_HOST$/, "Address of the switch"], [/_USER$/, "User name"], [/_ENABLE_PW$/, "Enable password"], [/_PW$/, "Password"], [/^SNMP_COMMUNITY$/, "Read-only SNMP community"], [/_UPLINK$/, "Port to your router"], [/_PROTECT$/, "Ports never to change"]];
const label = (r) => LABELS[r.name] || (r.main && (PARTS.find(([p]) => p.test(r.name)) || [])[1]);

// `code` and docs/x.md in the words of a setting
function words(text) {
  return text.split(/(`[^`]+`)/).map((part) => {
    if (!/^`.+`$/.test(part)) return part;
    const inner = part.slice(1, -1);
    return /^docs\/[a-z0-9_-]+\.md$/.test(inner) ? link(`${state.docs}/${inner.slice(5)}`, inner) : h("code", {}, inner);
  });
}

// An address in a text from the server becomes a link.
function linked(text) {
  return text.split(/(https:\/\/[^\s"]+[^\s".,;:?!)])/).map((p) => (/^https:\/\/github\.com\//.test(p) ? link(p, p) : p));
}

async function ask(path, body) {
  let got;
  try {
    const answer = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    got = await answer.json();
    if (!answer.ok) got = { ...got, error: got.error || "That did not work.", status: answer.status };
  } catch (e) {
    got = { error: "dragoman does not answer. Is the container running?", status: 0 };
  }
  return got;
}

// A form that sends, says what is wrong, and is off while it waits.
function form(attrs, children, send) {
  const say = h("div", { class: "say", role: "alert" });
  const el = h("form", { ...attrs, onsubmit: async (e) => {
    e.preventDefault();
    const buttons = [...el.querySelectorAll("button")], main = e.submitter || buttons[0], was = main.textContent;
    say.replaceChildren();
    buttons.forEach((b) => { b.disabled = true; });
    main.textContent = attrs.wait || "Working…";
    const wrong = await send(el, main);
    buttons.forEach((b) => { b.disabled = false; });
    main.textContent = was;
    if (wrong) say.replaceChildren(...linked(wrong));
  } }, children, say);
  return el;
}

const field = (name, label, attrs, hint) => [h("label", { for: name }, label), h("input", { id: name, name, autocomplete: "off", autocapitalize: "none", spellcheck: "false", ...attrs }), hint && h("p", { class: "hint" }, hint)];
const tick = (name, label, attrs) => h("label", { class: "tick" }, h("input", { type: "checkbox", name, ...attrs }), h("span", {}, label));
const speed = (p) => (!p.up ? "no link" : !p.speed ? "link" : p.speed >= 1000 ? `${p.speed / 1000} Gbit/s` : `${p.speed} Mbit/s`);
const devices = (n) => (n ? `${n} device${n === 1 ? "" : "s"}` : "");

// The switch, drawn. With `pick` its ports are buttons.
function plate(ports, { pick, picked, can } = {}) {
  const two = ports.length > 12;
  return h("div", { class: "plate" }, h("div", { class: two ? "holes two" : "holes" }, ports.map((p) => {
    const named = [`Port ${p.n}`, p.name && p.name !== `Port ${p.n}` ? p.name : "", speed(p), devices(p.clients), p.uplink ? "leads to your router" : ""].filter(Boolean).join(", ");
    const cls = `hole${p.up ? " up" : ""}${p.uplink ? " uplink" : ""}${p.n === picked ? " picked" : ""}`;
    const inside = [h("b", {}, String(p.n)), two ? null : h("span", {}, speed(p))];
    return pick ? h("button", { type: "button", class: cls, title: named, "aria-label": named, "aria-pressed": String(p.n === picked), disabled: can && !can.includes(p.n), onclick: () => pick(p.n) }, inside)
      : h("span", { class: cls, title: named, role: "img", "aria-label": named }, inside);
  })));
}

const key = (third, words) => h("ul", { class: "key" }, [["up", "Link"], ["", "No link"], [third, words]].map(([cls, label]) => h("li", {}, h("i", { class: cls }), label)));

const table = (ports) => h("table", {}, h("thead", {}, h("tr", {}, ["Port", "Name", "Link", "Devices"].map((t) => h("th", { scope: "col" }, t)))),
  h("tbody", {}, ports.map((p) => h("tr", {}, h("td", {}, String(p.n)), h("td", {}, p.name || ""), h("td", {}, speed(p) + (p.uplink ? ", to your router" : "")), h("td", {}, p.clients ? String(p.clients) : "")))));

// --- setup -----------------------------------------------------------------------------------------------------------

const STEPS = ["Switch", "Login", "Ports", "Controller", "Password"];

function setupHead(at) {
  put($("bar"), h("strong", {}, "dragoman"), h("span", { class: "on" }, "Setup"));
  put($("top"), h("ol", { class: "steps" }, STEPS.map((s, i) => h("li", { class: i < at ? "done" : null, "aria-current": i === at ? "step" : null }, `${i + 1}. ${s}`))),
    h("h1", {}, "Set up your switch in UniFi"));
}

function show(at, ...cards) {
  setupHead(at);
  put($("main"), ...cards);
  const first = $("main").querySelector("input, select");
  if (first) first.focus();
  window.scrollTo(0, 0);
}

const step = (what, more) => ask("/api/setup", { do: what, id: setup.id, ...more });
const again = () => h("button", { type: "button", onclick: () => { setup = null; pickSwitch(); } }, "Start over");

function pickSwitch() {
  setup = setup || {};
  show(0, form({ class: "card", wait: "One moment…" }, [
    h("p", {}, "dragoman makes a switch you already own show up in UniFi. Setup only reads from the switch. It changes nothing on it."),
    h("label", { for: "kind" }, "Which switch is it?"),
    h("select", { id: "kind", name: "kind" }, state.switches.map(([label, kind]) => h("option", { value: kind }, label))),
    h("p", { class: "hint" }, "Not in the list? ", link("https://github.com/wmcparla/dragoman#does-it-work-with-my-switch", "See which switches work")),
    ...field("host", "IP address of the switch", { required: true, placeholder: "192.168.1.20", inputmode: "url", value: setup.host || "" }),
    h("button", { class: "main" }, "Next")],
  async (f) => {
    const kind = f.kind.value, got = await ask("/api/setup", { do: "start", kind });
    if (got.error) return got.error;
    setup = { ...got, kind, host: f.host.value };
    return address();
  }));
  if (setup.kind) $("kind").value = setup.kind;
}

async function address() {
  const got = await step("address", { host: setup.host });
  if (got.prepare) {
    const url = `${setup.guide}`;
    show(1, form({ class: "card", wait: "Trying…" }, [h("h2", {}, "Get the switch ready first"), h("p", {}, got.error), h("pre", { tabindex: "0" }, got.prepare),
      h("p", {}, link(url, "The guide for this switch")), h("div", { class: "row actions" }, h("button", { class: "main" }, "Try again"), again())], address));
    return null;
  }
  if (got.error) return got.error;
  setup.certificate = got.certificate;
  login();
  return null;
}

function login() {
  show(1, form({ class: "card", wait: "Reading the switch… This can take a minute" }, [
    h("h2", {}, `Log in to ${setup.host}`),
    h("p", {}, "Before you log in, get the switch ready and make a backup of it. ", link(setup.guide, "How to do that")),
    setup.certificate && h("div", { class: "say note" }, `The switch answered with ${setup.certificate}. From now on dragoman only trusts this certificate.`),
    setup.user && field("user", "User name", { required: true, value: setup.name }),
    field("password", setup.snmp ? "Read-only SNMP community" : "Password", { type: "password", required: !setup.empty, autocomplete: "new-password" }, setup.empty ? "Leave it empty if the switch has none." : null),
    setup.enable && field("enable", "Enable password, if the switch has one", { type: "password", autocomplete: "new-password" }),
    h("div", { class: "row actions" }, h("button", { class: "main" }, "Read the switch"), again())],
  async (f) => {
    const got = await step("login", { user: f.user ? f.user.value : "", password: f.password.value, enable: f.enable ? f.enable.value : "" });
    if (got.error) return `${got.error.charAt(0).toUpperCase()}${got.error.slice(1)}`;
    setup.look = got;
    setup.picked = got.uplink;
    ports();
    return null;
  }));
}

function ports() {
  const look = setup.look, say = h("p", { role: "status" });
  let box = null;
  const draw = () => {
    const old = box, focused = old && old.contains(document.activeElement) ? document.activeElement.querySelector("b").textContent : null;
    box = plate(look.ports, { picked: setup.picked, pick: (n) => { setup.picked = n; draw(); } });
    if (old) { const at = old.scrollLeft; old.replaceWith(box); box.scrollLeft = at; }
    if (focused) [...box.querySelectorAll("button")].find((b) => b.querySelector("b").textContent === focused).focus();
    const p = look.ports.find((x) => x.n === setup.picked);
    say.textContent = p ? `Port ${p.n}${p.name && p.name !== `Port ${p.n}` ? ` (${p.name})` : ""}: ${speed(p)}${p.clients ? `, ${devices(p.clients)} behind it` : ""}.` : "No port selected yet.";
  };
  draw();
  show(2,
    look.listed && h("section", { class: "card" }, h("h2", {}, "Are all the ports here?"),
      h("p", {}, look.bridge ? "These are the ports in the switch's bridge. To keep a port out of UniFi, remove it from the list." : "This should be every port on the front, in order, including the uplink module. If it isn't, correct the list. The guide shows how to write it."),
      form({ wait: "Reading the switch again…" }, [field("list", "Ports", { value: look.list, required: true }), h("button", {}, "Read again with this list")],
        async (f) => {
          const got = await step("ports", { ports: f.list.value });
          if (got.error) return got.error;
          setup.look = { ...look, ...got };
          setup.picked = got.uplink;
          ports();
          return null;
        })),
    form({ class: "card" }, [h("h2", {}, "Which port leads to your router?"),
      h("p", {}, `dragoman never cuts off the port you choose here. `, look.uplink ? `Port ${look.uplink} looks like the right one. ` : "", `UniFi will show this switch as a ${look.model}.`),
      box, key("picked", "Your choice"), say, h("details", {}, h("summary", {}, "Show all ports as a list"), table(look.ports)),
      h("div", { class: "row actions" }, h("button", { class: "main" }, "Next"), again())],
    async () => {
      if (!setup.picked) return "Select a port.";
      const got = await step("uplink", { port: setup.picked });
      if (got.error) return got.error;
      controller();
      return null;
    }));
  const at = box.querySelector(".picked");        // on a phone it may be outside the part that shows
  if (at) box.scrollLeft = at.offsetLeft - box.offsetLeft - box.clientWidth / 2 + at.offsetWidth / 2;
}

function controller() {
  let anyway = false;
  const more = h("div", {});
  show(3, form({ class: "card", wait: "Looking for it…" }, [h("h2", {}, "Where is your UniFi controller?"),
    field("address", "IP address of the controller", { required: true, value: setup.inform || state.inform, inputmode: "url", placeholder: "192.168.1.1" }, "The UniFi router or server that runs the Network app."),
    more, h("div", { class: "row actions" }, h("button", { class: "main" }, "Next"), again())],
  async (f) => {
    setup.inform = f.address.value;
    const got = await step("controller", { address: f.address.value, anyway: anyway && f.anyway.checked });
    if (got.anyway) {
      anyway = true;
      more.replaceChildren(tick("anyway", "Use this address anyway"));
    }
    if (got.error) return got.error;
    if (got.web) copy(got.web); else password(false);
    return null;
  }));
}

function copy(web) {
  const sites = h("div", {});
  show(3, form({ class: "card", wait: "Trying…" }, [h("h2", {}, "Copy the switch's port settings into UniFi?"),
    h("p", {}, "When a switch is new in UniFi, all its ports have default settings there. After you adopt the switch, dragoman can fill in the port names and VLANs it has now. It changes nothing else in UniFi."),
    h("p", {}, `Found ${web.name} at ${web.url}.`),
    h("p", { class: "hint" }, `Its certificate: sha256 ${web.pin}. From now on dragoman only trusts this one.`),
    web.console ? field("key", "API key", { type: "password", autocomplete: "new-password" }, "In UniFi: Integrations (in some versions under Settings > Control Plane), \"Create API Key\". It gives admin access, and is stored in this container's state folder.")
      : [field("user", "User name of a local admin", {}), field("password", "Password", { type: "password", autocomplete: "new-password" }, "Use an account without two-factor sign-in. The password is stored in this container's state folder.")],
    sites, h("div", { class: "row actions" }, h("button", { class: "main" }, "Copy port settings"), h("button", { type: "button", onclick: () => password(false) }, "Skip, I'll do it myself"))],
  async (f) => {
    const got = await step("copy", web.console ? { key: f.key.value, site: f.site ? f.site.value : "" } : { user: f.user.value, password: f.password.value, site: f.site ? f.site.value : "" });
    if (got.error) return got.error;
    if (got.sites) {
      sites.replaceChildren(h("label", { for: "site" }, "Which site is the switch for?"), h("select", { id: "site", name: "site" }, got.sites.map(([name, label]) => h("option", { value: name }, label))));
      $("site").focus();
      return null;
    }
    password(true, got.missing);
    return null;
  }));
}

function password(copied, missing) {
  show(4, form({ class: "card", wait: "Saving…" }, [h("h2", {}, "Choose a password for this page"),
    missing && missing.length ? h("div", { class: "say note" }, `UniFi has no network for VLAN ${missing.join(", ")}, which the switch uses. Create ${missing.length === 1 ? "it" : "them"} in UniFi under Settings > Networks; until then, ports in ${missing.length === 1 ? "that VLAN" : "those VLANs"} are not copied.`) : null,
    h("p", {}, "Anyone on your network can open this page and see the status of the switch. To change settings, they need this password."),
    field("password", "Password", { type: "password", minlength: "8", required: true, autocomplete: "new-password" }, "At least 8 characters. This page isn't encrypted, so don't reuse a password from somewhere else."),
    field("twice", "Repeat the password", { type: "password", required: true, autocomplete: "new-password" }),
    h("div", { class: "row actions" }, h("button", { class: "main" }, "Finish"), again())],
  async (f) => {
    if (f.password.value !== f.twice.value) return "The passwords don't match.";
    const got = await step("finish", { password: f.password.value, copy: copied });
    if (got.error) return got.error;
    setup = null;
    seen = "";
    tab = "status";
    await refresh();
    return null;
  }));
}

// --- the page of a switch that is set up -------------------------------------------------------------------------------

const TABS = { status: ["Status", status], changes: ["Changes", changes], test: ["Test", test], report: ["Report", reportPage], settings: ["Settings", settings] };
const LIVE = ["status", "test"];          // drawn again when something changed

function head() {
  const model = state.switch.filter(Boolean).join(", ");
  put($("bar"), h("strong", {}, "dragoman"),
    h("nav", { "aria-label": "Menu" }, Object.entries(TABS).map(([key, [label]]) => h("button", { "aria-current": key === tab ? "page" : null, onclick: () => { tab = key; draw(); } }, label))));
  put($("top"),
    h("div", { class: "title" }, h("h1", {}, state.name), h("span", { class: "quiet small" }, `dragoman ${state.version}`)),
    h("p", { class: "quiet" }, model || state.kind, state.shown ? `, shown in UniFi as a ${state.shown}` : ""));
}

function draw() {
  head();
  TABS[tab][1]();
}

let logCard = null;          // kept, so that reading on in the log is not disturbed
const WORD = { ok: "Works", bad: "Fix this", note: "Note", more: "" };

function status() {
  const { lines, todo } = state.check;
  const at = $("main").querySelector(".plate") ? $("main").querySelector(".plate").scrollLeft : 0, list = $("list") && $("list").open;
  put($("main"),
    todo.length ? h("section", { class: "card todo" }, h("h2", {}, `${todo.length} thing${todo.length === 1 ? "" : "s"} to fix`),
      todo.length === 1 ? h("p", {}, linked(todo[0])) : h("ol", {}, todo.map((t) => h("li", {}, linked(t))))) : null,
    h("section", { class: "card" }, h("h2", {}, "Checks"),
      h("ul", { class: "look" }, lines.map(([kind, text]) => h("li", { class: kind }, h("b", {}, WORD[kind]), h("span", {}, linked(text)))))),
    state.ports.length ? h("section", { class: "card" }, h("h2", {}, "Ports"), plate(state.ports), key("uplink", "To your router"), h("details", { id: "list", open: list }, h("summary", {}, "Show all ports as a list"), table(state.ports)),
      state.read ? h("p", { class: "hint" }, `Last read at ${new Date(state.read * 1000).toLocaleTimeString()}.`) : null) : null,
    logCard || (logCard = h("section", { class: "card" }, h("details", { ontoggle: (e) => { if (e.target.open) readLog(); } }, h("summary", {}, "Log"), h("pre", { id: "log", tabindex: "0", "aria-label": "The log" })), h("p", { class: "hint" }, "Passwords are hidden in this log. Addresses and names are not, so remove them before you share it. ", link(`${state.docs}/check.md`, "More help")))));
  if ($("main").querySelector(".plate")) $("main").querySelector(".plate").scrollLeft = at;
  if (logCard.querySelector("details").open) readLog();
}

async function readLog() {
  const el = logCard.querySelector("pre");
  const got = await ask("/api/log");
  const end = el.scrollHeight - el.scrollTop - el.clientHeight < 40 || !el.textContent;
  el.textContent = got.error || got.lines.join("\n") || "Nothing yet.";
  if (end) el.scrollTop = el.scrollHeight;
}

// The password, asked for where it is needed.
function gate(what, go) {
  if (state.known) { go(); return; }
  const old = state.password;
  const forgot = () => {
    put($("main"), form({ class: "card" }, [h("h2", {}, old ? "A new password for this page" : "Choose a password for this page"),
      h("p", {}, state.proof ? "To show that this is your switch, enter the switch's own password (or SNMP community)." : old ?
        "The switch has no password, or a very common one, so it can't be used to reset this page's password. Delete the file web.json in this container's state folder, then reload this page." :
        "You need it to change settings."),
      state.proof || !old ? [state.proof && field("switch", "Password of the switch", { type: "password", required: true }),
        field("new", "New password for this page", { type: "password", minlength: "8", required: true, autocomplete: "new-password" }, "At least 8 characters. This page isn't encrypted, so don't reuse a password from somewhere else."),
        h("button", { class: "main" }, "Save password")] : null],
    async (f) => {
      const got = await ask("/api/password", { switch: f.switch ? f.switch.value : "", new: f.new.value });
      if (got.error) return got.error;
      await refresh(true);
      return null;
    }));
  };
  if (!old) { forgot(); return; }
  put($("main"), form({ class: "card" }, [h("h2", {}, what), field("password", "Password for this page", { type: "password", required: true, autocomplete: "current-password" }),
    h("div", { class: "row actions" }, h("button", { class: "main" }, "Next"), h("button", { type: "button", onclick: forgot }, "Forgot password?"))],
  async (f) => {
    const got = await ask("/api/login", { password: f.password.value });
    if (got.error) return got.error;
    await refresh(true);
    return null;
  }));
}

function done(text) {
  put($("main"), h("section", { class: "card", role: "status" }, h("h2", {}, "Done"), h("p", {}, text), h("button", { class: "main", onclick: () => { tab = "status"; refresh(true); } }, "Back to Status")));
}

async function act(path, body, text) {
  const got = await ask(path, body);
  if (got.status === 401) { await refresh(true); return null; }
  if (got.error) return got.error;
  done(text);
  return null;
}

function changes() {
  const c = state.changes;
  if (!c.can) {
    put($("main"), h("section", { class: "card" }, h("h2", {}, "Changes from UniFi"), h("p", {}, c.why), c.guide ? h("p", {}, link(c.guide, "The guide for this switch")) : null));
    return;
  }
  gate("Log in to turn changes on or off", () => {
    if (c.on) {
      put($("main"), form({ class: "card" }, [h("h2", {}, "Changes are on"), h("p", {}, "What you change in UniFi is changed on the switch."),
        c.unsaved ? h("div", { class: "say note" }, `Changes are not saved on the switch yet: restarting the switch undoes them. That helps if something goes wrong. When you're happy with how it works, set ${c.unsaved} to 1 under Settings.`) : null,
        h("p", {}, "If you turn changes off, the switch keeps its current settings."), h("button", {}, "Turn changes off")],
      () => act("/api/changes", { do: "off" }, "Changes are off. dragoman is restarting.")));
      return;
    }
    if (c.shown) {
      put($("main"), form({ class: "card" }, [h("h2", {}, "Start with a dry run"), h("p", {}, "Right now dragoman only shows the switch. In a dry run it also tells you what it would change, without changing anything."),
        h("button", { class: "main" }, "Start the dry run")], () => act("/api/changes", { do: "dry" }, "dragoman is restarting. Come back to Changes in two minutes to see what it would change.")));
      return;
    }
    if (!c.adopted || !c.uplink) {
      put($("main"), h("section", { class: "card" }, h("h2", {}, "Changes are off"), h("p", {}, !c.adopted ? "UniFi hasn't adopted this switch yet. Press Adopt in UniFi first, then wait a minute." :
        "First enter the port that leads to your router under Settings, so that dragoman can protect it.")));
      return;
    }
    const p = c.pending, differs = p ? p.differs : null, need = !p || differs.length > 0;
    const port = h("div", { hidden: true }, field("port", "Which port is it plugged into?", { type: "number", min: "1", max: "99" }, "dragoman won't change that port."));
    put($("main"), form({ class: "card" }, [h("h2", {}, "Turn changes on"),
      h("p", {}, "After this, what you change in UniFi is changed on the switch."),
      h("h3", {}, "What changes right away"),
      !p ? h("p", {}, "dragoman hasn't compared UniFi and the switch yet. Wait two minutes and open this page again.") :
        !differs.length ? h("p", {}, "Nothing. UniFi and the switch have the same settings.") :
          [h("p", {}, p.held ? "Nothing yet. UniFi and the switch have different settings, and dragoman waits until they match. Change these in UniFi to match the switch:" : "These settings will change on the switch:"),
            h("ul", {}, differs.map((d) => h("li", {}, d)))],
      p && p.refused.length ? h("div", { class: "say note" }, `dragoman would not make these changes: ${p.refused.join("; ")}`) : null,
      need && tick("agreed", p ? (p.held ? "Turn changes on anyway" : "Yes, make these changes") : "Continue without knowing what will change", { required: true }),
      h("h3", {}, "How is dragoman connected?"),
      c.protect ? [h("label", { class: "tick" }, h("input", { type: "radio", name: "way", value: "uplink", required: true, onchange: () => { port.hidden = true; } }), h("span", {}, `Through port ${c.uplink}, the port to your router`)),
        h("label", { class: "tick" }, h("input", { type: "radio", name: "way", value: "port", onchange: () => { port.hidden = false; } }), h("span", {}, "The computer that runs dragoman is plugged into another port of this switch")), port] :
        [tick("way", `Through port ${c.uplink}, the port to your router`, { required: true }), h("p", { class: "hint" }, "If not, read the guide first. A change could cut dragoman off from the switch.")],
      h("h3", {}, "In case something goes wrong"),
      tick("backup", "I have a backup of the switch, and another way to reach it, such as its serial console", { required: true }),
      h("p", {}, link(c.guide, "The guide for this switch explains both")),
      h("button", { class: "main" }, "Turn changes on")],
    (f) => {
      const through = c.protect ? f.way.value === "uplink" : f.way.checked;
      return act("/api/changes", { do: "on", through_uplink: through, port: through ? null : Number(f.port && f.port.value), agreed: need ? f.agreed.checked : true, differs, backup: f.backup.checked },
        "Changes are on, and dragoman is restarting. Next, try a change on an unused port: the Test page shows you how.");
    }));
  });
}

function settings() {
  gate("Log in to see the settings", async () => {
    put($("main"), h("p", { class: "quiet" }, "Loading…"));
    const got = await ask("/api/settings");
    if (tab !== "settings") return;
    if (got.error) { put($("main"), h("div", { class: "say" }, got.error)); return; }
    const one = (r) => {
      const fixed = r.from === "container", id = `s-${r.name}`;
      const base = { id, name: r.name, disabled: fixed };
      const input = r.choices ? h("select", base, h("option", { value: "" }, `default${r.default ? ` (${r.default})` : ""}`), r.choices.map((c) => h("option", { value: c, selected: c === r.value && r.from !== "" }, c === "1" && r.choices.length === 2 ? "1 (on)" : c === "0" ? "0 (off)" : c)))
        : h("input", { ...base, type: r.secret ? "password" : "text", autocomplete: r.secret ? "new-password" : "off", spellcheck: "false", autocapitalize: "none", value: r.secret ? "" : r.value, placeholder: r.secret ? (r.set ? "saved; enter a new one to change it" : "not set") : r.default });
      input.dataset.was = input.value;
      return h("div", { class: "set" }, h("label", { for: id }, label(r) ? [`${label(r)} `, h("span", { class: "quiet small" }, r.name)] : r.name), input,
        r.secret && r.set && !fixed ? tick(`clear-${r.name}`, "Remove it") : null,
        h("p", { class: "hint" }, fixed ? "Set on the container, so change it there. " : r.from === "found" ? "Found automatically. " : "", words(r.doc.replace(/[.;]? ?[Kk]eep it in an env file\.?/, "."))));
    };
    const main = got.rows.filter((r) => r.main), rest = got.rows.filter((r) => !r.main);
    put($("main"), 
      form({ class: "card", wait: "Saving…" }, [h("h2", {}, "Settings"), h("p", {}, "dragoman restarts when you save. Leave a field empty to use its default."), main.map(one),
        h("details", {}, h("summary", {}, `All other settings (${rest.length})`), rest.map(one)), h("div", { class: "row actions" }, h("button", { class: "main" }, "Save and restart"))],
      (f) => {
        const values = {};
        for (const r of got.rows) {
          const el = f.elements[r.name], clear = f.elements[`clear-${r.name}`];
          if (clear && clear.checked) values[r.name] = null;
          else if (el.value !== el.dataset.was) values[r.name] = el.value === "" ? null : el.value;
        }
        return Object.keys(values).length ? act("/api/settings", { values }, "Saved. dragoman is restarting.") : "Nothing has changed.";
      }),
      form({ class: "card" }, [h("h2", {}, "Restart dragoman"), h("p", {}, "This does not restart the switch."),
        got.repin ? [tick("repin", "Accept the switch's new certificate or key"), h("p", { class: "hint" }, "Only do this if you replaced or reset the switch, or gave it a new certificate. Otherwise someone may be intercepting the connection.")] : null,
        h("div", { class: "row actions" }, h("button", {}, "Restart"))],
      (f) => act("/api/restart", { repin: Boolean(f.repin && f.repin.checked) }, "dragoman is restarting.")),
      form({ class: "card" }, [h("h2", {}, "Adopt again"), h("p", {}, "Use this if you removed the switch in UniFi, or have a new controller. The switch shows up in UniFi as new, and you press Adopt again."),
        tick("sure", "Yes, I want to adopt it again", { required: true }), h("div", { class: "row actions" }, h("button", {}, "Adopt again"))],
      () => act("/api/forget", {}, "In a minute or two the switch shows up in UniFi, ready to adopt.")),
      h("button", { onclick: async () => { await ask("/api/logout", {}); tab = "status"; await refresh(true); } }, "Log out"));
  });
}

// --- the guided test and the report -------------------------------------------------------------------------------------

const RESULT = { worked: "Done: it arrived on the switch", skipped: "Skipped", no: "Did not arrive" };
const NONAME = (who) => `${who} no name on the switch. On most switches the test name stays there afterwards, because dragoman doesn't replace a name with UniFi's default one. That is harmless. To avoid it, skip the name step.`;
let report = null, chosen = null;

function test() {
  put($("main"), h("section", { class: "card", id: "test" }, testBody()));
}

function reportPage() {
  put($("main"), reportCard());
}

function testBody() {
  const t = state.test.now;
  const title = h("h2", {}, "Test a change from UniFi");
  const send = (body, then) => async () => { const got = await ask("/api/test", body); if (!got.error && then) then(); await refresh(true); return got.error; };
  if (!t) {
    if (!state.test.ports.length) return [title, h("p", {}, "In UniFi, you change an unused port and then change it back. This page checks that both changes arrive on the switch."), h("p", {}, state.test.why)];
    if (!state.test.ports.includes(chosen)) chosen = state.test.suggest;
    return [title, h("p", {}, "In UniFi, you change an unused port and then change it back. This page checks that both changes arrive on the switch. It changes nothing itself."),
      h("p", {}, `dragoman suggests port ${state.test.suggest}. You can select another one with nothing plugged in:`), plate(state.ports, { picked: chosen, can: state.test.ports, pick: (n) => { chosen = n; test(); const b = [...$("test").querySelectorAll("button.hole")].find((x) => x.querySelector("b").textContent === String(n)); if (b) b.focus(); } }),
      h("p", { class: "hint" }, state.test.named.includes(chosen) ? `Port ${chosen} already has a name on the switch, so the test can change everything back.` : NONAME(`Port ${chosen} has`)),
      form({}, [h("button", { class: "main", disabled: !chosen }, chosen ? `Test port ${chosen}` : "Select a port")], () => send({ do: "start", port: chosen })())];
  }
  const vlans = (p) => `VLAN ${p.native === null ? "none" : p.native}${p.tagged === "all" ? ", all others tagged" : p.tagged.length ? `, tagged ${p.tagged.join(", ")}` : ""}`;
  const named = (p) => (p.name ? `"${p.name}"` : "no name");
  const todo = { name: `In UniFi, give port ${t.port} another name, such as "dragoman test".`, vlan: `In UniFi, give port ${t.port} another native VLAN.`, back: `In UniFi, change port ${t.port} back: name ${t.was.name ? named(t.was) : `"Port ${t.port}"`}, ${vlans(t.was)}.` };
  return [title, h("p", {}, `Port ${t.port} before the test: ${named(t.was)}, ${vlans(t.was)}.`),
    h("ol", {}, ["name", "vlan", "back"].map((s) => h("li", {}, h("span", {}, todo[s]), " ", t[s] ? h("b", {}, `${RESULT[t[s]]}.`) : t.step === s ? h("b", {}, "Waiting for the switch…") : null))),
    t.have ? h("p", {}, `On the switch now: ${named(t.have)}, ${vlans(t.have)}.`) : null,
    t.stale ? h("div", { class: "say note" }, "dragoman hasn't been able to read the switch for a few minutes. Status may say why.") : null,
    !t.was.name && (t.name !== "skipped") ? h("p", { class: "hint" }, NONAME("This port had")) : null,
    t.linked ? h("div", { class: "say note" }, "Something is plugged into this port now. Change the port back, and test another one.") : null,
    t.step && t.late ? h("div", { class: "say note" }, "Nothing has arrived for three minutes. Did you save the change in UniFi? If you did, the log under Status shows what happened.") : null,
    t.step ? h("p", { class: "hint" }, "dragoman reads the switch once a minute, so a change can take two minutes to show up here.") : h("p", {}, t.back === "no" ? "The test is finished. Check the port on the switch itself, because it may not be back to how it was." : "The test is finished. The result goes into your report."),
    h("div", { class: "row actions" }, t.step ? h("button", { onclick: send({ do: "skip" }) }, t.step === "back" ? "It didn't arrive" : "Skip this step") : null,
      t.step ? null : h("button", { class: "main", onclick: () => { tab = "report"; draw(); } }, "Write the report"),
      h("button", { onclick: send({ do: "stop" }, () => { chosen = null; }) }, t.step ? "Stop test" : "Close"))];
}

function reportCard() {
  const out = h("div", {});
  const body = h("div", {}, h("p", { class: "quiet" }, "Loading…"));
  const write = async (f) => {
    const answers = {};
    for (const [name] of report.ask) answers[name] = f.elements[`r-${name}`].value;
    const got = await ask("/api/report", answers);
    if (got.error) return got.error;
    out.replaceChildren(h("h3", {}, got.title), h("pre", { tabindex: "0" }, got.text), h("p", {}, "Nothing has been sent yet. Read it first, because it will be public on GitHub. You need a GitHub account, and it is only sent when you press Create there."),
      got.link ? link(got.link, "Open it on GitHub", { class: "button main" }) : h("p", {}, "The report is too long for a link. Copy it into ", link(got.issues, "a new issue"), "."));
    return null;
  };
  (async () => {
    report = await ask("/api/report", {});
    if (report.error) { body.replaceChildren(h("p", {}, report.error)); return; }
    body.replaceChildren(form({}, [report.ask.map(([name, label]) => [h("label", { for: `r-${name}` }, label), h("input", { id: `r-${name}`, name: `r-${name}`, maxlength: "600", autocomplete: "off" })]),
      h("p", { class: "hint" }, "Leave out names, addresses and passwords."), h("button", { class: "main" }, "Write the report")], write), out);
  })();
  return h("section", { class: "card", id: "report" }, h("h2", {}, "Send a report"),
    h("p", {}, "Your report helps others with the same switch. \"Everything works\" is just as useful as a problem."), body);
}

// --- the loop ----------------------------------------------------------------------------------------------------------

async function refresh(force) {
  const got = await ask("/api/state");
  if (got.error) {
    if (!$("lost")) document.body.prepend(h("div", { class: "say", id: "lost", role: "alert" }, got.error));
    return;
  }
  if ($("lost")) $("lost").remove();
  const was = state, now = JSON.stringify(got);
  state = got;
  if (got.phase === "setup") {
    if (!was || was.phase !== "setup") { setup = null; pickSwitch(); }
    return;
  }
  document.title = `${got.name} - dragoman`;
  if (force || !was || was.phase !== "run") draw();
  else if (now !== seen && LIVE.includes(tab)) TABS[tab][1]();
  seen = now;
}

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 5000);
