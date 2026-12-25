# MiniSkydive native cat (local personal-use build)

The rendering and animation engine is from
[KeyCat Slim](https://github.com/blycr/KeyCat_Slim), pinned to
`b52d6b1ebc744d18151a687da21cbb0b6de9ee72`. See its MIT LICENSE and NOTICE.
The cat character concept is credited to ElloboDK; the local renderer is not
included in MiniSkydive's public releases or repository. Do not distribute the
built executable or the original cat assets without the appropriate permission.

## Build on Windows

Install Rust stable MSVC from https://rustup.rs/ and Visual Studio Build Tools
with the C++ desktop workload and Windows SDK. Git is also required.

From the MiniSkydive repository:

```powershell
powershell -ExecutionPolicy Bypass -File windows\keycat\build.ps1
```

The script clones the pinned upstream into a dedicated local source directory,
adds the MiniSkydive entry point, builds it, then writes
`windows/keycat/MiniSkydivePet.exe`. The executable and upstream notices are
gitignored, and the public package intentionally excludes them.

## Use

- Start MiniSkydive normally. It launches the native child and hides the orb
  only after the renderer reports ready. If the native child is unavailable,
  the original orb remains usable.
- Left-click the cat to open/close the existing voice wave. Right-click opens
  MiniSkydive's conversation/history/settings panel. Press and drag to move it.
- Agent command start/end events animate the original engine's existing
  keyboard, gaze and mouse; physical user input does not drive those animations.
- For quick commands, poses are visually held briefly without delaying Agent
  execution. Actual key text is never transferred to the renderer.
- The Agent temporarily makes the native window click-through before actual
  pointer commands. The renderer is also excluded from screen capture where
  supported by Windows.
- Run `windows/preview.bat` for a simulated offline demonstration: right-click
  the cat and submit a text task. No real desktop actions are performed.

The original KeyCat Slim engine has one mouse-button animation; left/right
click share that native pose, and double click produces two pulses.
