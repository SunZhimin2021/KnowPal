#!/usr/bin/env python3
"""技能（skills）自测：解析、扫描、按需加载、导入、脚本、删除。

    python scripts/test_skills.py            # 宿主机上（需要能写临时目录）
    docker compose exec -T api python /app/scripts/test_skills.py

用 SKILLS_DIR 指到临时目录，不碰真实技能库。
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import skills  # noqa: E402
from app.config import settings  # noqa: E402

PASS = 0
FAIL = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✓ {label}")
    else:
        FAIL += 1
        print(f"  ✗ {label}" + (f"  —— {detail}" if detail else ""))


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def skill_md(name: str, description: str, body: str = "## 步骤\n1. 做这个\n2. 再做这个") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="skills-test-"))
    store = work / "store"
    store.mkdir()
    original_dir = settings.skills_dir
    object.__setattr__(settings, "skills_dir", store)
    object.__setattr__(settings, "skills_enabled", True)
    object.__setattr__(settings, "skills_allow_exec", False)

    print("\n[1] 解析 SKILL.md")
    good = write(work / "pkg" / "good" / "SKILL.md",
                 "---\nname: My Reading Skill\ndescription: 把文档读薄\nversion: '2.1'\n"
                 "allowed-tools: [search_library, recent_docs]\n---\n\n正文第一步\n")
    parsed = skills.parse_skill_file(good)
    check("名字被规范化成 slug", parsed.name == "my-reading-skill", parsed.name)
    check("说明解析出来", parsed.description == "把文档读薄", parsed.description)
    check("版本号解析出来", parsed.version == "2.1", parsed.version)
    check("allowed-tools 解析成数组",
          parsed.allowed_tools == ["search_library", "recent_docs"], str(parsed.allowed_tools))
    check("正文不带 frontmatter", parsed.body.startswith("正文第一步"), parsed.body[:20])

    no_front = write(work / "pkg2" / "plain-skill" / "SKILL.md", "# 没有头部\n\n直接就是正文\n")
    plain = skills.parse_skill_file(no_front)
    check("没有 frontmatter 时用目录名", plain.name == "plain-skill", plain.name)
    check("说明从正文第一行兜底", plain.description == "没有头部", plain.description)

    empty = write(work / "pkg3" / "empty" / "SKILL.md", "---\nname: empty\ndescription: x\n---\n\n   \n")
    try:
        skills.parse_skill_file(empty)
        check("空正文报错", False, "居然没报错")
    except skills.SkillError as exc:
        check("空正文报错", "没有正文" in str(exc), str(exc))

    broken = write(work / "pkg4" / "broken" / "SKILL.md", "---\nname: [unclosed\n---\n正文\n")
    try:
        skills.parse_skill_file(broken)
        check("坏 YAML 报错", False, "居然没报错")
    except skills.SkillError as exc:
        check("坏 YAML 报错", "YAML" in str(exc), str(exc))

    check("slug 处理大小写和符号", skills.slug("My Skill!!") == "my-skill", skills.slug("My Skill!!"))
    check("slug 空值兜底", skills.slug("") == "skill", skills.slug(""))

    print("\n[2] 扫描目录 / 启停")
    write(store / "alpha" / "SKILL.md", skill_md("alpha", "第一个技能"))
    write(store / "alpha" / "notes.md", "参考资料")
    write(store / "beta" / "SKILL.md", skill_md("beta", "第二个技能"))
    write(store / "author" / "gamma" / "SKILL.md", skill_md("gamma", "套了一层目录"))
    write(store / "no-skill-here" / "readme.txt", "这个目录没有 SKILL.md，应该被忽略")
    skills.registry.reload()
    names = [item.name for item in skills.registry.all()]
    check("扫到 3 个技能", names == ["alpha", "beta", "gamma"], str(names))
    check("没有 SKILL.md 的目录被跳过", "no-skill-here" not in names)

    alpha = skills.registry.get("alpha")
    check("自带文件列表不含 SKILL.md",
          alpha is not None and alpha.files == ["notes.md"], str(alpha.files if alpha else None))

    skills.registry.set_enabled("beta", False)
    check("停用后不在启用列表",
          [item.name for item in skills.registry.enabled()] == ["alpha", "gamma"],
          str([item.name for item in skills.registry.enabled()]))
    check("停用状态写进 .state.json", (store / ".state.json").exists())
    skills.registry.reload()
    check("重新扫描后仍然是停用",
          skills.registry.get("beta") is not None and not skills.registry.get("beta").enabled)
    skills.registry.set_enabled("beta", True)

    lines = skills.prompt_lines(limit=2)
    check("提示词清单只给名字和说明", len(lines) == 2 and set(lines[0]) == {"name", "description"},
          str(lines))

    print("\n[3] 按需加载")
    body = skills.load_body("alpha")
    check("加载正文带说明", "技能 alpha：第一个技能" in body, body[:80])
    check("加载正文带自带文件清单", "notes.md" in body, body[:200])
    check("加载正文带正文本身", "## 步骤" in body)

    try:
        skills.load_body("不存在的技能")
        check("加载不存在的技能报错", False, "居然没报错")
    except skills.SkillError as exc:
        check("加载不存在的技能报错", "alpha" in str(exc), str(exc))

    skills.registry.set_enabled("beta", False)
    try:
        skills.load_body("beta")
        check("停用的技能不能加载", False, "居然加载成功了")
    except skills.SkillError as exc:
        check("停用的技能不能加载", "已停用" in str(exc), str(exc))
    skills.registry.set_enabled("beta", True)

    check("读自带文件", "参考资料" in skills.read_file("alpha", "notes.md"))
    try:
        skills.read_file("alpha", "../beta/SKILL.md")
        check("读文件不许越界", False, "居然读到了")
    except skills.SkillError as exc:
        check("读文件不许越界", "越界" in str(exc), str(exc))
    try:
        skills.read_file("alpha", "nope.md")
        check("读不存在的文件给出清单", False, "居然读到了")
    except skills.SkillError as exc:
        check("读不存在的文件给出清单", "notes.md" in str(exc), str(exc))

    print("\n[4] 导入")
    src = work / "incoming" / "delta"
    write(src / "SKILL.md", skill_md("delta", "导入进来的技能"))
    write(src / "scripts" / "run.py", "print('hi')\n")
    result = skills.import_dir(src)
    check("目录导入成功", len(result["imported"]) == 1 and result["imported"][0]["name"] == "delta",
          str(result))
    check("导入后扫描得到", skills.registry.get("delta") is not None)
    check("文件都拷过来了", (store / "delta" / "scripts" / "run.py").exists())

    write(src / "SKILL.md", skill_md("delta", "改过说明的技能"))
    skills.import_dir(src)
    loaded = skills.registry.get("delta")
    check("同名覆盖导入", loaded is not None and loaded.description == "改过说明的技能",
          loaded.description if loaded else "")

    zpath = work / "two-skills.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("eps/one/SKILL.md", skill_md("eps-one", "zip 里的第一个"))
        zf.writestr("eps/two/SKILL.md", skill_md("eps-two", "zip 里的第二个"))
        zf.writestr("__MACOSX/eps/._SKILL.md", "垃圾")
        zf.writestr("../escape.txt", "穿越")
    zresult = skills.import_zip(zpath)
    got = sorted(item["name"] for item in zresult["imported"])
    check("zip 里多个技能都导入", got == ["eps-one", "eps-two"], str(got))
    check("zip 路径穿越没落地", not (work / "escape.txt").exists() and not (store.parent / "escape.txt").exists())

    empty_dir = work / "nothing"
    empty_dir.mkdir()
    try:
        skills.import_dir(empty_dir)
        check("没有 SKILL.md 时明确报错", False, "居然没报错")
    except skills.SkillError as exc:
        check("没有 SKILL.md 时明确报错", "SKILL.md" in str(exc), str(exc))

    print("\n[5] 自带脚本")
    # 仓库里带了示例技能；容器里 skills 是挂载进来的，两种位置都试
    demo = ROOT / "skills" / "doc-brief"
    if not demo.exists():
        demo = original_dir / "doc-brief"
    check("找得到示例技能 doc-brief", demo.exists(), str(demo))
    if demo.exists():
        shutil.copytree(demo, store / "doc-brief", dirs_exist_ok=True)
        skills.registry.reload()
    try:
        skills.run_script("doc-brief", "scripts/outline.py", ["#0015 测试"])
        check("默认禁止执行脚本", False, "居然跑起来了")
    except skills.SkillError as exc:
        check("默认禁止执行脚本", "SKILLS_ALLOW_EXEC" in str(exc), str(exc))

    object.__setattr__(settings, "skills_allow_exec", True)
    if demo.exists():
        out = skills.run_script("doc-brief", "scripts/outline.py", ["#0015 测试"])
        check("打开开关后能跑脚本", "# 速读笔记：#0015 测试" in out, out[:80])
        try:
            skills.run_script("doc-brief", "../../etc/passwd", [])
            check("脚本不许越界", False, "居然跑了")
        except skills.SkillError as exc:
            check("脚本不许越界", "越界" in str(exc), str(exc))
    object.__setattr__(settings, "skills_allow_exec", False)

    print("\n[6] 删除")
    skills.delete("eps-one")
    check("删除后不在列表", "eps-one" not in [item.name for item in skills.registry.all()])
    check("删除后目录没了", not (store / "eps-one").exists())
    try:
        skills.delete("eps-one")
        check("删不存在的技能报错", False, "居然没报错")
    except skills.SkillError as exc:
        check("删不存在的技能报错", "没有叫" in str(exc), str(exc))

    print("\n[7] 新建与编辑（网页上用的那条路）")
    created = skills.create("weekly-report", "每周五把本周的资料整理成周报")
    check("新建成功", created["name"] == "weekly-report" and (store / "weekly-report" / "SKILL.md").exists(),
          str(created))
    check("新建的骨架能解析", skills.registry.get("weekly-report") is not None)
    check("新建默认带骨架正文",
          "什么时候用" in (store / "weekly-report" / "SKILL.md").read_text(encoding="utf-8"))

    try:
        skills.create("weekly-report", "重名")
        check("重名新建报错", False, "居然建成功了")
    except skills.SkillError as exc:
        check("重名新建报错", "已经有" in str(exc), str(exc))
    try:
        skills.create("no-desc", "   ")
        check("没说明不让建", False, "居然建成功了")
    except skills.SkillError as exc:
        check("没说明不让建", "说明" in str(exc), str(exc))

    new_text = "---\nname: weekly-report\ndescription: 改成周报的说明了\n---\n\n## 步骤\n1. 收集本周文档\n"
    skills.save_body("weekly-report", new_text)
    saved = skills.registry.get("weekly-report")
    check("编辑保存生效", saved is not None and saved.description == "改成周报的说明了",
          saved.description if saved else "")

    bad = "---\nname: [坏掉了\n---\n正文\n"
    before = (store / "weekly-report" / "SKILL.md").read_text(encoding="utf-8")
    try:
        skills.save_body("weekly-report", bad)
        check("坏内容拒绝保存", False, "居然写进去了")
    except skills.SkillError:
        after = (store / "weekly-report" / "SKILL.md").read_text(encoding="utf-8")
        check("坏内容拒绝保存，文件没被改", before == after)

    renamed = skills.save_body(
        "weekly-report",
        "---\nname: weekly-digest\ndescription: 改名之后\n---\n\n## 步骤\n1. 收\n",
    )
    check("改名字连目录一起改", renamed["renamed"] == "weekly-digest", str(renamed))
    check("新名字能查到", skills.registry.get("weekly-digest") is not None)
    check("旧目录没了", not (store / "weekly-report").exists())

    md_text = "---\nname: single-file\ndescription: 单文件导入\n---\n\n## 步骤\n1. x\n"
    res = skills.import_md("weekly-notes.md", md_text)
    check("单文件导入用 frontmatter 的名字",
          res["imported"][0]["name"] == "single-file", str(res))
    res = skills.import_md(
        "meeting-notes.md", "## 步骤\n1. 没有 frontmatter，用文件名\n"
    )
    check("没有 frontmatter 时用文件名",
          res["imported"][0]["name"] == "meeting-notes", str(res))
    try:
        skills.import_md("随便.md", "没有头部也没有英文文件名\n")
        check("中文文件名给明确提示", False, "居然导入了")
    except skills.SkillError as exc:
        check("中文文件名给明确提示", "英文字符" in str(exc) or "frontmatter" in str(exc), str(exc))
    try:
        skills.import_md("SKILL.md", "没有头部的正文\n")
        check("无名单文件报错", False, "居然导入了")
    except skills.SkillError as exc:
        check("无名单文件报错", "name" in str(exc), str(exc))

    shutil.rmtree(work, ignore_errors=True)
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
