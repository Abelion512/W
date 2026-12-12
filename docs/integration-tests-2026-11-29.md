# Integrasi live — Hermes A2A + OpenCode MCP (29 Nov 2026)

Bukan simulasi. Keduanya dijalankan terhadap bridge dan workspace sungguhan.

## 1. Hermes → A2A (`http://127.0.0.1:17614/`)

Jalur yang didokumentasikan di `docs/a2a.md`: `scripts/a2a_call.py` (reference
client Hermes yang selalu mengirim `metadata`).

Perintah (tugas berat, 5 langkah, tanpa ping-pong):

```
python3 scripts/a2a_call.py "AUDIT MULTI-LANGKAH via tool MCP ..." \
  --provider gemini --tier balanced --category audit --timeout-ms 600000
```

Hasil: `EXIT=0`, task `task-fa0213102c2c412d90dfbf1b473fbc99`,
state `TASK_STATE_COMPLETED`. Model menjawab dengan `file:line` yang sesuai sumber:

| Konstanta | Nilai | Sumber |
|---|---|---|
| `DEFAULT_PORT` | `17614` | `a2a_server.py:31` |
| `DEFAULT_TIMEOUT_MS` | `1_800_000` | `a2a_server.py:35` |
| `MAX_CONCURRENT_SUBMITS` | `8` | `a2a_server.py:42` |
| `MAX_REQUEST_FRAME_BYTES` | `2 * 1024 * 1024` | `bridge.py:116` |

Juga menjalankan `git status --short` lewat tool bersandbox dan menjelaskan
perlakuan submit ke-9 (`a2a_server.py:773-776`). Log lengkap:
`/tmp/opencode/hermes_a2a_live.log`.

Setelah perbaikan routing, plugin yang sudah dipatch dijalankan lagi dengan pin
`tabId` numerik + `tabUrl` marker: `e2e/hermes_a2a_pinned_live.py`. Hasil:
`EXIT=0`, tab target `553F51F9F044` (Chrome tab id `1094813821`) berubah dari
`Ready./replies=0` menjadi `Active · 30 tools · repo` dengan `replies=8`; task
`completed` dalam 121,3 s; jawaban memuat `bridge.py:116` dan
`snapgent-extension/core/main.js:975/965/3265`. Evidence:
`artifacts/hermes_a2a_pinned_live.json`. Ini membuktikan pin tab sungguhan
berfungsi, bukan hanya guard stub.

Plugin Hermes asli (`plugins/platforms/a2a/tools.py` → `a2a_call`) juga dipanggil
langsung dengan tugas berat lain. Hasil: `EXIT=0`, state `completed`,
context `ctx-0e08e052b94c48d9a987ac6e8bc84a15`. Model melaporkan watchdog retry
di `snapgent-extension/core/main.js:790-801`, `MAX_REQUEST_FRAME_BYTES` di
`bridge.py:116`, dan branch aktif `fix/limit-retry-and-core-cleanup` dari tool
`git rev-parse` — semuanya cocok dengan sumber. Log:
`/tmp/opencode/hermes_plugin_a2a_live.log`.

Catatan: plugin asli masih tidak mengirim `metadata` (gap yang sudah
didokumentasikan), jadi routing provider/tier tidak bisa dipaksa lewat plugin.
Reference client menutup gap itu.

## 2. OpenCode → MCP workspace

Server didaftarkan dengan:

```
opencode mcp add workspace /usr/bin/python3 /media/abelion/Isaf/ican/project/webmcp/workspace_mcp.py \
  --env ZS_WORKSPACE_ROOT=/media/abelion/Isaf/ican/project/webmcp
```

Tertulis di `opencode.json` (project config). Verifikasi:

```
opencode mcp list   -> ✓ workspace connected
```

Panggilan alat sungguhan melalui OpenCode Code Mode:

- `tools.workspace.get_workspace_info()` → nama `webmcp`, path repo, `is_git_repository: true`
- `tools.workspace.read_file_lines({path:"bridge.py",start_line:1,end_line:3})`
  → tiga baris pertama `bridge.py` persis
- `tools.workspace.git_status()` → daftar perubahan kerja yang benar

Ini membuktikan stdio MCP `workspace_mcp.py` kompatibel dengan OpenCode,
termasuk batas workspace root.

## 3. Guard otomatis

```
python3 -m pytest -q tests/test_integrations_config.py  -> 2 passed
python3 -m pytest -q                                   -> 253 passed
node snapgent-extension/tests/test-*.js                -> semua hijau
```

`tests/test_integrations_config.py` menjaga:
- entri MCP `workspace` di `opencode.json` tetap valid dan menunjuk ke
  `workspace_mcp.py` + root yang benar;
- `scripts/a2a_call.py` tetap menyertakan `provider`, `modelTier`, `timeoutMs`
  pada setiap `SendMessage` (ini yang dipakai Hermes).

## Re-live setelah semua fix (sesi ini)

| Lane | Hasil |
|---|---|
| Brave `/u/2/app` start-click + menu + drawer | **8/8 PASS** (`artifacts/live_start_button_e2e.json`) |
| Hermes A2A plugin dengan pin `tabId`/`tabUrl` | **PASS**, task `completed` 121,3 s, tab target `Ready.`→`Active`, `replies=8` (`artifacts/hermes_a2a_pinned_live.json`) |
| OpenCode MCP | `✓ workspace connected` sebelum restart; panggilan nyata `get_workspace_info` / `read_file_lines` / `git_status` PASS |
| Python e2e | `pytest 258 passed`, `e2e_live 26/26`, `security regressions 7/7` |
| Node | 18 file stub-DOM PASS, 4 `node --check` OK |

Saat verifikasi MCP ditemukan bug `read_file_lines` mengembalikan satu baris
ekstra (`end_line=3` ikut mengembalikan baris 4). TDD guard ditambahkan
(`test_read_file_lines_end_line_is_inclusive`), lalu `_iter_file_lines` dipanggil
dengan `end_line` (bukan `end_line + 1`). Stdio server langsung kini mengembalikan
tepat 3 baris. `pytest -q` akhir: **259 passed**.

Catatan: proses MCP OpenCode yang lama dihentikan untuk memuat kode baru;
status `opencode mcp list` perlu restart sesi OpenCode untuk reconnect. Config
`opencode.json` tetap benar dan stdio server terverifikasi langsung.

## Risiko

- Peer `9remote` dan `linear` di config OpenCode global sedang `failed`
  (tidak terkait workspace MCP). Tidak diubah.
- Hasil model bergantung pada tab provider yang sedang aktif; konfirmasi
  `file:line` di atas sudah cocok dengan sumber pada saat pengujian.
