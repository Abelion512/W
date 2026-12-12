# Todo perbaikan · audit 2026-11-29

Lanjutan swarm Antigravity `ef583a40-dbf2-4fe9-8cff-5295409f40a6`.
Urutan: P1 → P2 → P3. Setiap item: jalankan test RED yang sudah ada, perbaiki, jalankan ulang test + suite penuh. Dilarang ping-pong test-fix-trial; satu fix per item, lalu verifikasi penuh.

Status test saat audit: **RED disengaja**. 4 file test hard baru belum dihijauan.

---

## P1 · kritikal / tinggi

- [x] **1. W-01 — re-arm watchdog pada retry tool** (`snapgent-extension/core/main.js:682-697,787-790`)
  - Gejala: `hardCapTimer` di-clear sesudah race pertama, tapi promise `hardCap` dipakai lagi pada retry. Promise tidak pernah settle → agent loop hang tanpa timeout.
  - Fix: buat deadline promise baru untuk attempt ke-2 (atau satu deadline untuk kedua attempt), dan pasang ulang Stop watcher.
  - Verifikasi: `node snapgent-extension/tests/test-ui-start-model-hard.js`, lalu `node snapgent-extension/tests/test-stability-hard.js`, lalu `python3 -m pytest -q`.

- [x] **2. SEC-01 — normalisasi PII guard sebelum regex** (`bridge.py:468,505`)
  - Gejala: `jane＠example.com` (fullwidth @) lolos.
  - Fix: `unicodedata.normalize("NFKC", prompt)` sebelum `web_search_pii_violations` mencocokkan pola.
  - Verifikasi: `python3 -m pytest -q tests/test_security_hard.py -k homoglyph`.

- [x] **3. SEC-02 — buang zero-width char pada deteksi intent** (`bridge.py:463,505`)
  - Gejala: `web\u200bsearch` tidak terdeteksi sebagai intent web search.
  - Fix: hapus `U+200B-U+200F`, `U+FEFF`, `U+2060` antes matching.
  - Verifikasi: `python3 -m pytest -q tests/test_security_hard.py -k zero_width`.

- [x] **4. SB-01 — TOCTOU `read_file` membaca symlink host** (`workspace_mcp.py:654,657`)
  - Gejala: symlink ditukar sesudah validasi, `read_file` membuka path resolved tanpa `O_NOFOLLOW`.
  - Fix: pakai pola `_parent_fd` + `os.open(..., dir_fd=...)` dengan `O_NOFOLLOW`. Bandingkan `stat` fd dengan path tervalidasi sebelum membaca.
  - Verifikasi: `python3 -m pytest -q tests/test_sandbox_hard.py -k toctou`.

---

## P2 · menengah

### Security
- [x] **5. SEC-03** `bridge.py:502` — `metadata` bertipe list memicu `AttributeError`. Coerce ke dict atau tolak dengan error terstruktur. Test: `-k malformed_metadata`.
- [x] **6. SEC-04** `bridge.py:1216,1255` — tambah rate limit / failure window per-IP untuk handshake token invalid. Test: `-k pairing_rate`.
- [x] **7. SEC-05** `bridge.py:115,1297` — turunkan `MAX_REQUEST_FRAME_BYTES`/`max_size` ke batas realistis (mis. 2 MB) atau tolak sebelum parse. Test: `-k oversized`.
- [x] **8. SEC-06** `bridge.py:1576,1592` — potong output tool > 200 KB dengan penanda `[truncated]`. Test: `-k huge_output`.
- [x] **9. SEC-07** `a2a_server.py:974-996` — lockout bearer token invalid (pasangan dari SEC-04).
- [x] **10. SEC-08** `bridge_auth.py:230-256` — tolak Host header dengan userinfo `@` atau karakter non-loopback, bukan hanya split `:`.

### Sandbox
- [x] **11. SB-02** `workspace_mcp.py:988-992` — tolak argumen absolut yang resolve ke luar root (minimal `/etc`, `/home`, `/root`, `~/.ssh`) atau mask di bwrap. Test: `-k out_of_root_absolute`.
- [x] **12. SB-03** `context_sandbox.py:49,140` — tangkap `RuntimeError`/`OSError` dari `.resolve()` pada symlink loop dan masukkan ke `skipped`, bukan raise. Test: `-k symlink_loop`.

### UI / UX
- [x] **13. U-01** `core/ui-controller.js:234-243,267-294` — set `aria-expanded` true/false pada `#zs-target-btn` dan `#zs-switch`, termasuk saat outside-click menutup menu. Test: `test-ui-start-model-hard.js -k T5d`.
- [x] **14. S-01** `core/ui-controller.js:232,241,2072-2086` — simpan id rAF `targetTick`, hentikan loop saat menu tertutup, dan cancel di `destroy()`. Test: `test-stability-hard.js -k targetTick`.
- [x] **15. UI-01** `core/ui-controller.js` — tambah handler `keydown` Escape yang menutup `#zs-menu` dan `#zs-target-menu`, mengembalikan fokus ke trigger.
- [x] **16. UI-02** `core/ui-controller.js:894,995,1027,1067,1084,1092,1275,1345` — ganti teks `start.bat` dengan launcher sesuai platform (`Linux_Start.sh` di Linux, `MacOS_Start.command` di macOS, `start.bat` di Windows).
- [x] **17. UI-03** `snapgent-extension/popup.html` — perbaiki grid/flex supaya tidak overflow pada lebar 230 px (zoom 200%); uji `scrollWidth <= clientWidth`.

### Stabilitas / workflow
- [x] **18. W-02** `a2a_server.py:201,773-776` — fast backpressure: tolak submit ke-9 segera (atau expose `slot_wait_seconds` lewat config), sertakan `Retry-After`.
- [x] **19. W-03** `core/a2a-runner.js:12`, `a2a_server.py:35`, `harness_loop.py:36` — beri margin: extension cap < server deadline; harness client timeout > server deadline; poll `GetTask` sesudah client timeout.
- [x] **20. W-04** `core/main.js:806-807` — laporkan nilai `timeout` aktual, bukan hardcode 120 s / 20 s.
- [x] **21. W-05** `bridge.py:355-365` — deteksi `returncode is not None` / reader-task selesai dan picu inline restart, bukan raise. Intermiten 1 dari 3 run.

---

## P3 · rendah

- [x] **22. W-06** `bridge.py` status server — pisahkan `starting` dari `alive`, atau gate `alive` pada `ready`.
- [x] **23. W-07** `harness_loop.py:258-270` — sertakan `harness`, `agent_id`, `sessionId`, `sessionUrl` di `metadata` A2A agar audit punya atribusi.
- [x] **24. UI-04** `providers/gemini.js` — live DOM berubah `fieldset.input-area-container` → `div.input-area-container`; perbarui selector + test.
- [ ] **25. SEC-09** `bridge_auth.py:183` — persyaratkan ID ekstensi, bukan prefix `chrome-extension://` saja. Risiko rendah (web page tidak bisa memalsukan Origin), hardening saja.
- [x] **26. DOCS** — tandai item yang sengaja tidak diubah: `_host_process(["git","rev-parse"])` memakai argv tetap; `git_add`/`git_diff` sudah pakai `--`; `write_file` sudah `O_NOFOLLOW`. Jangan dibuat fix baru.

---

## Gate verifikasi akhir

- [x] `python3 -m pytest -q` → 251 passed
- [x] `node snapgent-extension/tests/test-*.js` → semua hijau
- [x] `python3 e2e/e2e_live.py` → 26/26
- [x] `python3 e2e/e2e_security_regressions.py` → 7/7
- [x] `node --check` pada JS yang disentuh → NODE_SYNTAX_OK
- [x] Live Brave CDP: Start button hit-test + klik mouse sungguhan → 5/5 PASS (`e2e/live_start_button_e2e.py`)
- [ ] Live Brave 30-min connection soak → `e2e/live_brave_30m_stability.py` (berjalan)
- [x] Update `docs/audit-2026-11-29-report.html` dari RED ke GREEN setelah fix
