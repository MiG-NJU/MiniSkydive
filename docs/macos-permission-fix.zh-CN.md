# macOS 权限反复弹窗问题与修复方案（TCC Stale Grant）

适用于：MiniSkydive macOS 客户端（`app/build/MiniSkydive.app`）。

## 现象

- 系统设置 → 隐私与安全性 → 录屏与系统录音 里 **MiniSkydive 的开关显示已开启**；
- 但 App 启动后仍反复弹出“MiniSkydive.app 想要录制此电脑的屏幕和音频”，点“打开系统设置”进去发现开关已经是开的，无处可点；
- App 自身也会显示“需要屏幕录制权限——请在系统设置中勾选 MiniSkydive…然后重新启动”的黄色提示条；
- 反复重启 App 无效。

## 根因

macOS 的 TCC 授权**不是只看开关**，而是看写入授权的“代码要求（designated requirement）”。

- 该系统上授权记录绑定的要求是：`identifier "ai.miniskydive.app" and certificate leaf = H"033e9fd4ade9868d1864330125612f603b156adf"`。
- App 每次被**重新打包**（`app/scripts/bundle.sh`）后代码签名变化，原来存进 TCC 的那条要求与当前 App 对不上。
- `tccd` 日志会出现：

  ```
  Failed to match existing code requirement for subject ai.miniskydive.app and service kTCCServiceScreenCapture
  ```

- 开关显示 ON 是因为它只读取 `auth_value`（允许/不允许）这一位，并不会校验上面的要求是否仍匹配。所以出现“开关是开的、但一直弹窗”的假象。

一句话：**存的授权过期了（stale grant），开关是假的“已开”。**

## 修复步骤（一次性，约 1 分钟）

1. 退出 MiniSkydive。
2. 终端执行（清掉过期授权行）：

   ```bash
   tccutil reset ScreenCapture ai.miniskydive.app
   tccutil reset Accessibility ai.miniskydive.app
   ```

3. 重新打开 MiniSkydive，系统会重新弹一次授权框，点“打开系统设置”在列表里把 **MiniSkydive** 勾上即可。
4. 保持 App 运行，不要再重新打包（重新打包会换签名，授权又失效）。

## 长期不复发：固定代码签名

`app/scripts/bundle.sh` 现在会自动寻找本地自签名证书 `Skydive-Agent Dev`，找到就用它签名：

- 该证书的指纹写进了 designated requirement，**重新打包后要求不变**，授权不再失效；
- 若没有该证书，才回退到 adhoc 临时签名（adhoc 签名每次打包换 CDHash，授权必然失效）。

生成该证书（已在本机执行过一次；换机器时手动做一遍）：

```bash
openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem \
  -days 3650 -subj "/CN=Skydive-Agent Dev" \
  -addext "basicConstraints=critical,CA:FALSE" \
  -addext "keyUsage=critical,digitalSignature" \
  -addext "extendedKeyUsage=critical,codeSigning"
openssl pkcs12 -export -legacy -inkey key.pem -in cert.pem -out id.p12 -passout pass:"temp123"
security import id.p12 -k ~/Library/Keychains/login.keychain-db -P "temp123" -T /usr/bin/codesign
```

> 注：自签名证书默认不被系统信任（`CSSMERR_TP_NOT_TRUSTED`）。这不影响 TCC：TCC 记录的是证书指纹，
> 只要签名身份固定，授权就不会因为重打包而失效。

## App 内的自助入口

设置 → 权限 页已新增 **“重置权限并重新授权”** 按钮（`MiniSkydiveViewModel.resetPermissionsAndRelaunch()`）：

- 点击后自动执行上面两条 `tccutil reset` 并重启 App，随后按提示重新勾选一次授权。

## 为什么会“每 2.5 秒弹一次”

App 的权限看门狗每 2.5 秒检查一次权限，`CGPreflightScreenCaptureAccess()` 在权限未授权时会触发系统授权框。
修复后：

1. 过期授权被重置，授权要求匹配，采集正常；
2. 采集失败的重试加了指数退避（4s → 5min），不会每 2.5 秒去撞一次授权；
3. 提示条关闭后本轮不再自动重开。

## 验证方法

```bash
# 1) 没有 mismatch 才算授权匹配成功
log show --last 2m --predicate 'process == "tccd"' --style compact | grep "Failed to match existing code requirement for subject ai.miniskydive"

# 2) 没有弹窗进程
ps aux | grep universalAccessAuthWarn | grep -v grep

# 3) 当前 App 的签名要求
codesign -d --requirements - app/build/MiniSkydive.app
```

修复后实测：`mismatch = 0`，无弹窗进程，App 界面无“需要屏幕录制权限”提示条。

## 参考

- Apple 开发者论坛：adhoc 签名应用更新后丢失屏幕录制权限 ← 每次签名变化都被系统视为新 App
- macshot issue #496：`tccutil reset ScreenCapture <bundle-id>` 解决 stale TCC 授权循环
- Hermes Agent issue #86385：TCC 授权按 `csreq` 绑定，旧授权行不会自动刷新
- virtual-display `DEVELOPMENT.md`：固定签名身份 + `tccutil reset` 是标准做法


---

## 附：宿舍多人说话时的“只听我的声音”过滤（声纹门禁）

若宿舍里舍友说话会被误识别成你的指令，可开启**声纹门禁**（只响应你一个人的声音）：

1. **打开设置 → 通用 → 只听我的声音（声纹门禁）**，点 **“录制我的声音（5 秒）”**，按提示录几段自己的声音。
2. 录完自动生成声纹（只存数字向量，不存录音），并自动打开门禁开关。
3. 相似度阈值默认 **0.62**；太严（漏听自己）就调低，误放舍友就调高。
4. 命令行等价操作：

   ```bash
   python -m skydive_agent enroll-speaker --wav 我的声音.wav
   python -m skydive_agent verify-speaker --wav 待测片段.wav
   ```

工作原理：VAD 检测到有人说话后，先过 **声纹模型**（本地 CPU 运行）与已录入声纹比对；比对不通过直接丢弃，不转文字、不触发任务，也不触发“说到一半提前执行”。

**可选模型**（设置 → 通用 → 只听我的声音 → 模型）：

| 选项 | 文件 | 大小 | 说明 |
|---|---|---|---|
| **ERes2NetV2（默认）** | `3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx` | ~71MB | 短语音更强：VoxCeleb1-O EER 0.98% @3s、1.48% @2s（[arXiv:2406.02167](https://arxiv.org/abs/2406.02167)） |
| CAM++ | `3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx` | ~28MB | 更轻量，中文集 EER 6.78% |

切换模型后需要**重新录制声纹**（不同模型算出的声纹不通用，程序会自动识别并要求重新录入）。命令行切换：`enroll-speaker --model eres2netv2|campplus`。

两个开关：

- `unknown_policy = "drop"`（默认）：拿不准（多人混声）时直接丢弃，防误操作；
- `fallback_accept = true`（默认）：门禁本身出错（模型/声纹缺失）时放行，避免完全听不见。

实测参考：同一人不同段落相似度约 0.83～0.95 通过，另一人声音约 0.27～0.33 拒绝，单次比对约 47～110ms。

> 局限：声纹只能判断“是不是你的声音”，判断不了“是不是在对你说话”；刻意模仿你说话挡不住。
