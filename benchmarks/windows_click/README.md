# Windows 点击准确率评测

在 Windows 交互桌面运行。评测页只模拟控件，保留 Skydive-Arena 原有 13 个任务和排行榜。可先在浏览器打开 [本地练习页](../../skydive-arena/click-accuracy/index.html)，手动点击底部提示指定的目标。手动练习不计入自动评测。

## 运行

从仓库根目录使用 Python 3.11+，推荐在虚拟环境执行。默认使用已安装的 Chrome，也可传 --browser msedge。L2、L3 使用项目 HTTP 视觉模型配置，可能产生费用。请先在 config.toml 中配置模型和服务地址，密钥存放在配置文件同目录的 .env.local 或环境变量。避免提交运行数据和密钥。

```powershell
python -m pip install -e .
python -m pip install playwright
$env:PYTHONPATH = "$PWD/src;$PWD"
python -m benchmarks.windows_click.runner --layer L1
python -m benchmarks.windows_click.runner --layer L2 --coord normalized --count 10
python -m benchmarks.windows_click.runner --layer L3 --preset quick
python -m benchmarks.windows_click.runner --layer all --preset standard --seed 42
```

默认运行全部三层，每层 10 题。--preset standard 每层 100 题。--count N 指定正整数，和 --preset 二选一。--config 指向项目 TOML。--timeout 设置单题运行秒数，默认 60。--windowed 使用较小窗口测试视口变化。--out 指定结果父目录。--browser chromium 需另行运行 python -m playwright install chromium。

**实机运行会占用鼠标。** 保持评测浏览器在主屏前台，关闭可能遮挡页面的窗口，运行中不要手动操作。按 Esc 中止，等待中的请求可能到下一次检查才停止。切换窗口、移动浏览器或缩放变化会中止整批。只允许在测量范围内单击左键，L3 禁止打开应用、输入文本和运行命令。评测成功以网页状态为准，浏览器管理通道只加载、观察和重置。

## 方法

- 题目按题组版本、种子和序号确定。每十题覆盖几何靶标和模拟界面各五档。快速组是标准组的前十题。表格、设置、工具栏等均为网页模拟，不外推到原生应用。固定浏览器版本、字体、DPI、窗口尺寸和种子，才能严格复现画面。
- 启动时在本机用四个色块标定视口原点，用中心色块验证。DPR 与窗口 DPI 用于估算缩放。窗口至少需要 720 × 540 CSS 像素的内容区。校准图仅在内存中使用。模型输入来自浏览器内容区，不含系统桌面、地址栏和评分答案。模型帧按 watch_max_edge 和 jpeg_quality 处理。
- L1 用 WindowsExecutor 输入已知中心。system 是左键按下前即时读取的物理屏幕光标，point 是扣除视口原点后的落点，browser_point 是网页 pointerdown 坐标乘 DPR。三者分别保留。误差用 point 到指定整数中心的欧氏距离，P95 取最近秩。送达率按收到网页按下事件计，目标命中另记。无可用落点时不填零。
- L2 使用独立精简提示词，每题一次定位，要求 click X Y。--coord 同时指定 L2 和 L3 的坐标模式，默认跟随项目配置。模型像素或 0–1000 坐标按首末像素映射到视口。矩形左上包含、右下不含，圆形按半径。主指标是原始命中率，adjusted_hit 另用同一输出走当前项目缩放、取整和可用的偏移配置。输出格式错误或越界算失败。模型服务异常单列。
- L3 每题新建 SkyDiveRuntime 和临时历史目录，通过文本入口和原生提示词自主操作。仅用新的页面截图和原生动作历史纠错，评分结果不回传。L3 不改写原生提示词。旧版本的系统提示可能与配置的坐标模式冲突。检查逐题 mode。指定其他 TOML 不会切换已导入的 Agent 源码。若对比不同工作树，可将目标工作树的 src 放在 PYTHONPATH 首位，保留评测仓库根目录。run.json 记录导入源码摘要和评测仓库 HEAD。
- Hit@1 和 Success@3 分别统计首次按下命中、至多三次尝试内触发目标控件的比例。越界请求消耗一次尝试但不发送给系统。Agent 可自主提前结束。纠错率以首次未完成的有效题为分母，分母为零显示空值。超时和无点击计失败。环境、服务等无效样本排除在有效分母外。连续两次服务异常会停止，未运行数量独列。
- 仅比较相同题目和实验条件。L2 与 L3 的上下文、坐标模式和反馈不同，两者差值不能直接解释成提示词收益。不同视口的物理像素误差也受目标尺寸影响。

## 报告与验证

每次生成 runs/windows-click/时间戳/，含 manifest.json、run.json、cases.jsonl、失败题截图和可离线打开的 report.html。点击报告行查看几何位置与事件。无截图时使用示意图。用 --compare 指定基线运行目录，也可离线重建报告。

```powershell
python -m benchmarks.windows_click.report runs/windows-click/CURRENT --compare runs/windows-click/BASELINE
python -m pip install pytest
python -m playwright install chromium --only-shell
python -m pytest tests/test_click_benchmark.py -q
python skydive-arena/check.py
```

将 CURRENT 和 BASELINE 替换为实际目录名。按层级、版本、种子和题号对比，分别比较 L1 距离、L2 原始命中、L3 最终完成。缺失或无效题不记成退步。自动化测试使用模拟输入和无头浏览器，不调用模型。
