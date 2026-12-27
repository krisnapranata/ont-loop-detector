// Dialog port LAN sebuah modem: baca keadaannya, matikan, dan nyalakan lagi (dashboard dan halaman Rantai).
UI.lan = (() => {
  "use strict";
  const { json, esc, call, toast, ask, pill } = UI;

  async function set(id, name, port, on) {
    if (!on && !(await ask({ title: `Matikan LAN ${port} di ${name}?`, danger: true, ok: `Matikan LAN ${port}`,
      text: "Semua yang tersambung lewat port ini putus, termasuk modem turunannya, sampai port dinyalakan lagi. Saat loop, hasilnya terlihat paling lama 7 menit di dashboard." }))) return null;
    toast("Mengirim perintah ke modem…");
    try {
      const d = await call("lan/set", json("POST", { id, port, on }));
      toast(d.message, d.done);
      return d;
    } catch (e) { toast(e.message, false); return null; }
  }

  // want: nomor port yang menurut daftar rantai dipakai modem turunan
  async function open(id, name, want = 0) {
    const d = document.createElement("dialog");
    d.className = "ask";
    d.innerHTML = `<h2>Port LAN ${esc(name)}</h2><div class="lan-body" aria-live="polite"></div>
      <div class="ask-actions"><a class="btn" href="genieacs#device/${encodeURIComponent(id)}">Buka di GenieACS</a>
      <button type="button" class="btn" data-again>Baca ulang</button><button type="button" class="btn primary" data-x>Tutup</button></div>`;
    document.body.appendChild(d);
    const body = d.querySelector(".lan-body"), again = d.querySelector("[data-again]");
    let old = null;
    async function load() {
      again.disabled = true;
      if (!old) body.innerHTML = "<p>Membaca port dari modem, bisa sampai satu menit…</p>";
      try {
        const r = await call("lan/read", json("POST", { id })), dt = old ? r.ts - old.ts : 0;
        const rate = (p) => {
          const q = old?.ports.find((x) => x.port === p.port);
          return dt > 0 && q && p.rx != null && q.rx != null && p.rx >= q.rx ? `, masuk ${Math.round((p.rx - q.rx) / dt)} paket per detik` : "";
        };
        body.innerHTML = `<ul class="lan">${r.ports.map((p) => `<li><div><b>LAN ${p.port}</b>
            ${p.enable === false ? pill("bad", "Dimatikan") : /^up$/i.test(p.status) ? pill("good", "Tersambung") : pill("", p.status ? "Tidak ada kabel aktif" : "Status tidak dilaporkan")}
            <div class="hint">${p.port === want ? "Ke modem turunan menurut daftar rantai" : ""}${rate(p)}</div></div>
            ${!p.writable ? '<span class="hint">Tidak bisa diatur</span>' : p.enable === false
              ? `<button type="button" class="btn small" data-port="${p.port}" data-on="1">Nyalakan</button>`
              : `<button type="button" class="btn small danger" data-port="${p.port}">Matikan</button>`}</li>`).join("")}</ul>
          ${r.ports.some((p) => p.rx != null) && !old ? '<p class="hint">Tekan Baca ulang untuk melihat laju paket tiap port. Port yang ikut loop biasanya jauh lebih tinggi.</p>' : ""}`;
        old = r;
      } catch (e) { body.innerHTML = `<p class="ask-err">${esc(e.message)}</p>`; }
      again.disabled = false;
    }
    body.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-port]");
      if (!b) return;
      b.disabled = true;
      const done = await set(id, name, +b.dataset.port, !!b.dataset.on);
      if (done) { document.dispatchEvent(new Event("lan-changed")); await load(); } else b.disabled = false;
    });
    again.onclick = load;
    d.querySelector("a.btn").onclick = () => d.close();
    d.querySelector("[data-x]").onclick = () => d.close();
    d.onclose = () => d.remove();
    d.showModal();
    load();
  }

  document.addEventListener("click", async (e) => {
    const b = e.target.closest("button[data-lan]"), on = e.target.closest("button[data-lan-on]");
    if (b) open(b.dataset.lan, b.dataset.name, +b.dataset.want || 0);
    if (on) {
      on.disabled = true;
      await set(on.dataset.lanOn, on.dataset.name, +on.dataset.want, true);
      on.disabled = false;
      document.dispatchEvent(new Event("lan-changed"));
    }
  });
  const button = (id, name, want, text = "Buka port LAN") =>
    `<button type="button" class="btn" data-lan="${esc(id)}" data-name="${esc(name)}" data-want="${want || ""}">${esc(text)}</button>`;
  return { open, button };
})();
