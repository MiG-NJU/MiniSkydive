"""Windows reasoning policy. Zero is the runtime's unlimited step sentinel."""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Mode:
    tokens: int
    burst: int
    limit: int
    effort: str
    planning: str
    correction: str
    recall: str


MODES = {
    "speed": Mode(16384, 16, 10, "off", "off", "basic", "off"),
    "standard": Mode(65536, 12, 50, "low", "auto", "standard", "auto"),
    "deep": Mode(131072, 6, 150, "high", "on", "enhanced", "on"),
    "autonomous": Mode(262144, 8, 0, "high", "on", "standard", "on"),
}


class TaskPolicy:
    def __init__(self, key, goal, complex_task):
        self.key = key
        self.mode = mode = MODES[key]
        self.burst = mode.burst
        self.effort = mode.effort
        self.steps = self.clean = self.failures = 0
        self.plan = mode.planning == "on" or (mode.planning == "auto" and complex_task)
        self.recall = mode.recall == "on" or (mode.recall == "auto" and (
            complex_task or bool(re.search(
                r"上次|之前|刚才|继续|接着|偏好|习惯|常用|默认|记得|以前|我的|往常|照旧|平时|usual|previous|continue", goal, re.I))))
        self.archive = mode.recall != "off" and bool(re.search(
            r"历史记录|回放|之前的截图|查看历史|recall history", goal, re.I))

    def observe(self, failed, repeated, stale):
        trouble = failed or repeated or stale
        self.clean = 0 if trouble else self.clean + 1
        self.failures = self.failures + 1 if trouble else 0
        if self.key == "autonomous":
            if trouble:
                self.burst = max(2, self.burst // 2)
                self.effort = "high"
            elif self.clean % 4 == 0:
                self.burst = min(24, self.burst + 2)
                self.effort = "low"
        return trouble and (not stale or failed or repeated or self.mode.correction == "enhanced")

    def correction_note(self):
        if not self.failures:
            return ""
        return {
            "basic": "Check the last action result before retrying.",
            "standard": "Check the latest screen and target. Change approach if blocked. Never repeat side effects.",
            "enhanced": ("Verify the active window, target and outcome against fresh evidence. Identify the failed "
                         "assumption, revise milestones and choose a different strategy. Pause if unverifiable."),
        }[self.mode.correction]
