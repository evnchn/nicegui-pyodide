# RECORD: NiceGUI's own browser tests, without a server

Done when: all 857 tests in `suite/tests.txt` (NiceGUI v4.2.0, unmodified) pass with NiceGUI running inside the browser tab,
except those listed under "Ceiling".

Score now: **97.9% (839 of 857)**  |  command: `./suite/prepare.sh inputs && python suite/run.py suite/tests.txt --inputs inputs`  |  measured: 2026-12-30, 908100c, M4 MacBook, 4 shards

| same tests, same Mac | all 857 | sample of 122 |
|---|---|---|
| normal NiceGUI server | 854 | 122 |
| **server mode** (this branch) | **839** | 118 |
| shipped 0.2.0 design (`--bridge`) | not run | 73 |
| Floor: blank page, no app | not run | 3 |

The sample is every 7th test of the list, because the shipped design needs a new process for each test.
On GitHub's Linux runners server mode scores 845 of 857, 98.6% (`own-tests` job, 908100c).

Ceiling: about 849. These 8 cannot pass inside a browser tab:

- `test_background_tasks.py::test_create_tasks`: needs a moment without a running event loop, a browser always has one
- `test_serving_files.py::test_single_use_file_is_served_exactly_once[static]` and `[media]`: start threads, WebAssembly has none here
- `test_storage.py::test_storage_cookie_headers[False]` and `[True]`: read `Set-Cookie`, which browsers hide from scripts
- `test_storage.py::test_user_and_general_storage_is_persisted`: clears Chrome's cookies, but the app's cookies live in Python, because a service worker cannot store them
- `test_lifecycle.py::test_disconnect_without_client_id_in_connect_query`: a Python socket.io client needs real sockets
- `test_reconnect.py::test_stale_socket_disconnect_does_not_wedge_a_reconnected_browser`: closes the WebSocket, a service worker cannot serve one

`test_reconnect.py::test_reload_when_auth_proxy_redirects` needs a second origin, which might be possible with a second engine.

Frozen: `suite/tests.txt`, NiceGUI's `tests/` folder and `nicegui/testing/`, and what `suite/run.py` counts as passed.

What the score does not tell:

- Expected failures count as passed, in every row of the table. There is one: `test_marker_injects_main_file_for_screen_plugin`.
- If a test hangs the tab, the rest continues in a new one, so a failure caused by an earlier test can be hidden.
- A few tests check right after a click or key press. A round trip takes 20 to 80 ms here, so the score moves by a few between runs.
  The last three full runs gave 840, 840 and 839, with 13 tests failing in all of them and 9 in some.
- pytest forces `show=False, reload=False` and refuses scripts without pages, so `suite/test_demo.py` covers those with real builds.

## Other browsers

The sample of 122 through `suite/playwright_driver.py`, 2026-12-30, Playwright 1.66.1.
Command: `python suite/run.py sample.txt --inputs inputs --browser firefox`, with every 7th line of `suite/tests.txt`, beginning with the 4th.

| browser | server mode | normal server | only server mode fails |
|---|---|---|---|
| Firefox 162.0.1 | 115 | 120 | 3 of the 8 from "Ceiling", 2 below |
| WebKit 27.2, not Safari itself | 113 | 117 | 3 of the 8 from "Ceiling", 1 below |
| Chromium 161, to check the driver | 116 | not run | |

- `test_no_cyclic_references` (both) looks right after a click. With a wait of 0.5 s it passes.
- `test_change_source` (Firefox): Firefox logs an error of its own if a page cancels a request that a service worker answers.
  A real video plays and seeks. The same line can fail `test_xss_sanitization`, so Firefox scores 1 less in some runs.
- Both fail on a normal server, too: `test_event_modifiers`, and tests that expect Chrome's way to write a color or border,
  its `Tab` order or its silence about `ResizeObserver`.
- The Chromium score is from before two fixes to the driver, after which `test_theme_url` and `test_opening_link_in_new_tab` pass.

## Attempts (newest first, never edit an old row)

| date | model | score | what it tried | where it got stuck |
|---|---|---|---|---|
| 2026-12-30 | Claude Opus 5.6 | 839 of 857 | fixes from a review by Codex: one engine per browser, startup race, cookie expiry, abandoned streams; cookies no longer cleared for a test (-1) | the tests above, and timing |
| 2026-12-30 | Claude Opus 5.6 | 840 of 857 | deep links, cookie paths, error pages, back button | the tests above, and timing |
| 2026-12-30 | Claude Opus 5.6 | 836 of 857 | signalling a broken stream to the browser | broke NiceGUI's error pages, which raise again after they were sent; a normal server showed the idea was wrong |
| 2026-12-30 | Claude Opus 5.6 | 839 of 857 | downloads, uploads, closed pages, `app.shutdown()`, `run.cpu_bound` | timing |
| 2026-12-30 | Claude Opus 5.6 | 763 of 857 | unmodified server in Pyodide, service worker instead of a socket | restarts, downloads, uploads |
| 2026-12-30 | shipped 0.2.0 | 73 of 122 | `nicegui.js` patched by hand, FastAPI stubbed | one page per process, no HTTP; 7 tests hang, also in a second run of only those 7 |

## What Evan disagreed with

Nothing yet, not reviewed.

## Not tried yet

- Slowing the app down when a page reads a large download slowly. All of it is held in memory now.
- A `MessageChannel` posing as the `WebSocket` in the page. It should cut the round trip and settle most timing failures.
- Running the engine in a worker, so that slow Python does not freeze the outer page.
- Safari itself, and all 857 tests in Firefox and WebKit.
- `test_fullscreen_button_click` fails often here and never on a normal local server: NiceGUI answers the browser's own
  fullscreen event with a second `enter`, which Chrome refuses if it arrives after the exit. A remote server with similar lag may show the same.
