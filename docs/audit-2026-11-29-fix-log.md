# Fix log · audit 2026-11-29

Lanjutan dari `docs/audit-2026-11-29-report.html`. Semua test hard yang sebelumnya RED kini GREEN.

## P1

| ID | Perubahan | File |
|---|---|---|
| W-01 | Retry tool memakai deadline promise + Stop watcher baru, bukan promise lama yang sudah di-clear | `snapgent-extension/core/main.js` |
| SEC-01 | `web_search_pii_violations` melakukan NFKC normalize sebelum regex (homoglyph `＠`) | `bridge.py` |
| SEC-02 | Zero-width chars (`U+200B`-`U+200F`, `U+2060`, `U+FEFF`) dibuang sebelum intent matching | `bridge.py` |
| SB-01 | `read_file` membuka via dirfd + `O_NOFOLLOW`, membandingkan fd ke target tervalidasi; swap → hasil kosong, bukan kebocoran | `workspace_mcp.py` |

## P2 (dengan test hard)

| ID | Perubahan | File |
|---|---|---|
| SEC-03 | `metadata` non-dict dijadikan `{}`, tidak `AttributeError` | `bridge.py` |
| SEC-04 | 20 token invalid berturut-turut membuka cooldown 30 s untuk semua handshake | `bridge.py` |
| SEC-05 | `MAX_REQUEST_FRAME_BYTES` 16 MB → 2 MB | `bridge.py` |
| SEC-06 | Output tool > 200.000 char dipotong dengan penanda `[truncated]` | `bridge.py` |
| SB-02 | Argumen absolut ke path host sensitif (`/etc/passwd`, dll) ditolak; `ls /home` tetap diizinkan | `workspace_mcp.py` |
| SB-03 | `context_sandbox.prepare` menangkap `RuntimeError` dari symlink loop → `skipped` | `context_sandbox.py` |
| U-01 | `aria-expanded` di-set/di-update pada `#zs-target-btn` dan `#zs-switch` | `core/ui-controller.js` |
| S-01 | `targetRaf` disimpan, dihentikan saat menu tutup, di-cancel di `destroy()` | `core/ui-controller.js` |

## P2 (temuan audit sebelumnya, tanpa test hard baru)

| ID | Perubahan | File |
|---|---|---|
| UI-01 | Handler `keydown` Escape menutup kedua menu dan mengembalikan fokus ke trigger | `core/ui-controller.js` |
| UI-02 | Nama launcher mengikuti OS (`Linux_Start.sh`, `MacOS_Start.command`, `start.bat`) di 8 lokasi | `core/ui-controller.js` |
| UI-03 | Media query `max-width:360px`: grid tombol 2 kolom, padding lebih sempit, tidak overflow di 230 px | `popup.html` |
| W-03 (bagian) | Client timeout harness 1800 → 1860 s dan `metadata.timeoutMs` dikirim eksplisit | `harness_loop.py` |
| W-04 | Pesan timeout memakai nilai `timeout` aktual, bukan hardcode 120 s / 20 s | `core/main.js` |
| W-07 | Metadata A2A harness menyertakan `harness`, `agentId`, `sessionId` | `harness_loop.py` |
| SEC-08 | Host header dengan `@` (userinfo/rebinding trick) ditolak | `bridge_auth.py` |

## QA live Brave — bug yang lolos dari stub-DOM

| ID | Temuan | Perbaikan | Bukti |
|---|---|---|---|
| LIVE-01 | `#zs-action` terlihat, `disabled=false`, tetapi `getComputedStyle(button).pointerEvents === "none"`; `elementFromPoint` kena input Gemini. Gemini mengatur `pointer-events:none` pada `.input-area-container` dan bar di-inject di dalamnya | `#zs-bar, #zs-bar button, #zs-bar select { pointer-events: auto }` di `overlay.css` | TDD `test-ui-start-model-hard.js` T5e RED → GREEN; `e2e/live_start_button_e2e.py` klik mouse sungguhan via CDP: **5/5 PASS** pada `/u/2/app` (akun kampus) |
| HARNESS-01 | Soak 30 menit gagal: header `Authorization` tidak dikirim (401) dan `await` pada fungsi sinkron `cdp_health_sync` | `http_json(..., token=)` + hapus `await` salah | `e2e/live_brave_30m_stability.py` |
| HARNESS-02 | Run v2: 30,01 menit, bridge 361/361 pong + 31/31 tool call + 0 disconnect, tapi CDP 1/59 (`tab target gone`) dan A2A `TASK_STATE_FAILED` karena tab bukan fresh chat ("No agent. Open a new chat.") | preflight klik **New chat** + verifikasi `replies=0`/`Ready.`, re-bind target CDP otomatis | `artifacts/live_brave_30m_stability.json` (v2), soak v3 berjalan |
| LIVE-02 | `#zs-menu` dibuka pada posisi statis y=804 px (viewport 798 px) sehingga jatuh di bawah composer/sidebar saat loop rAF geometri stale setelah reload ekstensi | panggil `positionMenu(bar.getBoundingClientRect())` **sinkron** di `toggleMenu` | TDD `T4f` RED → GREEN; live Brave: menu `[x=194,y=358,bottom=657]`, input `y=706` |
| LIVE-03 | Saat sidebar Gemini terbuka, composer berada di bawah drawer (`mat-drawer-shown`, 320 px) sehingga `#zs-composer-glow` dan bar tergambar menimpa sidebar | `providers/gemini.js` mengekspor `overlayBlocking()`; core menyembunyikan bar **dan** glow saat drawer tampak | TDD `test-gemini.js` + `T6a/T6b/T6c` RED → GREEN; live Brave: drawer `glow:none, bar:none`, tutup drawer `glow:block, bar:flex` → **8/8 PASS** |

## Catatan "⚠ unstable" di Gemini

Bukan error. Label tetap dari `providers/gemini.js:978-982`: peringatan bahwa **Gemini bisa berhenti memakai tool pada sesi panjang** (perilaku model, bukan bug prompt). Tooltip/klik menampilkan: "Gemini may stop using tools in long sessions. Remind it to use the commands, or start a new chat". Muncul karena `P.unstableWarning` ada; `placeUnstable()` menaruh pill di atas bar.

## Batch terakhir — item "Lainnya" (semua sudah diubah)

| Item | Perbaikan | Bukti |
|---|---|---|
| Routing A2A ke tab salah | `routeFor()` meneruskan `metadata.tabId` / `metadata.tabUrl` ke `tabForRoute()` yang sudah mendukung keduanya | `test-background.js`: tab pin hints PASS; guard `tests/test_remaining_hard.py` |
| Submit ke-9 nunggu 30 s | `slot_wait_seconds` default 30 → **1,0 s**, masih bisa dioverride per server | `tests/test_remaining_hard.py` PASS |
| Objek MCP stale sesudah SIGKILL | `_inline_restart_server()` dipakai ulang; server yang sudah resolved tapi `not alive` di-restart inline, bukan raise | guard PASS; `e2e/e2e_live.py` 26/26 |
| `alive` sebelum `ready` | status menambah `starting`; `alive` hanya true bila `ready` atau tools sudah ada | guard PASS |
| Selector Gemini drift | komentar/selector memakai child stabil `input-area-v2`, bukan tag wrapper `fieldset`/`div` | `test-gemini.js` PASS |
| Plugin A2A Hermes tanpa metadata | plugin asli dipatch: `a2a_call` menerima `metadata`, `_send_task` selalu menulis `params.metadata`; backup `tools.py.webmcp-backup` | `PLUGIN_METADATA_PASS` (capture body) |

Masih sengaja tidak diubah: prefix origin `chrome-extension://` tanpa ID (web page tidak bisa memalsukan Origin) dan A2A bearer-token lockout (tidak ada test hard yang mengikat).

Verifikasi batch: `pytest -q` **258 passed**, seluruh node stub-DOM suite hijau, `node --check background.js/gemini.js` OK.

## Verifikasi

Lihat output perintah pada percakapan: `python3 -m pytest -q`, node stub-DOM suite,
`e2e/e2e_live.py`, `e2e/e2e_security_regressions.py`, `node --check`.
