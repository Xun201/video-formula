# -*- coding: utf-8 -*-
"""讲稿流水线 v0.2：填六格题目 + 信息点 → 按公式解出分镜表 + 提示词 + 双闸自检。

时长不预设：信息点有几个就多长（每点 4 秒 + 固定段 17 秒），像写作文可长可短，
但每段必须写够、写细——「写够校验」不过关直接打回。

用法：
    python formula.py                 # 交互式，逐格提问
    python formula.py --json 题目.json  # 脚本化喂题（字段见 docs/用法.md）
    python formula.py --ollama        # 可选：用本机 ollama 润色字幕（实验性）

纯标准库实现；不调任何付费 API。
"""
import argparse
import io
import json
import os
import re
import sys
import time
import urllib.request

__version__ = "0.0.2"
VERSION = __version__
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from rules.checks import check_storyboard, check_richness  # noqa: E402

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
OLLAMA_MODEL = "deepseek-r1:1.5b"
OLLAMA_TIMEOUT = 60
HOOK_S = 6      # 钩子固定段
TITLE_S = 3     # 标题卡固定段
RECALL_S = 5    # 回扣固定段
BOARD_S = 3     # 落板固定段
POINT_S = 4     # 每个信息点 2~4 秒，取 4
FIXED_S = HOOK_S + TITLE_S + RECALL_S + BOARD_S  # 17 秒


def styles_search_dirs():
    """样式查找顺序：环境变量 > 同级 styles_full（本机全量配方，不入库）> 仓库 styles（示例）。"""
    dirs = []
    env = os.environ.get("VIDEO_FORMULA_STYLES", "").strip()
    if env:
        dirs.append(env)
    dirs.append(os.path.join(os.path.dirname(HERE), "styles_full"))
    dirs.append(os.path.join(HERE, "styles"))
    return [d for d in dirs if os.path.isdir(d)]


def load_style(style_id):
    for d in styles_search_dirs():
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if fn.startswith(style_id + "_") and fn.lower().endswith(".json"):
                return json.load(io.open(os.path.join(d, fn), encoding="utf-8-sig")), os.path.join(d, fn)
    return None, None


# ---------------------------------------------------------------- 输入


def ask(q, hint, default=""):
    tail = ("（候选：%s）" % hint) if hint else ""
    val = _read_line("%s%s%s：> " % (q, tail, ("[回车=%s]" % default) if default else ""))
    return val or default


# ---------------------------------------------------------------- 引导式提问


GUIDE = {
    "产品名": {"good": "禁话题", "bad": "一个基于AI技术的智能工具箱",
               "why": "坏在又长又像说明书标题——超 6 个字就得起简称"},
    "一句话": {"good": "一个不看你聊天的 AI 小工具", "bad": "赋能全场景智能化生态",
               "why": "坏在全是空话词（赋能/生态/一站式）——说清「它是什么」"},
    "痛点": {"good": "想跟 AI 说件事，打了一半又删掉", "bad": "隐私焦虑",
             "why": "坏在是概念不是动作——要一个镜头拍得出来的具体场景"},
    "亮点": {"good": "本地运行，不装扩展，不改 AI 软件", "bad": "行业领先的最强方案",
             "why": "坏在吹嘘词（最/第一/领先）——要一句不吹的实话"},
    "反差": {"good": "以为它要读你的对话，其实不读", "bad": "功能强大",
             "why": "坏在没有反差——格式是「用户以为…其实…」（可空）"},
    "英文名": {"good": "BAN TOPIC", "bad": "一个关于隐私保护的翻译",
               "why": "坏在是句子——标题卡英文副标要拉丁字母短语"},
    "副标": {"good": "一个不看你聊天的 AI 小工具", "bad": "打造极致体验",
             "why": "坏在空话——写清「它解决什么」"},
    "落板定位": {"good": "本地运行 · 不装扩展", "bad": "颠覆行业",
                "why": "坏在喊口号——可选；留空则落板只放产品名"},
}


def _read_line(prompt):
    try:
        return input(prompt).strip()
    except EOFError:
        raise SystemExit("\n[中止] 输入流结束了——交互模式需要逐项输入；脚本化喂题请用 --json 文件。")


def ask_guided(key, prompt, validator, default=""):
    """引导式提问：先看好例子/坏例子/坏在哪；答不合格当场指出，直到合格。"""
    g = GUIDE.get(key)
    if g:
        print("【%s】怎么答：" % key)
        print("  ✓ 好例子：%s" % g["good"])
        print("  ✗ 坏例子：%s —— %s" % (g["bad"], g["why"]))
    while True:
        val = _read_line("%s：> " % prompt) or default
        err = validator(val)
        if err:
            print("  ✗ 不合格：%s\n    改法：%s" % (err, g["why"] if g else "照好例子重答"))
            continue
        return val


def reject_empty(v):
    return "不能为空" if not v else None


def reject_empty6(v):
    if not v:
        return "不能为空"
    return None if 6 <= len(v) <= 15 else "字数 %d，要 6~15 个字" % len(v)


def collect_points_interactive():
    print("【信息点】每个点必须三样齐：画面 + 一句字幕 + 数字/事实")
    print("  ✓ 好例子：画面「输入框里手动敲前提」字幕「每次都得手打一遍」数字「手打 6 次」")
    print("  ✗ 坏例子：只写「讲下功能」——没有画面、没有数字，拍不了")
    n = int(ask("要讲几个信息点？", "至少 3 个；3 点约 30 秒、5 点约 37 秒、8 点约 49 秒", "3"))
    while n < 3:
        n = int(ask("  至少 3 个，再多想一个：现在几个？", "3~8", "3"))
    points = []
    for i in range(1, n + 1):
        print("　—— 信息点 %d/%d ——" % (i, n))
        scene = ask_guided("point_scene", "　　画面是什么（镜头拍得出来的具体画面）",
                           lambda v: None if len(v) >= 8 else "太笼统（至少 8 个字），要拍得出来的具体画面")
        line = ask_guided("point_line", "　　一句话怎么说（字幕，6~15 字）",
                          reject_empty6)
        fact = ask_guided("point_fact", "　　数字/事实（没有数字就给一个事实）",
                          reject_empty)
        points.append({"scene": scene, "line": line, "fact": fact})
    return points


def _v_oneline(v):
    for w in ("赋能", "生态", "一站式"):
        if w in v:
            return "空话词「%s」——说清「它是什么」" % w
    return reject_empty(v)


def _v_pain(v):
    for w in ("焦虑", "需求", "体验", "意识", "观念", "情绪", "压力"):
        if v.endswith(w):
            return "概念词「%s」结尾——必须是动作或场景" % w
    return reject_empty(v)


def _v_highlight(v):
    for w in ("最", "第一", "领先"):
        if w in v:
            return "吹嘘词「%s」——要一句不吹的实话" % w
    return reject_empty(v)


def collect_interactive():
    six = {}
    six["产品名"] = ask_guided("产品名", "① 产品名", reject_empty)
    if len(six["产品名"]) > 6:
        six["产品名"] = ask_guided("产品名", "　　超 6 个字，请给简称", reject_empty, six["产品名"])
    six["一句话"] = ask_guided("一句话", "② 一句话：它是什么", _v_oneline)
    six["痛点"] = ask_guided("痛点", "③ 痛点：用户现在的具体麻烦", _v_pain)
    six["数字"] = ask("④ 数字：前后对比（可空）", "按出片顺序，例：手打 6 次 / 30 秒 → 点 1 次 / 3 秒 / 联网 0 次")
    six["亮点"] = ask_guided("亮点", "⑤ 亮点：一句不吹的实话", _v_highlight)
    six["反差"] = ask_guided("反差", "⑥ 反差点：用户以为 vs 其实（可空）",
                            lambda v: None)  # 可空
    six["英文名"] = ask_guided("英文名", "标题卡英文副标", reject_empty)
    six["副标"] = ask_guided("副标", "标题卡一句副标（说明它解决什么）", reject_empty, six["一句话"])
    six["落板定位"] = ask_guided("落板定位", "落板要不要带一句定位（可空，回车=只放产品名）",
                                lambda v: None)
    six["points"] = collect_points_interactive()
    quiz = {}
    if not six["数字"].strip():
        quiz["教怎么用"] = ask("　④为空：它是教人怎么用的吗？(y/n)", "y/n", "y").lower().startswith("y")
        if not quiz["教怎么用"]:
            quiz["历史来历"] = ask("　　它有明确来历/年份吗？(y/n)", "y/n", "n").lower().startswith("y")
            quiz["一天多场景"] = ask("　　是一天里的多个场景吗？(y/n)", "y/n", "n").lower().startswith("y")
            quiz["抽象概念"] = ask("　　是讲一个抽象概念吗？(y/n)", "y/n", "n").lower().startswith("y")
            quiz["强烈对比"] = ask("　　有强烈的「有它/没它」对比吗？(y/n)", "y/n", "n").lower().startswith("y")
    six["quiz"] = quiz
    return six


def load_json_topic(path):
    return json.load(io.open(path, encoding="utf-8-sig"))


def validate(six):
    """公式第一步：六格 + 信息点合法性。不合格直接报错退出。"""
    errs = []
    for k in ("产品名", "一句话", "痛点", "亮点"):
        if not str(six.get(k, "")).strip():
            errs.append("缺必填格：%s" % k)
    pts = six.get("points") or []
    if len(pts) < 3:
        errs.append("信息点只有 %d 个：至少 3 个（再多想一个，写够才有得拍）" % len(pts))
    if len(pts) > 8:
        errs.append("信息点 %d 个：超过 8 个观众记不住，请砍到 3~8 个" % len(pts))
    if errs:
        raise SystemExit("[打回] " + "；".join(errs))
    for w in ("赋能", "生态", "一站式"):
        if w in six["一句话"]:
            raise SystemExit("[打回] 一句话出现「%s」，请重写（公式判定：空话词）" % w)
    concept_words = ("焦虑", "需求", "体验", "意识", "观念", "情绪", "痛点", "压力")
    for w in concept_words:
        if six["痛点"].strip().endswith(w):
            raise SystemExit("[打回] 痛点以概念词「%s」结尾，必须是动作或场景（例：打了一半又删掉）" % w)
    for w in ("最", "第一", "领先"):
        if w in six["亮点"]:
            raise SystemExit("[打回] 亮点出现「%s」，请删掉重写（公式判定：吹嘘词）" % w)


# ---------------------------------------------------------------- 第二步：推进方式


def pick_mode(six):
    nums = parse_numbers(six.get("数字", ""))
    if nums:
        return "S1", "数字驱动", "有前后对比数字 → 数字驱动（S1）"
    quiz = six.get("quiz") or {}
    if quiz.get("教怎么用"):
        return "S3", "步骤序号", "④为空 + 是教怎么用 → 步骤序号（S3）"
    if quiz.get("历史来历"):
        return "S2", "历史叙事", "有明确来历/年份 → 历史叙事（S2）"
    if quiz.get("一天多场景"):
        return "S4", "时间戳", "一天里的多个场景 → 时间戳（S4）"
    if quiz.get("抽象概念"):
        return "S5", "视觉演化", "抽象概念 → 视觉演化（S5）"
    if quiz.get("强烈对比"):
        return "S7", "决策分屏", "有它/没它对比强烈 → 决策分屏（S7）"
    return "S3", "步骤序号", "④为空 → 公式规定改走步骤序号型（S3）"


# ---------------------------------------------------------------- 第三步：数字序列


def parse_numbers(raw):
    raw = str(raw or "").strip()
    if not raw:
        return []
    parts = re.split(r"[/、;；\n]|→", raw)
    nums = []
    for seg in parts:
        seg = seg.strip()
        if not seg:
            continue
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(%|毫秒|秒|分钟|次|个|MB|GB|元|人|天|小时|步)?", seg)
        if not m:
            continue
        label = seg[: m.start()].strip()
        nums.append({"label": label, "value": float(m.group(1)), "unit": m.group(2) or ""})
    return nums


def arrange_numbers(nums):
    if len(nums) < 3:
        raise SystemExit("[打回] 数字只有 %d 个：数字驱动需要 3~5 个数字点，请补足或改走步骤型（④留空）" % len(nums))
    if len(nums) > 5:
        raise SystemExit("[打回] 数字有 %d 个：超过 5 个观众记不住，请砍到 3~5 个" % len(nums))
    vals = [n["value"] for n in nums]
    if vals[0] > vals[-1]:
        direction, strongest = "递减（越来越省）", (vals[-1] == 0)
    elif vals[0] < vals[-1]:
        direction, strongest = "递增（越来越多）", (vals[-1] == max(vals))
    else:
        raise SystemExit("[打回] 数字序列首尾相等，方向不单调：请按一路变小或一路变大重排（公式第三步）")
    notes = []
    if not strongest:
        notes.append("最后一个数字不是极值（递减应落在 0 / 递增应落在最大值），建议把最强的放最后")
    return direction, strongest, notes


# ---------------------------------------------------------------- 第四步：字幕（可选润色）


def ollama_subtitles(six, beats):
    payload = {
        "model": OLLAMA_MODEL,
        "prompt": (
            "你是短视频字幕编辑。给下面分镜的每一拍写一句字幕，硬性要求："
            "每句必须在6到15个汉字之间（少于6个也算不合格）、口语、不用形容词堆叠、最后一句不许是行动号召。"
            "只输出JSON数组，形如 [{\"id\":\"b1\",\"subtitle\":\"…\"},…]，不要解释。"
            "分镜：" + json.dumps(
                [{"id": b["id"], "kind": b["kind"], "scene": b["scene"]} for b in beats],
                ensure_ascii=False)
            + "。背景：产品=%s；一句话=%s；痛点=%s；亮点=%s；反差=%s。"
              % (six["产品名"], six["一句话"], six["痛点"], six["亮点"], six.get("反差", ""))
        ),
        "stream": False,
        "think": False,
        "options": {"temperature": 0.4, "num_predict": 1200},
    }
    try:
        req = urllib.request.Request(OLLAMA_URL, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=OLLAMA_TIMEOUT) as r:
            data = json.load(r)
        text = re.sub(r"<think>.*?</think>", "", data.get("response", ""), flags=re.S)
        m = re.search(r"\[.*\]", text, re.S)
        if not m:
            return None
        arr = json.loads(m.group(0))
        out = {}
        for it in arr:
            if isinstance(it, dict) and "id" in it and "subtitle" in it:
                out[it["id"]] = str(it["subtitle"]).strip()
        return out or None
    except Exception:
        return None


def fill_subtitles(six, beats, use_ollama=False):
    gen = {}
    source = "用户题面/模板填空"
    if use_ollama:
        gen = ollama_subtitles(six, beats) or {}
        source = "ollama(%s)（实验性：小模型可能回声式输出，逐句人工核）" % OLLAMA_MODEL
    for b in beats:
        if (b.get("subtitle") or "").strip():
            b["subtitle_src"] = "用户题面" if b.get("from_user") else "固定"
            continue
        sub = gen.get(b["id"])
        if sub:
            b["subtitle"] = sub
            b["subtitle_src"] = source
            continue
        sub = template_line(six, b)
        b["subtitle"] = sub
        b["subtitle_src"] = "模板"
    return source


def template_line(six, b):
    k = b["kind"]
    if k == "hook1":
        t = six["痛点"]
    elif k == "hook2":
        t = "先别划走，看完这段"
    elif k == "title":
        t = six["产品名"]
    elif k == "point":
        p = b["point"]
        t = p.get("line") or p.get("scene") or p.get("fact") or ""
        if not p.get("line"):
            b["manual_note"] = "该信息点没给字幕，模板用画面文字顶替，需人工润色"
    elif k == "recall":
        fancha = six.get("反差", "").strip()
        t = fancha if fancha and len(fancha) <= 15 else "回到开头，这次能说完"
    elif k == "endboard":
        t = six["产品名"]
    else:
        t = b["scene"]
    t = t.strip()
    if len(t) > 15:
        b["manual_note"] = "模板截断，需人工润色"
        t = t[:14] + "…"
    return t


# ---------------------------------------------------------------- 分镜骨架（时长按信息点走）


def duration_band(total_s):
    if total_s < 45:
        return "轻量档（3 个信息点的参考区间 30~45 秒）"
    if total_s <= 90:
        return "主流档（4~5 个信息点的参考区间 45~90 秒）"
    return "完整档（6~8 个信息点的参考区间 90~180 秒）"


def build_storyboard(six, style_id, mode_name, nums, num_notes):
    beats = []
    pain = six["痛点"]

    def beat(id, start, end, kind, scene, subtitle=None, highlight="", intra=""):
        beats.append({"id": id, "start": start, "end": end, "kind": kind, "scene": scene,
                      "subtitle": subtitle, "highlight": highlight, "intra": intra,
                      "scene_change": False, "manual_note": "", "subtitle_src": "",
                      "from_user": False, "point": None})

    pts = six["points"]
    beat("b1", 0, 4, "hook1", "开场动作：" + pain, None,
         highlight="痛点词", intra="动作重复/停顿（具体可拍，不许只写「痛点」二字）")
    beat("b2", 4, 6, "hook2", "同一画面继续", None, intra="悬念文字浮现")
    beat("b3", 6, 9, "title",
         "标题卡：中文主标「%s」＋英文副标「%s」＋一句副标「%s」" % (six["产品名"], six.get("英文名", ""), six.get("副标", "")),
         six["产品名"], intra="中英双语淡入")
    t = HOOK_S + TITLE_S
    for i, p in enumerate(pts):
        scene = p.get("scene") or ""
        sub = p.get("line") or None
        b = {"id": "p%d" % (i + 1), "start": t, "end": t + POINT_S, "kind": "point",
             "scene": "信息点%d画面：%s" % (i + 1, scene), "subtitle": sub,
             "highlight": "强调色标重点" if i == len(pts) - 1 else "", 
             "intra": "信息点元素递变（不切镜头）", "scene_change": False,
             "manual_note": "", "subtitle_src": "", "from_user": bool(sub),
             "point": {"scene": scene, "line": p.get("line", ""), "fact": p.get("fact", "")}}
        beats.append(b)
        t += POINT_S
    recall_start = t
    beat("b4", recall_start, recall_start + RECALL_S, "recall",
         "回到开头那个画面（%s），这次变成：%s" % (pain, six.get("反差", "") or "顺畅说完"),
         None, highlight="红色只标一处", intra="同画面文字替换")
    beats[-1]["scene_change"] = True  # 全片唯一场景变化：回扣开头
    beat("b5", recall_start + RECALL_S, recall_start + RECALL_S + BOARD_S,
         "endboard", "落板：产品名「%s」" % six["产品名"], six["产品名"])

    return {
        "version": VERSION, "mode": mode_name, "style_id": style_id,
        "duration_s": beats[-1]["end"], "band": duration_band(beats[-1]["end"]),
        "beats": beats, "numbers": nums, "number_direction_notes": num_notes,
        "six": {k: six.get(k, "") for k in ("产品名", "一句话", "痛点", "数字", "亮点", "反差", "英文名", "副标")},
    }


# ---------------------------------------------------------------- 输出


def write_outputs(out_dir, six, story, style, style_path, gen_source):
    os.makedirs(out_dir, exist_ok=True)
    lines = ["# 分镜表 · %s（%s / %s / %d 秒，%s）" % (
        six["产品名"], story["mode"], style["name"], story["duration_s"], story["band"]),
        "", "| 时间 | 画面 | 字幕 | 说明 |", "|---|---|---|---|"]
    for b in story["beats"]:
        notes = []
        if b.get("intra"):
            notes.append(b["intra"])
        if b.get("highlight"):
            notes.append("强调：" + b["highlight"])
        if b.get("point"):
            notes.append("信息点：画面/字幕/事实 = %s / %s / %s" % (
                b["point"]["scene"] or "缺", b["point"]["line"] or "缺", b["point"]["fact"] or "缺"))
        if b.get("subtitle_src"):
            notes.append("字幕来源：" + b["subtitle_src"])
        if b.get("manual_note"):
            notes.append("⚠ " + b["manual_note"])
        if b.get("scene_change"):
            notes.append("全片唯一场景变化（回扣）")
        lines.append("| %d~%ds | %s | %s | %s |" % (b["start"], b["end"], b["scene"], b["subtitle"], "；".join(notes)))
    if story["numbers"]:
        seq = " → ".join("%g%s" % (n["value"], n["unit"]) for n in story["numbers"])
        lines += ["", "数字序列：%s（%s）" % (seq, story.get("direction", ""))]
        for note in story["number_direction_notes"]:
            lines.append("- 注意：%s" % note)
    lines += ["", "时长口径：按信息点数走（每点 %d 秒＋固定段 %d 秒），本次 %d 个信息点 → %d 秒。" % (
        POINT_S, FIXED_S, len(six["points"]), story["duration_s"])]
    lines.append("生成时间：%s ｜ 字幕引擎：%s ｜ 风格文件：%s" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), gen_source, os.path.relpath(style_path, HERE)))
    io.open(os.path.join(out_dir, "分镜表.md"), "w", encoding="utf-8").write("\n".join(lines))

    tpl = style.get("prompt_template", "")
    rep = {"【产品名】": six["产品名"], "【痛点动作】": six["痛点"], "【一个跟产品痛点直接相关的动作】": six["痛点"],
           "【用户现在的笨办法】": six["痛点"], "【相关物件】": six["痛点"],
           "【早上第一个动作】": six["痛点"], "【用户现在怎么做这件事】": six["痛点"],
           "【一个抽象概念】": six["一句话"], "【一个大家默认的规矩】": six["一句话"],
           "【一个反直觉的道理】": six.get("反差", "") or six["一句话"],
           "【主题】": six["一句话"], "【亮点】": six["亮点"], "【英文名】": six.get("英文名", "") or "【英文名】"}
    for k, v in rep.items():
        tpl = tpl.replace(k, v)
    if story["numbers"]:
        seq = " → ".join("%g%s" % (n["value"], n["unit"]) for n in story["numbers"])
        tpl = tpl.replace("【数字序列】", seq)
    points_txt = "\n".join("- %s（字幕：%s；事实：%s）" % (
        p["scene"], p["line"] or "（待写）", p["fact"] or "（无）") for p in six["points"])
    tpl += "\n\n信息点清单（每个信息点一个画面，逐点拍）：\n" + points_txt
    io.open(os.path.join(out_dir, "提示词.txt"), "w", encoding="utf-8").write(tpl.strip() + "\n")

    results = check_storyboard(story, style)
    rich = check_richness(story, style)
    cl = ["# 自检 · %s" % six["产品名"], "",
          "> 两道闸：十条铁律（不过就打回）＋ 写够校验（写不够就是没得拍）。", ""]
    ok1 = sum(1 for r in results if r["ok"])
    cl.append("## 闸一：十条铁律（%d/10）" % ok1)
    for r in results:
        cl.append("- %s %s：%s" % ("✓" if r["ok"] else "✗", r["rule"], r["detail"]))
    ok2 = sum(1 for r in rich if r["ok"])
    cl += ["", "## 闸二：写够校验（%d/%d）——给别人能照着拍吗？" % (ok2, len(rich))]
    for r in rich:
        cl.append("- %s %s：%s" % ("✓" if r["ok"] else "✗", r["rule"], r["detail"]))
    cl += ["", "**铁律 %d/10，写够 %d/%d。任一 ✗ 都要改完重跑。**" % (ok1, ok2, len(rich))]
    io.open(os.path.join(out_dir, "check.md"), "w", encoding="utf-8").write("\n".join(cl))
    return results, rich


def main():
    ap = argparse.ArgumentParser(description="讲稿流水线 v0.2")
    ap.add_argument("--json", help="题目 JSON 文件（含六格 + points 信息点，可带 quiz）")
    ap.add_argument("--outdir", default=None, help="输出根目录（默认 out/）")
    ap.add_argument("--ollama", action="store_true",
                    help="用本机 ollama 润色字幕（实验性；默认模板填空）")
    args = ap.parse_args()

    six = load_json_topic(args.json) if args.json else collect_interactive()
    validate(six)
    style_id, mode_name, mode_note = pick_mode(six)
    style, style_path = load_style(style_id)
    if not style:
        raise SystemExit("[错误] 找不到风格 %s（找过：%s）" % (style_id, "、".join(styles_search_dirs())))
    print("[第二步] %s" % mode_note)

    nums = parse_numbers(six.get("数字", ""))
    num_notes = []
    if nums:
        direction, strongest, num_notes = arrange_numbers(nums)
        print("[第三步] 数字 %d 个，%s%s" % (len(nums), direction, "，末位=0 最彻底" if strongest else ""))
    else:
        print("[第三步] 无数字，跳过（步骤型）")

    story = build_storyboard(six, style_id, mode_name, nums, num_notes)
    story["direction"] = "递减" if (nums and nums[0]["value"] > nums[-1]["value"]) else ("递增" if nums else "")
    gen_source = fill_subtitles(six, story["beats"], use_ollama=args.ollama)
    print("[第四步] 时长 %d 秒（%d 个信息点 × %d 秒 + 固定段 %d 秒；%s）" % (
        story["duration_s"], len(six["points"]), POINT_S, FIXED_S, story["band"]))
    print("[字幕] 引擎：%s" % gen_source)
    print("[第五步] 视觉：%s（%s）" % (style["name"], os.path.relpath(style_path, HERE)))

    out_root = args.outdir or os.path.join(HERE, "out")
    out_dir = os.path.join(out_root, "%s_%s" % (re.sub(r'[\\/:*?"<>| ]', "", six["产品名"]) or "题目",
                                                time.strftime("%Y%m%d_%H%M%S")))
    results, rich = write_outputs(out_dir, six, story, style, style_path, gen_source)
    print("[第六步] 铁律 %d/10 ｜ 写够 %d/%d" % (
        sum(1 for r in results if r["ok"]), sum(1 for r in rich if r["ok"]), len(rich)))
    for r in results + rich:
        if not r["ok"]:
            print("  ✗ %s：%s" % (r["rule"], r["detail"]))
    print("输出目录：%s" % out_dir)


if __name__ == "__main__":
    main()
