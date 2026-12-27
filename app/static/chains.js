(() => {
  "use strict";
  const { $, json, esc, call, toast, ask, form, pill } = UI;
  let nodes = [], onts = [], last = "";

  const ISSUE = {
    two_paths: ["bad", "Terlihat di dua OLT"],
    other_trunk: ["warn", "Muncul di OLT lain"],
  };
  const kids = (id) => nodes.filter((n) => n.parent === id);

  function row(n) {
    const facts = [n.port && `lewat ${n.port} induknya`, n.serial, n.mac, n.trunk && !n.parent && `OLT ${n.trunk}`,
      n.seen_at && n.parent && `terlihat di ${n.seen_at}`, n.note].filter(Boolean);
    const st = ISSUE[n.issue];
    return `<li><div class="node"${n.issue ? ' data-issue="1"' : ""}>
        <div class="node-t"><b>${esc(n.name)}</b> ${n.parent ? "" : pill("", "Induk")} ${st ? pill(st[0], st[1]) : ""}
          <div class="hint">${facts.map(esc).join(", ") || "MAC belum diisi"}</div></div>
        <div class="toolbar">${n.device_id ? `<button type="button" class="btn small" data-lan="${esc(n.device_id)}" data-name="${esc(n.name)}">Port LAN</button>` : ""}<button type="button" class="btn small" data-act="add" data-id="${esc(n.id)}">Tambah turunan</button>
          <button type="button" class="btn small" data-act="edit" data-id="${esc(n.id)}">Ubah</button>
          <button type="button" class="btn small danger" data-act="del" data-id="${esc(n.id)}">Hapus</button></div></div>
      ${kids(n.id).length ? `<ul>${kids(n.id).map(row).join("")}</ul>` : ""}</li>`;
  }

  async function load(quiet) {
    try {
      const d = await call("chains");
      const sig = JSON.stringify(d);
      if (sig === last) return;
      last = sig; nodes = d.nodes; onts = d.onts;
      $("tree").innerHTML = nodes.length ? `<ul>${kids("").map(row).join("")}</ul>`
        : '<p class="empty">Belum ada rantai. Mulai dari modem induk, yaitu modem yang port LAN-nya dipakai untuk modem lain.</p>';
    } catch (e) {
      if (!quiet) $("tree").innerHTML = `<p class="empty bad">${esc(e.message)}</p>`;
    }
  }

  async function edit(n, parent) {
    const root = !(n ? n.parent : parent), v = n || {};
    const below = new Set();
    (function walk(id) { if (id) { below.add(id); kids(id).forEach((k) => walk(k.id)); } })(v.id);
    const options = nodes.filter((x) => !below.has(x.id)).map((x) =>
      `<option value="${esc(x.id)}"${x.id === (v.parent || parent) ? " selected" : ""}>${esc(x.label)}</option>`).join("");
    const done = await form({
      title: n ? `Ubah ${n.name}` : root ? "Tambah modem induk" : "Tambah modem turunan",
      body: `${root ? "" : `<label>Mendapat jaringan dari<select name="parent">${options}</select></label>
          <label>Port LAN yang dipakai di modem itu<input name="port" maxlength="20" placeholder="LAN 2" value="${esc(v.port)}"></label>`}
        <label>Nama lokasi<input name="name" maxlength="60" value="${esc(v.name)}" autocomplete="off"></label>
        <label>${root ? "Serial modem (pilih dari ACS)" : "Serial (bila ada di ACS)"}<input name="serial" list="ontList" maxlength="40" value="${esc(v.serial)}" autocomplete="off" spellcheck="false"></label>
        <datalist id="ontList">${onts.map((o) => `<option value="${esc(o.serial)}">${esc(o.name)}</option>`).join("")}</datalist>
        <label>MAC di stiker<input name="mac" maxlength="17" placeholder="0c:37:47:12:34:56" value="${esc(v.mac)}" autocomplete="off" spellcheck="false"></label>
        <label>Catatan<input name="note" maxlength="200" value="${esc(v.note)}" autocomplete="off"></label>`,
      onReady: (f) => {
        const s = f.elements.serial, nm = f.elements.name;
        s.addEventListener("change", () => {
          const o = onts.find((x) => x.serial === s.value.trim().toUpperCase());
          if (o && !nm.value.trim()) nm.value = o.name;
        });
      },
      submit: (f) => call("chains", json("POST", { id: v.id || "", ...Object.fromEntries(new FormData(f)) })),
    });
    if (done) { toast("Tersimpan."); load(); }
  }

  $("addRoot").onclick = () => edit(null, "");
  $("tree").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-act]"), n = b && nodes.find((x) => x.id === b.dataset.id);
    if (!n) return;
    if (b.dataset.act === "add") return edit(null, n.id);
    if (b.dataset.act === "edit") return edit(n);
    if (!(await ask({ title: `Hapus ${n.name} dari daftar?`, text: "Hanya catatan di aplikasi yang dihapus. Modemnya tidak berubah.", ok: "Hapus", danger: true }))) return;
    try { await call(`chains/${encodeURIComponent(n.id)}/delete`, json("POST", {})); toast("Dihapus."); load(); }
    catch (x) { toast(x.message, false); }
  });
  load();
  setInterval(() => load(true), 10000);
})();
