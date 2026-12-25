// Input comes exclusively from MiniSkydive's animation scheduler.
export function makeDriver(engine) {
  let previous = {};
  let button;
  return function apply(pose) {
    if (pose.version !== 1) return;
    if (pose.state !== previous.state) {
      engine.setThinkingMode(pose.state === "thinking");
      if (pose.state === "done") engine.triggerHappyDemo(2.8);
      if (pose.state === "error") engine.triggerCrossDemo();
      if (pose.state === "waiting" || pose.state === "listening") engine.triggerCuriousDemo(3);
    }
    for (const [side, vk] of [["left_key", 70], ["right_key", 74]]) {
      if (pose[side] && !previous[side]) engine.onKeyDown(vk, false, false, true);
      if (!pose[side] && previous[side]) engine.onKeyUp(vk);
    }
    if (pose.on_mouse) engine.onGlobalMouseMove((pose.mouse_x + 1) / 2, (pose.mouse_y + 1) / 2);
    if (pose.gaze || previous.gaze) {
      const [x, y] = pose.gaze ?? [0, 0];
      engine.onWindowCursor((x + 1) / 2, (y + 1) / 2, false);
    }
    const next = pose.mouse_down ? (pose.action === "right_click" ? "right" : "left") : undefined;
    if (next !== button) {
      if (button) engine.onMouseUp(button);
      if (next) engine.onMouseDown(next);
      button = next;
    }
    if (pose.action === "scroll" && previous.action !== "scroll") engine.onMouseWheel(pose.direction);
    previous = pose;
  };
}
