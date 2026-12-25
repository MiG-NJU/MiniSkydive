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

## Current implementation slice

- `windows/pet_protocol.py` defines a renderer-neutral event schema and
  physical-screen coordinate conversion.
- `tests/test_pet_protocol.py` covers event allowlists, negative monitor
  origins, clamping and JSON serialization.
- `windows/kurocat/build.ps1` checks out the pinned KuroCat commit, changes
  the Tauri app identity, builds a standalone Windows renderer and preserves
  the upstream MIT license and README beside the executable.
- The Windows Actions workflow now has a separate KuroCat renderer build job
  and publishes the renderer plus notices as a test artifact.

The renderer build and MiniSkydive IPC integration are separate gates. The
KuroCat build artifact is currently a standalone visual validation build; it
is not yet wired to MiniSkydive's Agent events or included in the final
single-app installer. The previous KeyCat path remains only as a temporary
local fallback during migration. It must be removed from the final public
build once the KuroCat runtime has passed the same acceptance tests.

## Planned runtime extraction

1. Create a minimal Tauri/Vite runtime from the pinned KuroCat source.
2. Keep the 3D engine, black cat skin, keyboard/mouse model, required shaders,
   animation dependencies and transparent pet window.
3. Remove unrelated games, social features, pet marketplace, wardrobe UI,
   aquarium, piano, updater and independent agent/MCP server features unless
   a dependency is proven necessary for the pet runtime.
4. Add a dedicated MiniSkydive runtime entry point. Default skin must be
   `black`; do not expose a skin selector in the first release.
5. Launch and supervise this runtime from MiniSkydive. Keep a fallback UI if
   the runtime fails to start. Shutdown the child reliably with the parent.
6. Map Agent status/action/gaze/feedback events to the runtime. Gaze coordinates
   are physical desktop coordinates and must account for virtual-screen origin,
   monitor layout, DPI scaling and the pet window rectangle.
7. Add Windows packaging only after the standalone runtime builds reproducibly.

## Acceptance gates

- The default rendered character is the built-in `black` skin.
- MiniSkydive starts one user-facing app; the pet runtime is an internal child.
- No separate Node.js, Rust, Conda or KuroCat installation is required for users.
- A runtime crash does not disable voice interaction; fallback UI remains usable.
- Parent shutdown leaves no child process behind.
- Agent events never inject real keyboard input merely to animate the cat.
- Multi-monitor and mixed-DPI gaze/drag tests pass.
- Third-party notices are shipped with the installer.
