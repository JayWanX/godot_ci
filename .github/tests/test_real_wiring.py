#!/usr/bin/env python3
"""真实资产接线断言（真实资产接线断言）。

既有 23 套件偏「函数级 + 合成夹具」，真实 web-build.yml 与真实
platform-baseline.json 之间的缝没人站——threads 变体曾误用 wasm64
正是这样假绿过去的。本套件直接读真实资产，把「声明面 ↔ 执行面」钉死：

1. web-build.yml 的 matrix.include 必须是 fromJSON(inputs.*) 表达式；
   工作流内不得出现 wasm64 / 内联变体 flags（wasm64 / 内联参数回归点）。
2. build.yml 必须把 platforms-json 的 web.variants 透传为 web-variants-json
   （改基线 variants 即改构建矩阵，）。
3. 真实基线 platforms.web.variants 只含 wasm32，且 godot_context 的
   platforms-json 输出携带同一份 variants（构建/导出两处消费同源）。

每条判据都带一个「注入回归」自验：把资产改回旧缺陷形态，断言本套件的
判定函数必须拒绝——防止护栏本身退化成恒真断言。

用法：python .github/tests/test_real_wiring.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REAL = Path(__file__).resolve().parents[1]          # .github
REPO = REAL.parent                                 # 仓库根
sys.path.insert(0, str(REAL / "scripts"))
from jsonc import read_json  # noqa: E402
import godot_context  # noqa: E402

WEB_WF = REAL / "workflows" / "web-build.yml"
BUILD_WF = REPO / ".github" / "workflows" / "build.yml"
BASELINE = REAL / "contract" / "platform-baseline.json"

CASES = []


def check(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------------------
# 判定函数（纯函数，便于注入回归自验复用）
# ---------------------------------------------------------------------------

def web_matrix_is_from_json(web_text: str) -> bool:
    """web-build.yml 的 matrix.include 是否为 fromJSON(inputs.*) 字符串。"""
    marker = "include: ${{ fromJSON(inputs."
    return marker in web_text


def no_inline_bad_flags(web_text: str) -> bool:
    """工作流内无 wasm64、无内联 arch=/threads= 字面量。"""
    if "wasm64" in web_text:
        return False
    for line in web_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") or ":" not in stripped:
            continue
        value = stripped.split(":", 1)[1]
        if "arch=" in value or "threads=" in value:
            return False
    return True


def baseline_variants_ok(baseline: dict) -> bool:
    """真实基线 web.variants 每项都是 wasm32、无 wasm64。"""
    variants = ((baseline.get("platforms") or {}).get("web") or {}).get("variants") or []
    if not variants:
        return False
    for v in variants:
        if not isinstance(v, dict) or not v.get("variant"):
            return False
        flags = str(v.get("scons_flags") or "")
        if "wasm64" in flags or "arch=wasm32" not in flags:
            return False
    return True


def build_wiring_ok(build_text: str) -> bool:
    """build.yml 的 web-build job 从 platforms-json 透传 web.variants。"""
    expr = "toJSON(fromJSON(needs.resolve.outputs.platforms-json).web.variants)"
    return "web-variants-json:" in build_text and expr in build_text


def arch_wiring_ok(platform: str, wf_text: str) -> bool:
    """平台 build workflow 是否把 arches-json 展开成矩阵 arch，接到 prepare-build 与
    build-pipeline，并在缓存键里带架构维度。"""
    if "arches-json:" not in wf_text or 'default: \'[{"arch":"","runner":""}]\'' not in wf_text:
        return False
    if "arch: ${{ fromJSON(inputs.arches-json) }}" not in wf_text:
        return False
    if "cache-key: ${{ env.CACHE_KEY }}" not in wf_text:
        return False
    # CACHE_KEY 必须含 matrix.arch 维度
    cache_lines = [ln for ln in wf_text.splitlines() if "CACHE_KEY:" in ln]
    if not cache_lines or "matrix.arch" not in cache_lines[0]:
        return False
    # 两处调用（prepare-build + build-pipeline）都要显式传 arch（产物名维度）
    return wf_text.count("arch: ${{ matrix.arch.arch }}") >= 2


def android_no_inline_arch(wf_text: str) -> bool:
    """android-build.yml 不得内联 arch=arm64（走引擎平台默认 / 契约 arch）。"""
    for line in wf_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith("description:"):
            continue
        if "arch=" in stripped and "arch: ${{ matrix.arch.arch }}" not in stripped:
            return False
    return True


def build_passes_arch(platform: str, build_text: str) -> bool:
    """build.yml 的平台 job 从 resolve 输出透传 arches-json，且带空值兜底
    （resolve 输出为空时退化单元素空架构，防 fromJSON('') 炸矩阵）。"""
    needle = (f"arches-json: ${{{{ needs.resolve.outputs.arches-json-{platform} != '' "
              f"&& needs.resolve.outputs.arches-json-{platform} "
              f"|| '[{{\"arch\":\"\",\"runner\":\"\"}}]' }}}}")
    return needle in build_text



# 未显式设置 arch 时 job 名显示的有效目标架构标签：
# linux / windows 跟随宿主架构（不能谎称具体架构），android / ios / visionos 平台默认 arm64。
JOB_NAME_FALLBACK = {
    "linux": "宿主架构",
    "windows": "宿主架构",
    "android": "arm64",
    "ios-visionos": "arm64",
}


def job_name_shows_arch(platform: str, wf_text: str) -> bool:
    """平台 build job 名在 matrix.arch.arch 为空时是否仍显示有效目标架构标签。

    判据：job 名行同时含显式架构分支（matrix.arch.arch != '' && format(' ({0})', ...)）
    与平台对应的空值标签（\' (<标签>)\'）。旧形态 `|| \'\'` 判为不通过。
    """
    label = JOB_NAME_FALLBACK.get(platform)
    if not label:
        return False
    for line in wf_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("name:"):
            continue
        if "matrix.arch.arch" not in stripped:
            continue
        if "format(' ({0})', matrix.arch.arch)" not in stripped:
            return False
        return f"|| ' ({label})'" in stripped
    return False


# ---------------------------------------------------------------------------
# 真实资产断言
# ---------------------------------------------------------------------------

@check("真实 web-build.yml：matrix 由基线渲染，无 wasm64 / 内联 flags（wasm64 / 内联参数回归点）")
def t_web_matrix():
    text = WEB_WF.read_text(encoding="utf-8")
    assert web_matrix_is_from_json(text), "matrix.include 不是 fromJSON(inputs.*) 表达式"
    assert no_inline_bad_flags(text), "web-build.yml 内仍有 wasm64 或内联编译参数"
    assert "wasm32" not in text or "arch=wasm32" not in text, \
        "wasm32 不该内联在工作流里（须来自基线）"


@check("真实 arch 接线：build.yml 透传、平台 workflow 接 arch、android 无内联 arch=")
def t_arch_wiring():
    build_text = BUILD_WF.read_text(encoding="utf-8")
    for plat in ("linux", "windows", "android", "ios", "visionos"):
        assert build_passes_arch(plat, build_text), f"build.yml 未透传 {plat}.arch"
    # resolve job outputs 白名单必须转发 arches-json-*：漏转发时平台 job 引用空串、
    # fromJSON 期炸、reusable workflow 实例化失败且不留 check run（run 11 实况）。
    for plat in ("linux", "windows", "android", "ios", "visionos"):
        needle = f"arches-json-{plat}: ${{{{ steps.resolve.outputs.arches-json-{plat} }}}}"
        assert needle in build_text, f"build.yml resolve job 未转发 arches-json-{plat}"
    # composite action 必须声明 arches-json-* 输出：漏声明则 steps.resolve.outputs.*
    # 恒空（run 10-12 job 凭空消失的根因），build.yml 兜底也救不了空串 fromJSON。
    action_text = (REAL / "actions" / "resolve-build" / "action.yml").read_text(encoding="utf-8")
    for plat in ("linux", "windows", "android", "ios", "visionos"):
        assert f"arches-json-{plat}:" in action_text, \
            f"resolve-build action.yml 未声明 arches-json-{plat} 输出"
    for plat in ("linux", "windows", "android"):
        wf = (REAL / "workflows" / f"{plat}-build.yml").read_text(encoding="utf-8")
        assert arch_wiring_ok(plat, wf), f"{plat}-build.yml arch 接线不全"
    ios_wf = (REAL / "workflows" / "ios-visionos-build.yml").read_text(encoding="utf-8")
    assert arch_wiring_ok("ios-visionos", ios_wf), "ios-visionos-build.yml arch 接线不全"
    android_wf = (REAL / "workflows" / "android-build.yml").read_text(encoding="utf-8")
    assert android_no_inline_arch(android_wf), "android-build.yml 仍内联 arch=arm64"
    # 未接入的平台不传 arch（macOS 用 matrix.arch、Web 用 variants）
    for plat in ("macos", "web"):
        assert not build_passes_arch(plat, build_text), f"build.yml 不该给 {plat} 传 arch"


@check("真实 job 名：未设 arch 时仍显示有效目标架构（宿主架构 / arm64）")
def t_job_name_shows_arch():
    for plat in ("linux", "windows", "android"):
        wf = (REAL / "workflows" / f"{plat}-build.yml").read_text(encoding="utf-8")
        assert job_name_shows_arch(plat, wf), f"{plat}-build.yml job 名未显示有效架构"
    ios_wf = (REAL / "workflows" / "ios-visionos-build.yml").read_text(encoding="utf-8")
    assert job_name_shows_arch("ios-visionos", ios_wf), "ios-visionos job 名未显示有效架构"
    # macos / web 用各自的 matrix 维度，不走 arches-json
    assert "matrix.arch }}" in (REAL / "workflows" / "macos-build.yml").read_text(encoding="utf-8")
    assert "matrix.variant }}" in (REAL / "workflows" / "web-build.yml").read_text(encoding="utf-8")


@check("注入回归：job 名去掉空值架构标签（改回 || ''）被拒")
def t_injection_job_name():
    linux_wf = (REAL / "workflows" / "linux-build.yml").read_text(encoding="utf-8")
    stripped = linux_wf.replace("|| ' (宿主架构)'", "|| ''")
    assert not job_name_shows_arch("linux", stripped), "改回 || '' 后仍判显示架构（恒真断言）"
    android_wf = (REAL / "workflows" / "android-build.yml").read_text(encoding="utf-8")
    wrong = android_wf.replace("|| ' (arm64)'", "|| ' (宿主架构)'")
    assert not job_name_shows_arch("android", wrong), "android 写成宿主架构后仍判合法"


@check("注入回归：android 内联 arch=arm64 / 删掉 arch 透传被拒")
def t_injection_arch_wiring():
    build_text = BUILD_WF.read_text(encoding="utf-8")
    lines = [ln for ln in build_text.splitlines() if "arches-json-linux" not in ln]
    assert not build_passes_arch("linux", "\n".join(lines)), "删掉透传后仍判已接线"
    android_wf = (REAL / "workflows" / "android-build.yml").read_text(encoding="utf-8")
    injected = android_wf.replace("scons-flags: ${{ inputs.scons-flags }}",
                                  "scons-flags: ${{ inputs.scons-flags }} arch=arm64")
    assert not android_no_inline_arch(injected), "注入内联 arch= 后仍判合法"
    linux_wf = (REAL / "workflows" / "linux-build.yml").read_text(encoding="utf-8")
    stripped = linux_wf.replace("arch: ${{ matrix.arch.arch }}", "arch: \"\"")
    assert not arch_wiring_ok("linux", stripped), "改回空 arch 后仍判已接线"


@check("真实 build.yml：web 变体经 platforms-json 透传（基线唯一源）")
def t_build_wiring():
    text = BUILD_WF.read_text(encoding="utf-8")
    assert build_wiring_ok(text), "web-variants-json 未从 platforms-json.web.variants 透传"


@check("真实基线 + godot_context：platforms-json 携带同一份 web.variants")
def t_variants_single_source():
    """resolve_platforms 是纯函数（无网络）：它产出的 platforms_cfg 正是
    resolve_outputs 写进 platforms-json 的那一份，构建矩阵与导出 pattern 都读它。
    """
    baseline = read_json(str(BASELINE), "platform-baseline.json")
    assert baseline_variants_ok(baseline), "真实基线 web.variants 含非 wasm32 或为空"
    platforms_cfg = godot_context.resolve_platforms({}, baseline)
    real_variants = baseline["platforms"]["web"]["variants"]
    assert platforms_cfg["web"]["variants"] == real_variants, \
        "platforms-json 的 web.variants 与基线不一致（构建/导出将各读一份）"
    # 契约覆写 variants 也必须进同一份（改契约即改构建矩阵）
    overridden = godot_context.resolve_platforms(
        {"platforms": {"web": {"variants": [
            {"variant": "threads", "scons_flags": "threads=yes arch=wasm32"}]}}},
        baseline)
    assert overridden["web"]["variants"] == [
        {"variant": "threads", "scons_flags": "threads=yes arch=wasm32"}], overridden


# ---------------------------------------------------------------------------
# 注入回归自验：把资产改回旧缺陷形态，判定函数必须拒绝
# ---------------------------------------------------------------------------

@check("注入回归：matrix 内联 bogus_flag / wasm64 被拒（内联编译参数阳性样本）")
def t_injection_matrix():
    text = WEB_WF.read_text(encoding="utf-8")
    # 旧缺陷形态：内联 matrix + wasm64
    injected = text.replace(
        "include: ${{ fromJSON(inputs.web-variants-json) }}",
        "include:\n"
        "          - variant: threads\n"
        "            scons-flags: threads=yes arch=wasm64\n"
        "          - variant: nothreads\n"
        "            scons-flags: threads=no arch=wasm32")
    assert not web_matrix_is_from_json(injected), "注入后仍判为 fromJSON（恒真断言）"
    assert not no_inline_bad_flags(injected), "注入 wasm64 后仍判为合法（恒真断言）"


@check("注入回归：基线 threads 变体改回 wasm64 被拒（wasm64 回归）")
def t_injection_baseline():
    baseline = read_json(str(BASELINE), "platform-baseline.json")
    assert baseline_variants_ok(baseline)
    injected = json.loads(json.dumps(baseline))
    injected["platforms"]["web"]["variants"][0]["scons_flags"] = "threads=yes arch=wasm64"
    assert not baseline_variants_ok(injected), "基线改回 wasm64 后仍判合法（恒真断言）"


@check("注入回归：build.yml 删掉 variants 透传被拒（矩阵接线落点）")
def t_injection_wiring():
    text = BUILD_WF.read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if "web-variants-json:" not in ln]
    assert not build_wiring_ok("\n".join(lines)), "删掉透传后仍判已接线（恒真断言）"


@check("静态校验对真实资产注入 bogus_flag 报 EXIT!=0（静态校验端到端）")
def t_static_check_end_to_end():
    """复制真实 .github 到临时工程，注入内联 matrix，跑 check_ci_assets.py。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    with tempfile.TemporaryDirectory() as td:
        gh = Path(td) / ".github"
        shutil.copytree(REAL, gh, ignore=shutil.ignore_patterns("__pycache__"))
        wf = gh / "workflows" / "web-build.yml"
        text = wf.read_text(encoding="utf-8").replace(
            "include: ${{ fromJSON(inputs.web-variants-json) }}",
            "include:\n"
            "          - variant: threads\n"
            "            scons-flags: threads=yes arch=wasm32 bogus_flag=1")
        wf.write_text(text, encoding="utf-8")
        proc = subprocess.run([sys.executable, str(gh / "scripts" / "check_ci_assets.py")],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env)
        assert proc.returncode != 0, \
            f"注入 bogus_flag 后静态校验仍通过（假绿）：{proc.stdout[-600:]}"
        assert "fromJSON" in proc.stdout or "bogus_flag" in proc.stdout, proc.stdout[-600:]


def editor_archive_single_source(baseline: dict, toolchain_props: dict,
                                 template_text: str) -> bool:
    """编辑器档案是否只有 platforms.editor_archive 一个来源（纯判定，便于注入自验）。

    三条：下载矩阵 == 按档案去重的结果；契约 toolchain 键集不含 editor_platform；
    模板契约不教人写该键。
    """
    platforms_cfg = godot_context.resolve_platforms({}, baseline)
    matrix = godot_context._unique_archives(platforms_cfg)
    expected = list(dict.fromkeys(cfg["editor_archive"]
                                  for cfg in platforms_cfg.values()))
    if [m["platform"] for m in matrix] != expected:
        return False
    if "editor_platform" in toolchain_props:
        return False
    return "editor_platform" not in template_text


@check("真实基线与契约：编辑器档案唯一来源是 platforms.editor_archive")
def t_editor_archive_single_source():
    """编辑器下载矩阵只由 platforms.<平台>.editor_archive 推导。

    契约 toolchain 段曾教人加 editor_platform 键（实际零消费：照做静默不生效）。
    这里把「唯一来源」钉死，并确认改 platforms.editor_archive 仍直接改矩阵。
    """
    baseline = read_json(str(BASELINE), "platform-baseline.json")
    schema = godot_context.load_schema(
        str(REAL / "contract" / "contract.schema.json"))
    toolchain_props = schema["properties"]["build"]["properties"]["toolchain"]["properties"]
    template_text = (REAL / "templates" / "ci-contract.json").read_text(encoding="utf-8")
    assert editor_archive_single_source(baseline, toolchain_props, template_text), \
        "编辑器档案存在第二个来源（或模板仍在教 editor_platform）"
    # 改契约 platforms.editor_archive 即改矩阵（唯一入口仍生效）
    overridden = godot_context.resolve_platforms(
        {"platforms": {"web": {"editor_archive": "win64.exe"}}}, baseline)
    assert {"key": "web", "platform": "win64.exe"} in godot_context._unique_archives(
        overridden), "契约覆写 editor_archive 未进入下载矩阵"


@check("注入回归：写回 editor_platform 后唯一来源判定必须为假（防恒真断言）")
def t_injection_editor_platform():
    baseline = read_json(str(BASELINE), "platform-baseline.json")
    schema = godot_context.load_schema(
        str(REAL / "contract" / "contract.schema.json"))
    props = schema["properties"]["build"]["properties"]["toolchain"]["properties"]
    template_text = (REAL / "templates" / "ci-contract.json").read_text(encoding="utf-8")
    assert editor_archive_single_source(baseline, props, template_text)
    injected_props = {**props, "editor_platform": {"type": "object"}}
    assert not editor_archive_single_source(baseline, injected_props, template_text), \
        "schema 写回 editor_platform 后仍判唯一来源（恒真断言）"
    injected_template = template_text + '\n"editor_platform": {"linux": "linux.x86_64"}\n'
    assert not editor_archive_single_source(baseline, props, injected_template), \
        "模板写回 editor_platform 后仍判唯一来源（恒真断言）"


EXPORT_PLATFORM_WF = REAL / "workflows" / "export-platform.yml"


def jdk_before_android_sdk(text: str) -> bool:
    """export-platform.yml 里 setup-java 必须排在 setup-android 之前，且带 java-version。

    **真实故障**：runner 预装 JDK 11，而 `sdkmanager` 硬检查 17+。只调 setup-android
    时它在 `sdkmanager --licenses` 阶段报 "requires JDK 17 or later" 并退出 1，
    整个 Android 导出在「安装 Android SDK 与 JDK」这一步就失败——而步骤名里的「与 JDK」
    正是没做到的那一半。
    """
    java_at = text.find("actions/setup-java@")
    android_at = text.find("android-actions/setup-android@")
    if java_at < 0 or android_at < 0:
        return False
    if java_at > android_at:
        return False
    # 装了 JDK 但没给版本号，setup-java 会取自己的默认值，仍可能与基线漂移
    java_block = text[java_at:android_at]
    return "java-version:" in java_block


@check("Android 导出：JDK 必须先于 Android SDK 安装且带版本")
def t_jdk_before_android_sdk():
    text = EXPORT_PLATFORM_WF.read_text(encoding="utf-8")
    assert jdk_before_android_sdk(text), "export-platform.yml 的 JDK / SDK 顺序或版本缺失"
    # 注入回归：把 setup-java 删掉必须被判红（防恒真）
    broken = text.replace("actions/setup-java@", "actions/noop@")
    assert not jdk_before_android_sdk(broken), "删掉 setup-java 后仍判通过（恒真断言）"
    # 注入回归：把 JDK 挪到 SDK 之后必须被判红
    idx_java = text.find("      - name: 安装 JDK")
    idx_sdk = text.find("      - name: 安装 Android SDK")
    assert idx_java >= 0 and idx_sdk > idx_java, "两步骤顺序与预期不符，注入回归需更新"
    swapped = text[:idx_java] + text[idx_sdk:] + text[idx_java:idx_sdk]
    assert not jdk_before_android_sdk(swapped), "顺序颠倒后仍判通过（恒真断言）"


@check("Android 导出：java-version 取自工具链而非写死")
def t_java_version_from_toolchain():
    export_text = (REAL / "workflows" / "export.yml").read_text(encoding="utf-8")
    assert "toolchain-json).java" in export_text, "export.yml 未从 toolchain-json 取 java 版本"
    # 注入回归：换成写死字面量必须被判红
    injected = export_text.replace(
        "${{ fromJSON(needs.resolve.outputs.toolchain-json).java }}", '"17"')
    assert "toolchain-json).java" not in injected, "注入未生效"
    assert "toolchain-json).java" not in injected


EXPORT_WF = REAL / "workflows" / "export.yml"
EXPORT_PLATFORM_WF = REAL / "workflows" / "export-platform.yml"
RESOLVE_EXPORT_ACTION = REAL / "actions" / "resolve-export" / "action.yml"
RESOLVE_EXPORT = REAL / "actions" / "resolve-export" / "scripts" / "resolve_export.py"

# 快照模板这条链路要穿过四层，任何一层漏声明都会让下游拿到空串而**静默**回退现编：
#   1. resolve_export.py 写进 GITHUB_OUTPUT 的键
#   2. resolve-export/action.yml 的 outputs（composite action 是白名单）
#   3. export.yml 里 resolve job 的 outputs（job 也是白名单）
#   4. export.yml 传给 export-platform 的取值表达式
# **实测踩过两次**：先漏第 3 层，修好后仍现编——因为第 2 层也漏了。只验一层不够。
TEMPLATE_CHAIN_KEYS = ([f"templates-source-{p}" for p in godot_context.PLATFORMS]
                       + ["templates-source", "templates-snapshot-repo",
                          "templates-snapshot-tag"])


def template_chain_breaks():
    """返回四段链路里断掉的 (层, 键)；空列表表示处处成立。"""
    script = RESOLVE_EXPORT.read_text(encoding="utf-8")
    action = RESOLVE_EXPORT_ACTION.read_text(encoding="utf-8")
    wf = EXPORT_WF.read_text(encoding="utf-8")
    breaks = []
    for key in TEMPLATE_CHAIN_KEYS:
        # 逐平台键在脚本里是循环内 f-string 生成的
        per_platform = key.startswith("templates-source-")
        emitted = (('f"templates-source-{p}"' in script) if per_platform
                   else (f'("{key}"' in script))
        if not emitted:
            breaks.append(("脚本输出", key))
        if f"\n  {key}:\n" not in action:
            breaks.append(("action outputs", key))
        if f"\n      {key}: ${{{{ steps.resolve.outputs.{key} }}}}" not in wf:
            breaks.append(("job outputs", key))
    if "format('templates-source-{0}', matrix.platform)" not in wf:
        breaks.append(("消费点", "export.yml 未按平台取值"))
    if "templates-source" not in EXPORT_PLATFORM_WF.read_text(encoding="utf-8"):
        breaks.append(("消费点", "export-platform.yml 无 templates-source 输入"))
    return breaks


@check("快照模板链路：脚本→action→job→消费点 四层处处声明")
def t_template_chain_complete():
    breaks = template_chain_breaks()
    assert not breaks, f"断链（下游会静默回退现编）：{breaks}"
    # 注入回归：action 层与 job 层各删一条，都必须被判红（防恒真）
    for layer, path, needle in [
        ("action outputs", RESOLVE_EXPORT_ACTION, "\n  templates-source-linux:\n"),
        ("job outputs", EXPORT_WF,
         "\n      templates-source-linux: ${{ steps.resolve.outputs.templates-source-linux }}"),
    ]:
        raw = path.read_bytes()
        original = raw.decode("utf-8")
        assert needle in original, f"{layer} 注入锚点不存在，回归自验需更新：{needle!r}"
        try:
            # 按字节写回，不经文本模式：Windows 上 write_text 默认把 \n 转成 \r\n，
            # 恢复时同样如此，于是这轮自验会把仓库文件的行尾永久改成 CRLF
            # （.gitattributes 要求 eol=lf），工作区凭空出现一个仅行尾差异的改动。
            path.write_bytes(original.replace(needle, "", 1).encode("utf-8"))
            assert template_chain_breaks(), f"删掉 {layer} 的一条声明后仍判通过（恒真断言）"
        finally:
            path.write_bytes(raw)


@check("导出链：快照探测读对了 token 环境变量")
def t_snapshot_probe_reads_input_repo_token():
    """直接驱动探测函数，按**返回值**判断它认的是哪个变量名。

    **为什么不查源码字符串**：早先的写法是 `"INPUT_REPO_TOKEN" in text` 再加一次
    字符串替换式注入，结果被同一文件里那句错误提示文案（也含这个变量名）骗过——
    替换只改掉了代码、文案里的名字仍在，注入回归恒真、用例在 CI 上才红。
    判据必须是行为：给这个变量、函数就找得到 token；不给，它就如实报「没有 token」。
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("resolve_export_under_test", RESOLVE_EXPORT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def probe_with(env_updates: dict) -> str:
        """清掉两个候选变量后按给定组合调用，返回失败原因（成功则为空串）。"""
        keep = {k: os.environ[k] for k in ("INPUT_REPO_TOKEN", "GH_TOKEN") if k in os.environ}
        try:
            for key in ("INPUT_REPO_TOKEN", "GH_TOKEN"):
                os.environ.pop(key, None)
            os.environ.update(env_updates)
            # 目标仓库不存在 → 无论 token 真假都读不到；本用例只验「它是否认为有 token」。
            assets, reason = module._release_asset_names("no-such/repo-xyz", "no-such-tag")
            assert assets is None, "不存在的仓库竟然读到了附件"
            return reason
        finally:
            for key in ("INPUT_REPO_TOKEN", "GH_TOKEN"):
                os.environ.pop(key, None)
            os.environ.update(keep)

    reason = probe_with({})
    assert "没有可用的 token" in reason, f"无 token 时应如实报缺 token，实得：{reason!r}"

    # 只给 INPUT_REPO_TOKEN（action 实际注入的那个）就必须越过 token 检查，
    # 走到 gh 调用或网络失败——那才证明它认的是这个变量名。
    reason = probe_with({"INPUT_REPO_TOKEN": "dummy-token-for-probe"})
    assert "没有可用的 token" not in reason, \
        f"给了 INPUT_REPO_TOKEN 却仍报缺 token：{reason!r}（读错了变量名）"

    # 反向：只给 GH_TOKEN 也应被认（兼容直接跑脚本的场景）
    reason = probe_with({"GH_TOKEN": "dummy-token-for-probe"})
    assert "没有可用的 token" not in reason, f"给了 GH_TOKEN 却仍报缺 token：{reason!r}"


def main() -> int:
    failed = []
    for name, fn in CASES:
        try:
            fn()
            print(f"[ok] {name}")
        except Exception as e:  # noqa: BLE001 - 自测捕获任意异常
            failed.append((name, e))
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")
    print(f"\n{len(CASES) - len(failed)}/{len(CASES)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
