"""Operate on plain text only. Clipboard contents never become the MCP response."""
import csv
import io
import json
import re
import tkinter as tk
from tkinter import messagebox

from . import InputError


def transform(text, mode):
    mode = mode.strip().lower() or "整理"
    if mode in ("整理", "去空行"):
        return "\n".join(s.strip() for s in text.splitlines() if s.strip())
    if mode == "去重":
        return "\n".join(dict.fromkeys(transform(text, "整理").splitlines()))
    if mode in ("合并", "合并为一行"):
        return " ".join(text.split())
    if mode == "大写":
        return text.upper()
    if mode == "小写":
        return text.lower()
    if mode in ("json", "格式化json", "格式化 json", "压缩json", "压缩 json"):
        def unique_keys(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise InputError("JSON 中含有重复键，已保留原文。")
            return obj

        try:
            obj = json.loads(text, object_pairs_hook=unique_keys)
            return json.dumps(obj, ensure_ascii=False, allow_nan=False, **(
                {"separators": (",", ":")} if mode.startswith("压缩") else {"indent": 2}))
        except (ValueError, RecursionError):
            raise InputError("剪贴板中的 JSON 格式无效，已保留原文。") from None
    if mode in ("markdown", "表格", "csv转markdown", "csv 转 markdown"):
        delimiter = "\t" if "\t" in text else ","
        rows = [row for row in csv.reader(io.StringIO(text), delimiter=delimiter) if row]
        if not rows or len(rows[0]) < 2 or any(len(r) != len(rows[0]) for r in rows):
            raise InputError("请复制列数一致的 CSV 或 Excel 表格，并保留表头。")
        def escape(s):
            return re.sub(r"\r?\n", "<br>", s.strip().replace("|", "\\|"))
        rows.insert(1, ["---"] * len(rows[0]))
        return "\n".join("| " + " | ".join(map(escape, row)) + " |" for row in rows)
    raise InputError("支持整理、去重、合并、大写、小写、格式化 JSON、压缩 JSON 和 Markdown 表格。")


def clipboard(query):
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        try:
            original = root.clipboard_get()
        except tk.TclError:
            raise InputError("剪贴板中没有可读取的文字。") from None
        if len(original) > 500000:
            raise InputError("请将文本缩短到 50 万字符以内。")
        result = transform(original, query)
        if not result or result == original:
            return "无需修改，已保留原文。"
        if not messagebox.askyesno("剪贴板助手",
                f"{query or '整理'} · {len(original)} → {len(result)} 字符\n"
                "将替换为纯文本，原有富文本、图片等格式会丢失。确定继续吗？", parent=root, default="no"):
            return "已取消，剪贴板未修改。"
        if root.clipboard_get() != original:
            return "剪贴板在确认时已改变，未覆盖新内容。"
        root.clipboard_clear()
        try:
            root.clipboard_append(result)
            root.update()
        except tk.TclError:
            root.clipboard_clear()
            root.clipboard_append(original)
            raise
        return f"已写回剪贴板，共 {len(result)} 个字符。"
    finally:
        root.destroy()
