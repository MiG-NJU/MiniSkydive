# KuroCat-derived pet runtime

This directory builds the MiniSkydive desktop-pet renderer from the MIT-licensed
[KuroCat](https://github.com/qianyiai/KuroCat) project at a pinned upstream
commit. It does **not** use KeyCat source, assets, or binaries.

## Build

Requirements for developers/build agents only:

- Git
- Node.js LTS and npm
- Rust stable with the MSVC toolchain and Windows SDK

From the MiniSkydive repository:

```powershell
powershell -ExecutionPolicy Bypass -File windows\kurocat\build.ps1
```

The script checks out the exact upstream commit recorded in the script, changes
the Tauri application identity to MiniSkydivePet, disables the separate
installer bundle, builds the Windows executable and copies the upstream MIT
license and README beside it.

The output is `windows/kurocat/MiniSkydivePet.exe`. This build is currently a
standalone renderer validation artifact. The MiniSkydive parent-process bridge,
Agent event transport, and final one-app packaging are separate integration
steps and are not claimed to be complete yet.

## Copyright and notices

- Upstream: KuroCat, https://github.com/qianyiai/KuroCat
- License: MIT. The upstream LICENSE file is copied next to the built runtime.
- Pinned revision: `2b1081afbb634d9a63bded53bd89a6b95b892764`
- Default cat skin: upstream built-in `black` / `小黑猫`.

Keep the license and required attribution notices with any redistributed
binary. Do not remove upstream notices or present upstream work as wholly
original MiniSkydive code.
