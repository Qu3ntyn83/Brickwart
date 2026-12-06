// BrickVault – kleine Helfer ohne Framework
const post = (url, data) => fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) })
  .then(r => { if (r.status === 401) location.href = "/login"; if (!r.ok) throw new Error("Speichern fehlgeschlagen (" + r.status + ")"); return r.json(); });
const fail = e => alert(e.message + "\nBitte Seite neu laden und erneut versuchen.");

function showStates(res) {
  const L = res.labels;
  const chip = document.querySelector("[data-set-state]");
  if (chip) {
    chip.className = "chip " + res.set.state;
    chip.textContent = L[res.set.state] + (res.set.missing ? " · " + res.set.missing + " fehlen" : "");
  }
  const btn = document.querySelector("[data-set-confirm]");
  if (btn) btn.hidden = res.set.state !== "offen";
  const un = document.querySelector("[data-set-unconfirm]");
  if (un) un.hidden = res.set.state !== "komplett";
  for (const [id, f] of Object.entries(res.figs || {})) {
    const el = document.querySelector(`.figur[data-fig="${id}"]`);
    if (!el) continue;
    el.classList.remove("komplett", "unvollstaendig", "offen"); el.classList.add(f.state);
    const c = el.querySelector("[data-fig-state]");
    c.className = "chip " + f.state; c.textContent = L[f.state] + (f.missing ? " · " + f.missing + " fehlen" : "");
  }
}
function paintPart(el, missing, damaged) {
  el.dataset.missing = missing; el.dataset.damaged = damaged;
  el.classList.toggle("fehlt", missing > 0); el.classList.toggle("schaden", damaged > 0);
  el.querySelector("[data-m]").textContent = missing ? missing + " fehlt" : "da";
  const d = el.querySelector("[data-d]"); if (d) d.textContent = damaged ? damaged + " defekt" : "defekt";
}
document.addEventListener("click", e => {
  const step = e.target.closest("[data-step]");
  if (step) {
    const el = step.closest(".teil"), kind = step.dataset.kind, total = +el.dataset.total;
    const cur = +el.dataset[kind], next = Math.max(0, Math.min(total, cur + (+step.dataset.step)));
    if (next === cur) return;
    post("/api/teile/" + el.dataset.id, { [kind]: next }).then(r => { paintPart(el, r.missing, r.damaged); showStates(r); }).catch(fail);
    return;
  }
  const fig = e.target.closest("[data-fig-aktion]");
  if (fig) {
    const el = fig.closest(".figur");
    post("/api/figuren/" + el.dataset.fig, { aktion: fig.dataset.figAktion }).then(r => {
      for (const [id, m] of Object.entries(r.parts)) { const p = document.querySelector(`.teil[data-id="${id}"]`); if (p) paintPart(p, m, +p.dataset.damaged); }
      showStates(r);
      if (!document.querySelector("[data-set-state]")) location.reload();
    }).catch(fail);
    return;
  }
  const conf = e.target.closest("[data-set-confirm],[data-set-unconfirm]");
  if (conf) { post("/api/sets/" + conf.dataset.id, { confirmed: conf.hasAttribute("data-set-confirm") }).then(showStates).catch(fail); return; }
  const label = e.target.closest(".etikett[data-art]");
  if (label) {
    const an = label.getAttribute("aria-pressed") !== "true";
    post("/api/sets/" + label.dataset.set, { art: label.dataset.art, id: label.dataset.id, an }).then(() => label.setAttribute("aria-pressed", an)).catch(fail);
    return;
  }
  const tog = e.target.closest("[data-body-toggle]");
  if (tog) { const on = document.body.classList.toggle(tog.dataset.bodyToggle); tog.setAttribute("aria-pressed", on); return; }
  const open = e.target.closest("[data-dialog]");
  if (open) {
    const d = document.getElementById(open.dataset.dialog), ds = open.dataset, f = d.querySelector("form");
    if (ds.action) f.action = ds.action;
    if (ds.titel) d.querySelector("[data-titel]").textContent = ds.titel;
    if ("coll" in ds && f.elements.collection_id && (ds.coll || f.elements.collection_id.querySelector('option[value=""]'))) f.elements.collection_id.value = ds.coll;
    if ("eol" in ds && f.elements.eol_date) f.elements.eol_date.value = ds.eol;
    if ("note" in ds && f.elements.note) f.elements.note.value = ds.note;
    f.querySelectorAll('input[type=checkbox][name=status]').forEach(c => { c.checked = false; });   // Auswahl vom vorigen Öffnen verwerfen
    const hint = d.querySelector("[data-eol-hinweis]");
    if (hint) hint.textContent = ds.eolListe ? "Laut Community-Liste läuft das Set am " + ds.eolListe + " aus. Ein eigenes Datum hat Vorrang; leer lassen übernimmt die Liste."
      : "Leer lassen, wenn kein Datum bekannt ist.";
    d.showModal(); return;
  }
  const ans = e.target.closest("[data-ansicht]");
  if (ans) { document.cookie = (ans.dataset.ansichtFuer || "") + "ansicht=" + ans.dataset.ansicht + "; path=/; max-age=31536000; samesite=lax"; location.reload(); return; }
  const th = e.target.closest("[data-thema-schalter]");
  if (th) {
    const neu = document.documentElement.dataset.thema === "dunkel" ? "hell" : "dunkel";
    document.documentElement.dataset.thema = neu; try { localStorage.setItem("thema", neu); } catch (err) {}
    themaText(); return;
  }
  if (e.target.closest("[data-close]")) e.target.closest("dialog").close();
});
// Auswahlmodus: Zähler in der Leiste
document.addEventListener("change", e => {
  if (e.target.classList.contains("wahl")) {
    const n = document.querySelectorAll(".wahl:checked").length, out = document.querySelector("[data-anzahl]");
    if (out) out.textContent = n + (n === 1 ? " Set gewählt" : " Sets gewählt");
  }
  if (e.target.form && e.target.form.hasAttribute("data-auto")) e.target.form.submit();
  if (e.target.name === "art" && e.target.closest("[data-artwahl]")) {
    document.querySelectorAll("[data-art-bereich]").forEach(b => b.hidden = b.dataset.artBereich !== e.target.value);
  }
});
// Katalogsuche
const such = document.querySelector("[data-katalogsuche]");
if (such) {
  const box = document.querySelector("[data-treffer]"), hidden = document.querySelector("input[name=set_num]");
  let timer;
  such.addEventListener("input", () => {
    clearTimeout(timer); hidden.value = such.value.trim();
    timer = setTimeout(async () => {
      if (such.value.trim().length < 2) { box.replaceChildren(); return; }
      const rows = await (await fetch("/api/katalog?q=" + encodeURIComponent(such.value))).json();
      box.replaceChildren(...rows.map(r => {
        const b = document.createElement("button"); b.type = "button"; b.setAttribute("aria-pressed", "false");
        const i = document.createElement("img"); i.src = r.img; i.alt = ""; i.loading = "lazy";
        const t = document.createElement("span"); const n = document.createElement("b"); n.textContent = r.set_num + "  " + r.name;
        const s = document.createElement("small"); s.textContent = [r.theme, r.year, r.num_parts ? r.num_parts + " Teile" : ""].filter(Boolean).join(", ");
        t.append(n, document.createElement("br"), s);
        const o = document.createElement("span"); o.className = "chip"; o.textContent = r.owned ? r.owned + "× vorhanden" : "neu";
        b.append(i, t, o);
        b.onclick = () => { hidden.value = r.set_num; such.value = r.set_num; box.querySelectorAll("button").forEach(x => x.setAttribute("aria-pressed", x === b)); };
        return b;
      }));
      if (!rows.length) box.textContent = "Kein Treffer im Katalog. Bei Fremdherstellern „Anderer Hersteller“ wählen.";
    }, 220);
  });
}

// Schalter zeigt, wohin er wechselt
function themaText() { const b = document.querySelector("[data-thema-schalter]"); if (b) b.textContent = document.documentElement.dataset.thema === "dunkel" ? "Hell" : "Dunkel"; }
themaText();

// Statistik: Tooltip für Säulen (Maus und Tastatur), "mehr zeigen" für Themen
const tip = document.querySelector(".tip");
if (tip) {
  const show = el => { tip.textContent = el.dataset.tip; tip.hidden = false; const r = el.getBoundingClientRect();
    const x = Math.min(Math.max(8, r.left + r.width / 2 - tip.offsetWidth / 2), innerWidth - tip.offsetWidth - 8);
    tip.style.left = x + "px"; tip.style.top = Math.max(8, r.top - tip.offsetHeight - 6) + "px"; };
  const hide = () => { tip.hidden = true; };
  document.addEventListener("mouseover", e => { const el = e.target.closest("[data-tip]"); el ? show(el) : hide(); });
  document.addEventListener("focusin", e => { const el = e.target.closest("[data-tip]"); el ? show(el) : hide(); });
  document.addEventListener("scroll", hide, { passive: true });
}
document.addEventListener("click", e => { const b = e.target.closest("[data-zeige-mehr]"); if (b) { document.querySelectorAll("tr.mehr").forEach(r => r.hidden = false); b.remove(); } });

// Zuklappbare Abschnitte merken sich ihren Zustand im Browser
document.querySelectorAll("details[data-merken]").forEach(d => {
  const key = "auf-" + d.dataset.merken;
  try { const v = localStorage.getItem(key); if (v === "0") d.open = false; if (v === "1") d.open = true; } catch (e) {}
  d.addEventListener("toggle", () => { try { localStorage.setItem(key, d.open ? "1" : "0"); } catch (e) {} });
});
// Tag-Liste im zugeklappten Zustand aktuell halten
document.addEventListener("click", e => {
  const t = e.target.closest('.etikett[data-art="tag"]'); if (!t) return;
  setTimeout(() => { const d = t.closest("details"), s = d.querySelector("summary");
    const namen = [...d.querySelectorAll('.etikett[aria-pressed="true"]')].map(x => x.textContent.trim());
    let k = s.querySelector("small"); if (!k) { k = document.createElement("small"); s.append(" ", k); } k.textContent = namen.join(", "); }, 400);
});

// Statistik-Tabellen ohne Blättern: Klick auf den Spaltenkopf sortiert im Browser
document.querySelectorAll("table[data-sortierbar]").forEach(t => {
  const zahl = s => { const n = s.replace(/\./g, "").replace(",", ".").replace(/[^0-9.\-]/g, ""); return n === "" || isNaN(n) ? null : parseFloat(n); };
  t.querySelectorAll("thead th").forEach((th, i) => {
    if (!th.textContent.trim()) return;
    th.dataset.sort = ""; th.tabIndex = 0; th.title = "Nach " + th.textContent.trim() + " sortieren"; th.append(document.createElement("i"));
    const run = () => {
      const auf = th.getAttribute("aria-sort") === "descending" || (!th.hasAttribute("aria-sort") && !th.classList.contains("zahl") && i === 0);
      const body = t.tBodies[0], rows = [...body.rows], txt = r => th.dataset.zeile ? r.dataset[th.dataset.zeile] : r.cells[i].textContent.trim();  // data-zeile: Wert steht an der Zeile (Zähler)
      const num = rows.every(r => txt(r) === "" || zahl(txt(r)) !== null);
      rows.sort((a, b) => { const x = txt(a), y = txt(b);
        if (x === "" || y === "") return (x === "") - (y === "");            // leere Zellen ans Ende
        const d = num ? zahl(x) - zahl(y) : x.localeCompare(y, "de", { numeric: true, sensitivity: "base" }); return auf ? d : -d; });
      rows.forEach(r => { r.hidden = false; body.append(r); });
      document.querySelector("[data-zeige-mehr]")?.remove();
      t.querySelectorAll("thead th").forEach(o => { o.removeAttribute("aria-sort"); const m = o.querySelector("i"); if (m) m.textContent = ""; });
      th.setAttribute("aria-sort", auf ? "ascending" : "descending"); th.querySelector("i").textContent = auf ? "▲" : "▼";
    };
    th.addEventListener("click", run); th.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); run(); } });
  });
});

// Felder im Set: Änderung sofort speichern, kurz grün aufleuchten lassen
document.addEventListener("change", e => {
  const el = e.target.closest(".felder [data-feld]"); if (!el) return;
  const wert = el.type === "checkbox" ? (el.checked ? "1" : "") : el.value;
  post("/api/sets/" + el.closest(".felder").dataset.set + "/feld", { feld: +el.dataset.feld, wert })
    .then(r => { if (el.type !== "checkbox" && el.tagName !== "SELECT") el.value = r.anzeige; showStates(r);
      el.classList.remove("fehler"); el.classList.add("gespeichert"); setTimeout(() => el.classList.remove("gespeichert"), 900); })
    .catch(() => { el.classList.add("fehler"); });
  e.stopPropagation();
});
// Mehrere ändern: zum gewählten Feld die passende Werteingabe zeigen
document.addEventListener("change", e => {
  if (e.target.name !== "feld" || !e.target.closest("[data-massenfeld]")) return;
  document.querySelectorAll("[data-wert-fuer]").forEach(x => { x.hidden = x.dataset.wertFuer !== e.target.value; });
});


// Burgermenü: öffnen/schließen per Knopf, Escape oder Tippen daneben
(function () {
  const kopf = document.querySelector(".kopf"), knopf = kopf && kopf.querySelector(".burger");
  if (!knopf) return;
  const setze = auf => { kopf.classList.toggle("offen", auf); knopf.setAttribute("aria-expanded", auf ? "true" : "false"); knopf.setAttribute("aria-label", auf ? "Menü schließen" : "Menü öffnen"); };
  knopf.addEventListener("click", () => setze(!kopf.classList.contains("offen")));
  document.addEventListener("keydown", e => { if (e.key === "Escape" && kopf.classList.contains("offen")) { setze(false); knopf.focus(); } });
  document.addEventListener("click", e => { if (kopf.classList.contains("offen") && !kopf.contains(e.target)) setze(false); });
  window.matchMedia("(min-width: 861px)").addEventListener("change", () => setze(false));
})();

// Filter der Set-Liste auf schmalen Bildschirmen auf- und zuklappen; der Zustand bleibt über das Neuladen beim Filtern erhalten
(function () {
  const k = document.querySelector("[data-filterknopf]"); if (!k) return;
  const form = k.closest("form"), setze = auf => { form.classList.toggle("auf", auf); k.setAttribute("aria-expanded", auf ? "true" : "false"); try { sessionStorage.setItem("filter-auf", auf ? "1" : ""); } catch (e) {} };
  let auf = false; try { auf = sessionStorage.getItem("filter-auf") === "1"; } catch (e) {}
  setze(auf); k.addEventListener("click", () => setze(!form.classList.contains("auf")));
})();

// Set hinzufügen in Serie: Vorgaben aus dem letzten Set eintragen, Knopf passend beschriften
(function () {
  const form = document.querySelector("form[data-vorgabe]"), schalter = document.querySelector("[data-serie]");
  if (schalter) schalter.addEventListener("change", () => { const k = schalter.form.querySelector("[data-anlegen]"); if (k) k.textContent = schalter.checked ? "Anlegen und weiter" : "Set anlegen"; });
  if (!form) return;
  let v = {}; try { v = JSON.parse(form.dataset.vorgabe); } catch (e) { return; }
  for (const [name, wert] of Object.entries(v.vor || {})) {
    form.querySelectorAll('[name="' + CSS.escape(name) + '"]').forEach(el => {
      if (el.type === "radio") { if (el.value === wert && !el.checked) { el.checked = true; el.dispatchEvent(new Event("change", { bubbles: true })); } }
      else if (el.type === "checkbox") el.checked = wert === el.value;
      else if (el.type !== "hidden" && el.type !== "file") el.value = wert;
    });
  }
  const tags = (v.tags || []).map(String);
  form.querySelectorAll('input[type=checkbox][name="tags"]').forEach(el => { el.checked = tags.includes(el.value); });
  const feld = form.querySelector(v.vor && v.vor.art === "fremd" ? '[name="name"]' : "[data-katalogsuche]"); if (feld) feld.focus();
})();
