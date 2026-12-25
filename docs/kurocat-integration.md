# KuroCat classic black cat integration

## Target appearance

MiniSkydive adopts KuroCat's built-in **classic black cat** as the default desktop pet.
The upstream skin is defined by `id: "black"` and `name: "小黑猫"` in
`src/builtinCats.ts`. Its charcoal coat and lime-green eyes match the user's
reference screenshot. The screenshot is a visual target, not a source asset.

## Pinned upstream

- Repository: https://github.com/qianyiai/KuroCat
- Pinned upstream commit: `2b1081afbb634d9a63bded53bd89a6b95b892764`
- Upstream version observed in package metadata: `5.2.7`
- License: MIT; retain the upstream copyright and license text.
- The upstream repository contains additional assets and dependencies. Before
  redistributing a bundled runtime, audit every asset actually included in the
  production bundle and preserve any separate attribution/license notices.

Do not track the moving upstream `main` branch from the build. Vendor or fetch
the pinned commit reproducibly, and record any local patches separately.

## Integration boundary

MiniSkydive remains the only user-facing application and owns:
- microphone, ASR, LLM, Agent lifecycle and computer-use execution;
- conversation/history/settings UI;
- API keys, privacy policy, update flow and application shutdown.

The KuroCat-derived child runtime owns only:
- transparent always-on-top pet window and rendering;
- the built-in black cat, 3D keyboard/mouse and animation engine;
- local pet interactions and renderer-side animation state.

The bridge is a versioned JSONL protocol. It must not forward prompt text,
typed characters, clipboard contents, screenshots, audio, API keys or raw tool
arguments. Only allowlisted status/action/feedback events and physical-screen
target coordinates may cross the process boundary.

## Runtime flow

1. `windows/native_pet.py` starts only the bundled `windows/kurocat/out/MiniSkydiveKuro.exe --miniskydive`. The child receives a restricted environment and private stdin/stdout pipes.
2. `windows/kurocat/src/main.rs` creates a transparent, initially hidden and click-through WebView2 window. `pet.ts` selects black, renders a WebGL frame and signals readiness. The parent checks the protocol version, skin and physical window bounds before hiding the fallback orb.
3. `pet_motion.py` schedules short synthetic animations. The parent sends coalesced v1 poses with normalized state, target, gaze, button state and two virtual paw flags. `pose.mjs` converts coordinates to the engine's 0–1 convention and detects edges. No OS keyboard or mouse hooks are installed by the renderer.
4. The host reports click, menu and position events. Before dispatching an Agent pointer command the parent asks the host to ignore cursor events. A missing acknowledgement cancels that command and retires the stalled renderer.
5. Parent pipe EOF causes the host to exit. If startup exceeds 15 seconds or the child exits, MiniSkydive retains its own voice and panel controls.

## Verification

See [build instructions](../windows/kurocat/README.md). Windows CI checks the driver, synthetic pipe tests, an actual renderer launch, click-through and pipe EOF. The packaging job depends on this renderer and copies only the named artifacts. It builds the installer from the ZIP and verifies the extracted files.

Before public release, check the appearance on a physical desktop, drag across monitors with different scaling and negative origins, test real voice interaction, and review the bundled dependency notices. This implementation does not assess legal clearance for other products or screenshots.
