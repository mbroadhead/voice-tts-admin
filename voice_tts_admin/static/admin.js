/* Admin page: passkey sign-in, speak text, manage voices. Talks only to /api/ on this origin.
   All page text is set with textContent (nothing from the server is parsed as HTML). */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else if (v !== undefined && v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids) if (kid != null) n.append(kid);
    return n;
  };

  // ------------------------------------------------------------------ api
  class ApiError extends Error { constructor(status, msg) { super(msg); this.status = status; } }

  async function api(path, { method = "GET", json, form } = {}) {
    const opts = { method, credentials: "same-origin", headers: {} };
    if (json !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(json); }
    if (form) opts.body = form;
    let r;
    try { r = await fetch(path, opts); } catch { throw new ApiError(0, "Network error: check your connection."); }
    const data = (r.headers.get("content-type") || "").includes("json") ? await r.json() : null;
    if (!r.ok) {
      let msg = data && data.detail;
      if (Array.isArray(msg)) msg = msg.map((d) => d.msg).join("; ");
      if (r.status === 401 && path.startsWith("/api/admin/")) { show("signin"); msg = "Your session ended. Sign in again."; }
      throw new ApiError(r.status, msg || `Request failed (${r.status})`);
    }
    return data;
  }

  async function waitJob(job, onTick) {
    while (job.state === "running") {
      onTick && onTick(job);
      await new Promise((res) => setTimeout(res, 1000));
      job = await api(`/api/admin/jobs/${job.id}`);
    }
    if (job.state === "error") throw new ApiError(400, job.error);
    return job;
  }

  let flashTimer;
  function flash(msg, kind = "ok") {
    const f = $("flash");
    f.textContent = msg; f.className = `flash ${kind}`; f.hidden = false;
    clearTimeout(flashTimer);
    flashTimer = setTimeout(() => { f.hidden = true; }, kind === "error" ? 9000 : 4000);
  }
  const fail = (e) => flash(e.message || String(e), "error");

  // ------------------------------------------------------------------ passkeys (WebAuthn)
  const b64u = {
    enc(buf) {
      let s = ""; for (const b of new Uint8Array(buf)) s += String.fromCharCode(b);
      return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    },
    dec(str) {
      const s = atob(str.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((str.length + 3) % 4));
      return Uint8Array.from(s, (c) => c.charCodeAt(0)).buffer;
    },
  };

  function creationOptions(o) {
    return { ...o, challenge: b64u.dec(o.challenge), user: { ...o.user, id: b64u.dec(o.user.id) },
      excludeCredentials: (o.excludeCredentials || []).map((c) => ({ ...c, id: b64u.dec(c.id) })) };
  }
  function requestOptions(o) {
    return { ...o, challenge: b64u.dec(o.challenge),
      allowCredentials: (o.allowCredentials || []).map((c) => ({ ...c, id: b64u.dec(c.id) })) };
  }
  function credentialJSON(cred) {
    const r = cred.response, out = { id: cred.id, rawId: b64u.enc(cred.rawId), type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment || undefined,
      clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      response: { clientDataJSON: b64u.enc(r.clientDataJSON) } };
    if (r.attestationObject) {
      out.response.attestationObject = b64u.enc(r.attestationObject);
      if (r.getTransports) out.response.transports = r.getTransports();
    } else {
      out.response.authenticatorData = b64u.enc(r.authenticatorData);
      out.response.signature = b64u.enc(r.signature);
      if (r.userHandle) out.response.userHandle = b64u.enc(r.userHandle);
    }
    return out;
  }
  const cancelled = (e) => e && (e.name === "NotAllowedError" || e.name === "AbortError");

  async function registerPasskey(setupToken, name) {
    const { id, options } = await api("/api/auth/register/options", { method: "POST", json: { setup_token: setupToken || null } });
    const cred = await navigator.credentials.create({ publicKey: creationOptions(options) });
    return api("/api/auth/register/verify", { method: "POST", json: { id, credential: credentialJSON(cred), name } });
  }

  async function signIn() {
    const { id, options } = await api("/api/auth/login/options", { method: "POST" });
    const cred = await navigator.credentials.get({ publicKey: requestOptions(options) });
    await api("/api/auth/login/verify", { method: "POST", json: { id, credential: credentialJSON(cred) } });
  }

  // ------------------------------------------------------------------ views
  function show(view) {
    for (const v of ["signin", "setup", "app"]) $(`view-${v}`).hidden = v !== view;
    $("signout").hidden = view !== "app";
  }

  let setupToken = null;
  const m = location.hash.match(/^#setup=([\w-]+)$/);
  if (m) { setupToken = m[1]; history.replaceState(null, "", location.pathname); }   // keep it out of history

  async function boot() {
    if (!window.PublicKeyCredential) {
      show("signin"); $("signin").disabled = true;
      flash("This browser doesn't support passkeys.", "error"); return;
    }
    const st = await api("/api/auth/state").catch(() => ({ signed_in: false }));
    if (st.signed_in) return enterApp();
    show(setupToken ? "setup" : "signin");
  }

  $("signin").addEventListener("click", async () => {
    $("signin").disabled = true;
    try { await signIn(); await enterApp(); }
    catch (e) { if (!cancelled(e)) fail(e); }
    finally { $("signin").disabled = false; }
  });

  $("setup").addEventListener("click", async () => {
    $("setup").disabled = true;
    try {
      await registerPasskey(setupToken, $("setup-name").value.trim());
      setupToken = null; flash("Passkey created. You're signed in.");
      await enterApp();
    } catch (e) { if (!cancelled(e)) fail(e); }
    finally { $("setup").disabled = false; }
  });

  $("signout").addEventListener("click", async () => {
    await api("/api/auth/logout", { method: "POST" }).catch(() => {});
    show("signin");
  });
  $("signout-all").addEventListener("click", async () => {
    if (!confirm("Sign out on every device, including this one?")) return;
    await api("/api/auth/logout?everywhere=true", { method: "POST" }).catch(fail);
    show("signin");
  });

  // ------------------------------------------------------------------ tabs
  const tabs = ["speak", "voices", "account"];
  function selectTab(name) {
    for (const t of tabs) {
      $(`tab-${t}`).setAttribute("aria-selected", String(t === name));
      $(`panel-${t}`).hidden = t !== name;
    }
    if (name === "account") loadPasskeys();
  }
  for (const t of tabs) $(`tab-${t}`).addEventListener("click", () => selectTab(t));

  async function enterApp() {
    show("app");
    checkServer();
    readPool = null; nextReading();      // needs a session: the reading list comes from the voice server
    await Promise.all([loadVoices(), loadClips()]).catch(fail);
  }

  async function checkServer() {
    const s = await api("/api/admin/status").catch(() => ({ online: false }));
    $("server-status").classList.toggle("online", !!s.online);
    // "Voice server online · Apple GPU (MPS) · Qwen3-TTS-12Hz-1.7B-Base · 1.7B parameters · bfloat16 · 5.1 GB in use"
    const detail = !s.online ? [] : [
      s.model ? s.model.split("/").pop() : null,
      s.params ? `${(s.params / 1e9).toFixed(1)}B parameters` : null,
      s.dtype || null,
      s.memory_gb != null ? `${s.memory_gb.toFixed(1)} GB in use` : null,
    ].filter(Boolean);
    $("server-text").textContent = s.online
      ? ["Voice server online", s.gpu || "GPU", ...detail].join(" · ")
      : "Voice server offline or unreachable. Speaking and adding voices won't work until it's back.";
  }

  // ------------------------------------------------------------------ voices
  let voices = [];
  async function loadVoices() {
    try { voices = await api("/api/admin/voices"); }
    catch (e) { voices = []; if (e.status !== 401) fail(e); }
    renderVoiceSelect(); renderVoiceCards();
  }

  function renderVoiceSelect(pick) {
    const sel = $("speak-voice"), cur = pick || sel.value || localStorage.getItem("admin.voice");
    sel.replaceChildren(...voices.map((v) => el("option", { value: v.name, text: v.public_label ? `${v.name} (${v.public_label}, public)` : v.name })));
    if (voices.some((v) => v.name === cur)) sel.value = cur;
  }

  function renderVoiceCards() {
    const list = $("voice-cards");
    closePoem();
    if (!voices.length) { list.replaceChildren(el("li", { class: "muted", text: "No voices (or the voice server is offline)." })); return; }
    list.replaceChildren(...voices.map(voiceCard));
  }

  function voiceCard(v) {
    const pub = el("input", { type: "checkbox" }); pub.checked = !!v.public_label;
    const label = el("input", { type: "text", maxlength: 40, value: v.public_label || "", placeholder: v.name });
    const pdesc = el("textarea", { rows: 2, maxlength: 300, placeholder: "One line shown to visitors" });
    pdesc.value = v.public_description || "";
    const pubFields = el("div", { class: "pub-fields" },
      el("label", { class: "field" }, el("span", { text: "Public name" }), label),
      el("label", { class: "field" }, el("span", { text: "Public description" }), pdesc));
    pubFields.hidden = !pub.checked;
    pub.addEventListener("change", () => { pubFields.hidden = !pub.checked; });

    const save = el("button", { class: "btn", type: "button", text: "Save" });
    save.addEventListener("click", async () => {
      save.disabled = true;
      try {
        await api(`/api/admin/voices/${encodeURIComponent(v.name)}`, { method: "PATCH", json: pub.checked
          ? { public: true, public_label: label.value.trim() || v.name, public_description: pdesc.value.trim() }
          : { public: false } });
        flash(pub.checked ? `${v.name} is public: poems render in the background and are published by the voice-tts publish job.`
                          : `${v.name} is private and is withdrawn at the next publish.`);
        await loadVoices();
      } catch (e) { fail(e); } finally { save.disabled = false; }
    });

    const use = el("button", { class: "btn", type: "button", text: "Use in Speak" });
    use.addEventListener("click", () => { renderVoiceSelect(v.name); selectTab("speak"); $("speak-text").focus(); });

    const del = el("button", { class: "btn danger-outline", type: "button", text: "Delete" });
    del.addEventListener("click", async () => {
      if (prompt(`This permanently deletes the voice "${v.name}" and its reference recording.\nType the name to confirm:`) !== v.name) return;
      try { await api(`/api/admin/voices/${encodeURIComponent(v.name)}`, { method: "DELETE" }); flash(`Deleted ${v.name}.`); await loadVoices(); }
      catch (e) { fail(e); }
    });

    const meta = [v.ref_seconds ? `${v.ref_seconds}s reference` : null, v.created ? `added ${v.created.slice(0, 10)}` : null].filter(Boolean).join(" · ");
    return el("li", { class: "voice-card" },
      el("div", { class: "vc-head" },
        el("h3", { text: v.name }),
        el("span", { class: v.public_label ? "pill public" : "pill", text: v.public_label ? "Public" : "Private" })),
      v.description ? el("p", { class: "muted", text: v.description }) : null,
      el("p", { class: "small faint", text: meta }),
      v.transcript ? el("details", {}, el("summary", { text: "Reference transcript" }), el("p", { class: "small", text: v.transcript })) : null,
      el("label", { class: "check" }, pub, el("span", { text: "Public voice (included when poems are published)" })),
      pubFields,
      poemsSection(v),
      el("div", { class: "row" }, save, use, del));
  }

  // ------------------------------------------------------------------ a voice's poem library
  let openPoem = null;           // { row, panel }: one poem open (and playing) at a time
  function closePoem() {
    if (!openPoem) return;
    const a = openPoem.panel.querySelector("audio"); if (a) { a.pause(); a.removeAttribute("src"); a.load(); }
    openPoem.panel.remove(); openPoem.row.setAttribute("aria-expanded", "false");
    openPoem = null;
  }

  function poemsSection(v) {
    const box = el("details", { class: "poems" });
    const summary = el("summary", { text: "Poems: loading…" });
    const list = el("ul", { class: "poem-rows" });
    box.append(summary, list);
    api(`/api/admin/voices/${encodeURIComponent(v.name)}/poems`).then((d) => {
      const mins = Math.round(d.poems.reduce((t, p) => t + (p.duration_s || 0), 0) / 60);
      if (!d.poems.length) { box.remove(); return; }      // this voice server keeps no poem library
      summary.textContent = `Poems: ${d.poems.length} (${mins} min of audio${d.unplayed ? `, ${d.unplayed} not played yet` : ""})`;
      list.replaceChildren(...d.poems.map((p) => poemRow(v, p)));
    }).catch((e) => { summary.textContent = `Poems: unavailable (${e.message})`; });
    box.addEventListener("toggle", () => { if (!box.open && openPoem && box.contains(openPoem.row)) closePoem(); });
    return box;
  }

  function poemRow(v, p) {
    const row = el("button", { class: "poem-row", type: "button", "aria-expanded": "false" },
      el("span", { class: "pr-title", text: p.title }),
      el("span", { class: "pr-meta", text: [p.author, fmtDur(p.duration_s), p.plays ? `played ${p.plays}×` : "new"].filter(Boolean).join(" · ") }));
    const li = el("li", {}, row);
    row.addEventListener("click", () => {
      const wasOpen = openPoem && openPoem.row === row;
      closePoem();
      if (wasOpen) return;
      const audio = el("audio", { controls: true, preload: "auto", src: p.audio });
      const panel = el("div", { class: "poem-open" },
        audio,
        el("div", { class: "row small" },
          el("a", { href: p.audio, download: `${v.name}-${p.id}.wav`, text: "Download WAV" })),
        el("p", { class: "poem-text", text: (p.lines || []).join("\n") }));
      li.append(panel);
      row.setAttribute("aria-expanded", "true");
      openPoem = { row, panel };
      audio.play().catch(() => {});
    });
    return li;
  }

  // ------------------------------------------------------------------ add a voice
  let picked = null;           // File to upload (chosen or recorded)
  let pickedUrl = null;
  function setPicked(file, label) {
    picked = file;
    if (pickedUrl) URL.revokeObjectURL(pickedUrl);
    pickedUrl = file ? URL.createObjectURL(file) : null;
    const box = $("picked");
    box.hidden = !file;
    if (!file) { box.replaceChildren(); return; }
    const clear = el("button", { class: "linkish", type: "button", text: "Remove / record again" });
    clear.addEventListener("click", () => { setPicked(null); $("add-file").value = ""; });
    box.replaceChildren(el("div", { class: "row" }, el("b", { text: label }), el("span", { class: "muted small", text: `${(file.size / 1024).toFixed(0)} KB` }), clear),
      el("audio", { controls: true, src: pickedUrl, preload: "metadata" }));
  }
  $("add-file").addEventListener("change", (e) => { const f = e.target.files[0]; if (f) setPicked(f, f.name); });

  // something to read while recording: an opening excerpt (~15-20 s of speech) of a random poem from
  // the voice server's poem library (public-domain texts from PoetryDB)
  const FALLBACK = { title: "", author: "", text: "On clear mornings I like to walk before the town wakes up. The air is cold, " +
    "the streets are empty, and for a few minutes everything feels quiet and simple. By the time I get home, " +
    "the coffee is ready and the day can finally begin." };
  let readPool = null, lastRead = null;
  const words = (t) => t.split(/\s+/).filter(Boolean).length;
  // About 15-25 s of reading: stop at the first line that ends a sentence or clause once there are 40+ words
  // (never mid-clause because a word count ran out), or at a stanza break after 30; give up at 100 words.
  function excerpt(lines) {
    const out = []; let n = 0, cut = false;
    const clean = lines.map((l) => l.replace(/_/g, "").trim());          // PoetryDB marks italics with _x_
    for (let i = 0; i < clean.length; i++) {
      const line = clean[i];
      if (!line) { if (out.length && n >= 30) { cut = true; break; } if (out.length) out.push(""); continue; }
      out.push(line); n += words(line);
      if ((n >= 40 && /[.!?;:]["'’”)]*$/.test(line)) || n >= 100) { cut = clean.slice(i + 1).some(Boolean); break; }
    }
    while (out.length && !out[out.length - 1]) out.pop();
    return n >= 25 && n <= 120 ? { text: out.join("\n"), partial: cut } : null;
  }
  async function nextReading() {
    if (!readPool) {
      try {
        const idx = await api("/api/admin/readings"), seen = new Set();
        readPool = [];
        for (const p of idx.poems) {
          const key = `${p.title}|${p.author}`;
          if (seen.has(key)) continue;
          seen.add(key);
          const ex = excerpt(p.lines || []);
          if (ex) readPool.push({ title: p.title, author: p.author, text: ex.text, partial: ex.partial });
        }
      } catch { readPool = []; }
    }
    const choices = readPool.filter((p) => p !== lastRead);
    const pick = choices.length ? choices[Math.floor(Math.random() * choices.length)] : FALLBACK;
    lastRead = pick;
    $("read-text").textContent = pick.text;
    $("read-by").textContent = pick.title ? `${pick.partial ? "Excerpt from" : "From"} “${pick.title}” by ${pick.author}` : "";
    $("read-next").hidden = readPool.length < 2;
  }
  $("read-next").addEventListener("click", nextReading);

  // in-browser recording: while recording, the Record/Choose row is replaced by a red panel with a
  // timer, a live input-level meter and the Stop button, so the state is never ambiguous.
  let rec = null, recTimer = null, meterStop = null;
  function recordingUI(on) {
    $("rec-idle").hidden = on;
    $("rec-live").hidden = !on;
    $("add-go").disabled = on;
    document.querySelector(".source").classList.toggle("recording", on);
  }
  function startMeter(stream) {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const an = ctx.createAnalyser(); an.fftSize = 1024;
      ctx.createMediaStreamSource(stream).connect(an);
      const buf = new Float32Array(an.fftSize); let raf;
      const tick = () => {
        an.getFloatTimeDomainData(buf);
        let sum = 0; for (const x of buf) sum += x * x;
        const db = 20 * Math.log10(Math.sqrt(sum / buf.length) + 1e-6);       // about -60 (silence) .. 0
        $("rec-level").style.width = `${Math.max(0, Math.min(100, (db + 60) / 50 * 100))}%`;
        raf = requestAnimationFrame(tick);
      };
      tick();
      return () => { cancelAnimationFrame(raf); ctx.close(); };
    } catch { return () => {}; }
  }
  $("rec").addEventListener("click", async () => {
    if (!navigator.mediaDevices || !window.MediaRecorder) { flash("Recording isn't supported in this browser; choose a file instead.", "error"); return; }
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false } });
    } catch (e) { flash("Microphone access was blocked.", "error"); return; }
    const type = ["audio/mp4", "audio/webm;codecs=opus", "audio/webm"].find((t) => MediaRecorder.isTypeSupported(t)) || "";
    const chunks = [];
    const t0 = Date.now();
    rec = new MediaRecorder(stream, type ? { mimeType: type } : {});
    rec.addEventListener("dataavailable", (e) => e.data.size && chunks.push(e.data));
    rec.addEventListener("stop", () => {
      stream.getTracks().forEach((t) => t.stop());
      clearInterval(recTimer); meterStop && meterStop();
      recordingUI(false);
      const secs = Math.round((Date.now() - t0) / 1000);
      const mime = rec.mimeType || type || "audio/webm";
      const ext = mime.includes("mp4") ? "m4a" : mime.includes("ogg") ? "ogg" : "webm";
      setPicked(new File(chunks, `recording.${ext}`, { type: mime.split(";")[0] }), `✓ Recorded ${secs} s`);
      if (secs < 5) flash("That recording is very short: 10-20 seconds of speech works best.", "error");
      rec = null;
    });
    setPicked(null);
    rec.start(250);
    recordingUI(true);
    $("rec-time").textContent = "0:00";
    meterStop = startMeter(stream);
    recTimer = setInterval(() => {
      const s = Math.floor((Date.now() - t0) / 1000);
      $("rec-time").textContent = `0:${String(s).padStart(2, "0")}`;
      if (s >= 30 && rec && rec.state === "recording") rec.stop();
    }, 250);
  });
  $("rec-stop").addEventListener("click", () => rec && rec.state === "recording" && rec.stop());

  $("add-name").addEventListener("input", (e) => {
    const v = e.target.value.toLowerCase().replace(/\s+/g, "-").replace(/[^a-z0-9_-]/g, "");
    if (v !== e.target.value) e.target.value = v;
  });

  $("add-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = $("add-name").value.trim();
    if (!picked) { flash("Record or choose an audio clip first.", "error"); return; }
    if (voices.some((v) => v.name === name)) { flash(`There's already a voice named ${name}. Pick another name or delete that one first.`, "error"); return; }
    const fd = new FormData();
    fd.append("name", name);
    fd.append("description", $("add-desc").value.trim());
    fd.append("transcript", $("add-transcript").value.trim());
    fd.append("consent", $("add-consent").checked ? "true" : "false");
    fd.append("audio", picked, picked.name);
    const btn = $("add-go"), st = $("add-status");
    btn.disabled = true; st.textContent = "Uploading…";
    try {
      let job = await api("/api/admin/voices", { method: "POST", form: fd });
      job = await waitJob(job, (j) => { st.textContent = `Cloning the voice… ${Math.round(j.elapsed_s)}s`; });
      const v = job.result;
      st.textContent = "";
      flash(`Voice "${v.name}" is ready (${v.ref_seconds}s reference). Heard: “${v.transcript}”`);
      $("add-form").reset(); setPicked(null);
      await loadVoices();
      renderVoiceSelect(v.name);
      $("speak-text").value = $("speak-text").value || "Hello! This is my new cloned voice. How does it sound?";
      updateCount();
      selectTab("speak");
    } catch (err) { st.textContent = ""; fail(err); }
    finally { btn.disabled = false; }
  });

  // ------------------------------------------------------------------ speak
  const updateCount = () => { $("speak-count").textContent = $("speak-text").value.length; };
  $("speak-text").addEventListener("input", updateCount);
  $("speak-voice").addEventListener("change", (e) => localStorage.setItem("admin.voice", e.target.value));

  $("speak-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = $("speak-go"), st = $("speak-status");
    btn.disabled = true; st.textContent = "Starting…";
    try {
      let job = await api("/api/admin/tts", { method: "POST", json: { voice: $("speak-voice").value, text: $("speak-text").value } });
      job = await waitJob(job, (j) => { st.textContent = `Generating… ${Math.round(j.elapsed_s)}s`; });
      st.textContent = `Done in ${Math.round(job.elapsed_s)}s.`;
      showResult(job.result);
      loadClips();
    } catch (err) { st.textContent = ""; fail(err); }
    finally { btn.disabled = false; }
  });

  function showResult(clip) {
    const box = $("speak-result");
    const audio = el("audio", { controls: true, src: clip.audio, preload: "auto" });
    box.replaceChildren(audio, el("div", { class: "row" },
      el("a", { class: "btn", href: clip.audio, download: `${clip.voice}-${clip.id.slice(0, 8)}.wav`, text: "Download WAV" }),
      el("span", { class: "muted small", text: `${clip.voice} · ${fmtDur(clip.duration_s)}` })));
    box.hidden = false;
    audio.play().catch(() => {});
  }

  const fmtDur = (s) => (s ? `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, "0")}` : "");
  const fmtWhen = (t) => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

  async function loadClips() {
    let clips;
    try { clips = await api("/api/admin/clips"); } catch (e) { return; }
    const list = $("clips");
    if (!clips.length) { list.replaceChildren(el("li", { class: "muted", text: "Nothing generated yet." })); return; }
    list.replaceChildren(...clips.map((c) => {
      const del = el("button", { class: "linkish", type: "button", text: "Delete" });
      const li = el("li", { class: "clip" },
        el("p", { class: "clip-text", text: c.text }),
        el("audio", { controls: true, preload: "none", src: c.audio }),
        el("div", { class: "row small" },
          el("span", { class: "faint", text: `${c.voice} · ${fmtDur(c.duration_s)} · ${fmtWhen(c.created)}` }),
          el("a", { href: c.audio, download: `${c.voice}-${c.id.slice(0, 8)}.wav`, text: "Download" }),
          del));
      del.addEventListener("click", async () => {
        try { await api(`/api/admin/clips/${c.id}`, { method: "DELETE" }); li.remove(); } catch (e) { fail(e); }
      });
      return li;
    }));
  }

  // ------------------------------------------------------------------ passkey list
  async function loadPasskeys() {
    let keys;
    try { keys = await api("/api/admin/passkeys"); } catch (e) { return fail(e); }
    $("passkeys").replaceChildren(...keys.map((k) => {
      const rm = el("button", { class: "linkish", type: "button", text: "Remove" });
      rm.addEventListener("click", async () => {
        if (!confirm(`Remove the passkey "${k.name}"? Devices using it will be signed out.`)) return;
        try { await api(`/api/admin/passkeys/${encodeURIComponent(k.id)}`, { method: "DELETE" }); loadPasskeys(); } catch (e) { fail(e); }
      });
      return el("li", { class: "passkey" },
        el("b", { text: k.name }),
        el("span", { class: "faint small", text: `added ${fmtWhen(k.created)}${k.last_used ? ` · last used ${fmtWhen(k.last_used)}` : ""}` }),
        keys.length > 1 ? rm : null);
    }));
  }
  $("add-passkey").addEventListener("click", async () => {
    const name = prompt("Name for the new passkey (e.g. YubiKey, Work laptop):", "");
    if (name === null) return;
    try { await registerPasskey(null, name.trim()); flash("Passkey added."); loadPasskeys(); }
    catch (e) { if (!cancelled(e)) fail(e); }
  });

  boot();
})();
