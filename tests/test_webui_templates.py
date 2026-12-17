"""前端模板的静态守卫：模板里调用的每个名字，script 里必须存在。

为什么要这条测试（真实故障，2026-11-22）：删 CosyVoice 克隆时，`SceneClips.vue` 的模板
改成了调用 `refCount(g)` / `lineCount(g)`，而那两个函数的替换**没匹配上** —— 结果模板
调用一个不存在的函数，Vue 在渲染时抛错，整个「场景视频」页**什么都不画**。
用户看到的就是"任务里场景视频单元是空的"，而产物、接口、数据全都是好的。

这类故障有三个特征让静态检查值得做：
- 构建不会报错（模板表达式是运行时求值的）；
- 接口 200、盘上产物齐全，后端任何监控都看不出问题；
- 症状出现在**另一个页面**上，人第一反应会去查数据而不是查前端。

不需要 JS 测试框架：一次正则扫描 + 一份内置名白名单，就能把这一类挡在提交前。
"""

from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web/src/components"

# 模板里允许出现、但不需要在 <script setup> 里定义的名字
_ALLOWED = {
    # 模板内置与 Vue 运行时
    "$emit",
    "$props",
    "$attrs",
    "$event",
    "$refs",
    "$slots",
    # CSS 函数（写在 :style / style 绑定里）
    "calc",
    "min",
    "max",
    "var",
    "translateX",
    "translateY",
    "rotate",
    "scale",
    # 全局对象与其方法（方法在成员调用语境下出现）
    "Math",
    "Number",
    "Object",
    "Array",
    "String",
    "Boolean",
    "JSON",
    "Date",
    "parseInt",
    "parseFloat",
    "isNaN",
    "window",
    "document",
    "console",
    "filter",
    "map",
    "join",
    "split",
    "includes",
    "toFixed",
    "slice",
    "replace",
    "keys",
    "values",
    "entries",
    "some",
    "every",
    "find",
    "findIndex",
    "push",
    "sort",
    "trim",
    "isArray",
    "pop",
    "ceil",
    "round",
    "floor",
    "abs",
    "min",
    "max",
    "test",
    "exec",
    "padStart",
    "toLowerCase",
    "toUpperCase",
    "concat",
    "reduce",
    # JS 关键字/语法片段（正则会把它们当成调用）
    "if",
    "else",
    "for",
    "while",
    "switch",
    "catch",
    "return",
    "typeof",
    "new",
}


def _scan(path: Path) -> list[str]:
    src = path.read_text(encoding="utf-8")
    if "<template>" not in src:
        return []
    script, tmpl = src.split("</script>")[0], src[src.index("<template>") :]
    defined = set(re.findall(r"(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)", script))
    # import { a, b } 与 import x
    for grp in re.findall(r"import\s*\{([^}]*)\}", script):
        defined |= {x.strip().split(" as ")[-1] for x in grp.split(",") if x.strip()}
    for one in re.findall(r"import\s+([A-Za-z_$][\w$]*)\s+from", script):
        defined.add(one)
    # defineProps 的对象键在 <script setup> 里直接是模板变量；连嵌套的 type:/default:
    # 一起收进来（宁可多算"已定义"，也不要误报）
    if "defineProps" in script:
        body = script[script.index("defineProps") :]
        defined |= set(re.findall(r"^\s+([A-Za-z_$][\w$]*)\s*:", body, re.M))
    called = set(re.findall(r"([A-Za-z_$][\w$]*)\s*\(", tmpl))
    # api.xxx() 里的 xxx 是属性不是裸标识符：把 "api." 后面的名字排除掉
    return sorted(c for c in called - defined if c not in _ALLOWED)


def _defined_names(path: Path) -> set[str]:
    src = path.read_text(encoding="utf-8")
    script = src.split("</script>")[0]
    names = set(re.findall(r"(?:function|const|let|var)\s+([A-Za-z_$][\w$]*)", script))
    if "defineProps" in script:
        names |= set(re.findall(r"^\s+([A-Za-z_$][\w$]*)\s*:", script, re.M))
    return names


def test_running_note_bindings_exist():
    """「正在进行【X】任务」这一行用的名字必须真的存在。

    上面那条只查**函数调用**：漏一个函数模板会抛错、整页空白，看得见。而
    `v-if="running"` 里 `running` 若不存在**不报错**，整个分支永远不画 —— 页面看着
    完全正常，只是少了这行解释，用户仍然不知道按钮为什么是灰的。这类"静默不渲染"
    比空白页更难发现，所以对新加的每个绑定定向钉住（不做通用的根标识符扫描：
    试过，`@keyup.enter` / `v-for="v in xs"` 这类修饰符会大量误报，只能靠白名单糊，
    而糊出来的守卫正是本项目一直在删的那种"看起来在工作"的死码）。
    """
    f = WEB / "StepBar.vue"
    tmpl = f.read_text(encoding="utf-8")
    tmpl = tmpl[tmpl.index("<template>") :]
    used = [n for n in ("running", "sinceText") if n in tmpl]
    assert used == ["running", "sinceText"], "这行的写法变了，请同步本测试要盯的名字"
    missing = [n for n in used if n not in _defined_names(f)]
    assert not missing, f"StepBar.vue 模板用了但 <script setup> 里没有：{missing}"


def test_templates_only_call_defined_functions():
    offenders = {}
    for f in sorted(WEB.glob("*.vue")):
        missing = _scan(f)
        if missing:
            offenders[f.name] = missing
    assert not offenders, (
        "模板调用了一些 <script setup> 里不存在的名字（Vue 会在渲染时抛错，"
        f"整页会因此变空白）：{offenders}"
    )


# 正文超过 20 个汉字的提示（用户 2026-11-23 定的规矩）。真要留长句就加进这里并写清理由：
# 加一条豁免比改一处界面便宜，所以它不会变成"大家都不敢碰的清单"。
_LONG_OK: dict[str, str] = {}


def _visible_text(path: Path) -> str:
    src = path.read_text(encoding="utf-8")
    if "<template>" not in src:
        return ""
    t = src[src.index("<template>") :]
    if "</template>" in t:
        t = t[: t.index("</template>")]
    t = re.sub(r"<!--.*?-->", " ", t, flags=re.S)  # 注释是给下一个改代码的人看的
    t = re.sub(r'(?::?title|alt)="[^"]*"', " ", t)  # 悬停详情是长句的正确去处
    return re.sub(r"<[^>]+>", "\n", t)  # 去标签，只留可见正文


def test_visible_hints_are_short():
    """界面上每一行可见提示 ≤20 个汉字。

    为什么不靠 review：这个项目的提示天然越长越"有道理" —— 每一句都想把后果讲完，
    于是三行折叠说明挂在一个按钮旁边，最后没人看。详情该去 `title` 悬停与降级台账。
    """
    offenders = {}
    for f in sorted(WEB.glob("*.vue")):
        if f.name in _LONG_OK:
            continue
        long_lines = [
            " ".join(line.split())
            for line in _visible_text(f).splitlines()
            if len(re.findall(r"[一-鿿]", line)) > 20
        ]
        if long_lines:
            offenders[f.name] = long_lines
    assert not offenders, f"提示超过 20 字（缩短它，或把详情挪进 title）：{offenders}"
