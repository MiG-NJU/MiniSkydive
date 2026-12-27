# macOS Permission Prompt Loop — Root Cause & Fix (TCC Stale Grant)

Applies to: the MiniSkydive macOS client (`app/build/MiniSkydive.app`).

## Symptom

- System Settings → Privacy & Security → Screen & System Audio Recording shows **MiniSkydive = ON**.
- Yet the app keeps prompting "MiniSkydive.app would like to record this computer's screen and audio", and opening System Settings shows the switch already on, so there is nothing to re-check.
- The app also shows its own warning strip: "Screen Recording required — enable MiniSkydive in System Settings …".

Restarting the app does not help.

## Root cause

macOS TCC does not grant access based on the switch alone. It stores a **designated requirement**
(code signature requirement) with each grant.

- The grant on this Mac was pinned to
  `identifier "ai.miniskydive.app" and certificate leaf = H"033e9fd4…"`.
- Every time the app is **re-bundled** (`app/scripts/bundle.sh`) its code signature changes, so the
  stored requirement no longer matches the running binary.
- `tccd` logs on every request:

  ```
  Failed to match existing code requirement for subject ai.miniskydive.app and service kTCCServiceScreenCapture
  ```

- The switch still reads ON because it only looks at `auth_value`, never re-validating the stored
  requirement. Hence "switch ON, prompt forever".

In short: **the stored grant is stale; the switch is a false "ON".**

## Fix (one time, ~1 minute)

1. Quit MiniSkydive.
2. Reset the stale grant rows:

   ```bash
   tccutil reset ScreenCapture ai.miniskydive.app
   tccutil reset Accessibility ai.miniskydive.app
   ```

3. Launch MiniSkydive again. macOS prompts once — click "Open System Settings" and check
   **MiniSkydive** in the list.
4. Keep the app running and **do not re-bundle** (a re-bundle changes the signature and the grant
   stops matching again).

## Long-term: pin the signing identity

`app/scripts/bundle.sh` now looks for the local self-signed certificate `Skydive-Agent Dev` and signs
with it when present:

- its certificate hash goes into the designated requirement, which stays **identical across
  rebuilds**, so TCC grants keep matching;
- only when the certificate is missing does it fall back to ad-hoc signing (adhoc changes CDHash on
  every build and therefore always loses grants).

Create the certificate once per machine:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem \
  -days 3650 -subj "/CN=Skydive-Agent Dev" \
  -addext "basicConstraints=critical,CA:FALSE" \
  -addext "keyUsage=critical,digitalSignature" \
  -addext "extendedKeyUsage=critical,codeSigning"
openssl pkcs12 -export -legacy -inkey key.pem -in cert.pem -out id.p12 -passout pass:"temp123"
security import id.p12 -k ~/Library/Keychains/login.keychain-db -P "temp123" -T /usr/bin/codesign
```

> A self-signed certificate is not trusted by default (`CSSMERR_TP_NOT_TRUSTED`) and it has no
> timestamp authority, so `bundle.sh` skips `--timestamp` for it. This does not affect TCC: TCC pins
> the certificate hash, not the trust chain.

## In-app self-service

Settings → Permissions now has a **"Reset Permissions & Relaunch"** button
(`MiniSkydiveViewModel.resetPermissionsAndRelaunch()`): it runs the two `tccutil reset` commands and
relaunches the app, then you grant access once via the prompt.

## Why the prompt seemed to fire every 2.5 s

- The permission watchdog polls every 2.5 s and `CGPreflightScreenCaptureAccess()` surfaces the
  system prompt when access is missing.
- After the fix: the stale grant is reset so the requirement matches; capture retries back off
  exponentially (4 s → 5 min); a dismissed banner stays dismissed for the session.

## Verification

```bash
# 1) no mismatch means the grant matches again
log show --last 2m --predicate 'process == "tccd"' --style compact \
  | grep "Failed to match existing code requirement for subject ai.miniskydive"

# 2) no prompt process
ps aux | grep universalAccessAuthWarn | grep -v grep

# 3) current code requirement
codesign -d --requirements - app/build/MiniSkydive.app
```

Result after the fix: `mismatch = 0`, no prompt process, and no "Screen Recording required" strip
in the app.

## Appendix: speaker model choice (speaker gate)

Settings → General → Only My Voice → Model offers two local ONNX models:

| Choice | File | Size | Notes |
|---|---|---|---|
| **ERes2NetV2 (default)** | `3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx` | ~71 MB | Better on short utterances: VoxCeleb1-O EER 0.98% @3s, 1.48% @2s ([arXiv:2406.02167](https://arxiv.org/abs/2406.02167)) |
| CAM++ | `3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx` | ~28 MB | Lighter; CN-Celeb EER 6.78% |

Switching models requires re-enrolling your voice (voiceprints are model-specific; the app detects
the mismatch and asks you to record again). CLI: `enroll-speaker --model eres2netv2|campplus`.

## References

- Apple Developer Forums — ad-hoc signed apps lose Screen Recording permission after updates
- macshot issue #496 — `tccutil reset ScreenCapture <bundle-id>` fixes the stale-grant loop
- Hermes Agent issue #86385 — TCC grants are keyed to `csreq`; old grant rows never self-refresh
- virtual-display `DEVELOPMENT.md` — stable signing identity + `tccutil reset` is the standard fix
