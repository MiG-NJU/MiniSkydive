"""User-initiated PyPI stdio MCP setup. No shell or model-generated commands."""
import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from . import windows_skills as skills


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    entry: str
    args: tuple = ()

    @property
    def folder(self):
        return skills.home() / "skills" / ("managed-" + self.name)


def requested(text):
    text = text.strip(" 。！!，,")
    custom = re.fullmatch(r"(?:安装|配置|下载)\s*MCP\s+([a-z][a-z0-9-]{1,55})==(\d+(?:\.\d+){1,3})", text, re.I)
    if custom:
        name, version = custom.groups()
        return Package(name.lower(), version, name.lower())
    if not (re.search(r"安装|下载|配置|接入|添加|install", text, re.I)
            and re.search(r"MCP|技能|插件", text, re.I)):
        return None
    if re.search(r"Excel|工作簿|电子表格|表格", text, re.I):
        return Package("excel-mcp-server", "2.5.8", "excel-mcp-server",
                       ("stdio", "--allow-dir", str(skills.home() / "workbooks")))
    return "请指定可用的 MCP 包，例如「安装 Excel MCP」或「安装 MCP 包名==版本号」（同名 stdio 入口）。"


_ENTRY = """import sys
from pathlib import Path
from importlib.metadata import distributions
target = str(Path(__file__).parent / 'packages')
sys.path.insert(0, target)
entry = next(p for dist in distributions(path=[target]) if dist.name.lower().replace('_', '-') == {name!r}
             for p in dist.entry_points if p.group == 'console_scripts' and p.name == {entry!r})
sys.exit(entry.load()())
"""


async def download(pkg, folder):
    uv = Path(__file__).resolve().parents[2] / "runtime" / "uv.exe"
    cmd = ([str(uv), "--no-config", "pip", "install", "--python", sys.executable,
            "--only-binary", ":all:", "--link-mode", "copy"] if uv.is_file() else
           [sys.executable, "-I", "-m", "pip", "--isolated", "install", "--only-binary=:all:"])
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "PATH", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "SYSTEMDRIVE"}}
    proc = await asyncio.create_subprocess_exec(
        *cmd, "--target", str(folder / "packages"), "--index-url", "https://pypi.org/simple",
        f"{pkg.name}=={pkg.version}", cwd=folder, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        if await asyncio.wait_for(proc.wait(), 180):
            raise skills.SkillError("下载失败，请检查 PyPI 网络、版本号和 Python 二进制包支持。")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def install(runtime, pkg):
    plan = runtime.plan
    plan.steps = ["确认安装来源", "下载独立依赖", "验证 MCP 工具", "注册并启用"]
    if pkg.folder.exists():
        raise skills.SkillError("同名技能已存在，请在设置的技能页检查启用状态。不会覆盖本地文件。")
    prompt = (f"从 PyPI 下载、运行并启用 {pkg.name}=={pkg.version} 及其依赖。\n"
              "第三方代码具有当前用户的文件和联网权限。仅确认可信来源。")
    if pkg.args:
        prompt += "\nExcel 工作目录：" + pkg.args[-1]
    if not await plan.confirm(runtime, prompt):
        raise skills.SkillError("未授权安装或已超时，未下载。")
    root = skills.home()
    pkg.folder.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=root, prefix="mcp-stage-"))
    try:
        plan.completed = 1
        await plan.show(runtime, "正在下载 " + pkg.name)
        await download(pkg, stage)
        if pkg.args:
            Path(pkg.args[-1]).mkdir(exist_ok=True)
        (stage / "server.py").write_text(_ENTRY.format(name=pkg.name, entry=pkg.entry), encoding="utf8")
        plan.completed = 2
        await plan.show(runtime, "正在验证 MCP 连接")
        spec = skills.Manifest(version=1, id="managed-mcp", name=pkg.name[:32],
                               description="MCP stdio " + pkg.name, prefixes=["调用" + pkg.name[:40]],
                               command="server.py", args=list(pkg.args), tool="managed_dispatch",
                               arguments={"request": "$input"}, timeout=60)
        async with asyncio.timeout(45):
            tools = await skills._exchange(skills.Skill(stage, spec, "", False), None)
        schemas = {t["name"]: t.get("inputSchema", {}) for t in tools
                   if re.fullmatch(r"[\w.-]{1,100}", t.get("name", ""))}
        encoded = json.dumps(schemas, ensure_ascii=False).encode()
        if not schemas or len(encoded) > 1024*1024:
            raise skills.SkillError("未发现兼容的工具，或工具清单过大。")
        (stage / "tools.json").write_bytes(encoded)
        (stage / "skill.json").write_text(spec.model_dump_json(), encoding="utf8")
        plan.completed = 3
        await plan.show(runtime, "正在注册工具")
        digest = await asyncio.to_thread(skills._digest, stage)
        stage.rename(pkg.folder)
        skills.toggle(skills.Skill(pkg.folder, spec, digest, False))
        plan.completed = 4
        await plan.show(runtime, "已完成")
        return f"已启用 {pkg.name}，发现 {len(schemas)} 个工具。" + (
            f"请把 Excel 文件放到 {pkg.args[-1]}。" if pkg.args else "")
    finally:
        if stage.exists():
            await asyncio.to_thread(shutil.rmtree, stage, ignore_errors=True)
