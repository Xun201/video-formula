# -*- coding: utf-8 -*-
"""讲稿流水线 v1：填六格题目 → 按公式解出 55 秒分镜表 + 提示词 + 铁律自检。

用法：
    python formula.py                 # 交互式，逐格提问
    python formula.py --json 题目.json  # 脚本化喂题（字段见 docs/用法.md）

纯标准库实现；字幕润色若检测到本机 ollama(deepseek-r1:1.5b) 则调用，否则模板填空。
"""
import argparse
import io
import json
import os
import re
import sys
import time
import urllib.request

VERSION = "0.1.0"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from rules.checks import check_storyboard  # noqa: E402

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
OLLAMA_MODEL = "deepseek-r1:1.5b"
OLLAMA_TIMEOUT = 60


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
                data = json.load(io.open(os.path.join(d, fn), encoding="utf-8-sig"))
                return data, os.path.join(d, fn)
    return None, None


# ---------------------------------------------------------------- 输入


def ask(q, hint, default=""):
    tail = ("（候选：%s）" % hint) if hint else ""
    val = input("%s%s%s：> " % (q, tail, ("[回车=%s]" % default) if default else "")).strip()
    return val or default


def collect_interactive():
    six = {}
    six["产品名"] = ask("① 产品名", "一句话能读出来；超 6 个字建议起简称")
    if len(six["产品名"]) > 6:
        six["产品名"] = ask("　　超 6 个字，请给简称", "两到四个字", six["产品名"])
    six["一句话"] = ask("② 一句话：它是什么", "不许出现 赋能/生态/一站式")
    six["痛点"] = ask("③ 痛点：用户现在的具体麻烦", "必须是动作或场景，例：打了一半又删掉")
    six["数字"] = ask("④ 数字：前后对比（可空）", "按出片顺序，例：手打 6 次 / 30 秒 → 点 1 次 / 3 秒 / 联网 0 次")
    six["亮点"] = ask("⑤ 亮点：一句不吹的实话", "不许出现 最/第一/领先")
    six["反差"] = ask("⑥ 反差点（可空）", "用户以为 vs 其实")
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
    """公式第一步：六格合法性。不合格直接报错退出。"""
    errs = []
    for k in ("产品名", "一句话", "痛点", "亮点"):
        if not str(six.get(k, "")).strip():
            errs.append("缺必填格：%s" % k)
    if errs:
        raise SystemExit("[打回] " + "；".join(errs))
    bad_words = ("赋能", "生态", "一站式")
    for w in bad_words:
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
    """按公式判定顺序，命中即停。返回 (style_id, mode_name, note)。"""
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
    """排数字序列：3~5 个；方向按首尾趋势判定（递减=越来越省 / 递增=越来越多）；
    递减时最后一个数字是 0 视为「最彻底」，递增时最后一个最大视为「最强」。"""
    if len(nums) < 3:
        raise SystemExit("[打回] 数字只有 %d 个：数字驱动需要 3~5 个数字点，请补足或改走步骤型（④留空）" % len(nums))
    if len(nums) > 5:
        raise SystemExit("[打回] 数字有 %d 个：超过 5 个观众记不住，请砍到 3~5 个" % len(nums))
    vals = [n["value"] for n in nums]
    if vals[0] > vals[-1]:
        direction = "递减（越来越省）"
        strongest = (vals[-1] == 0)
    elif vals[0] < vals[-1]:
        direction = "递增（越来越多）"
        strongest = (vals[-1] == max(vals))
    else:
        raise SystemExit("[打回] 数字序列首尾相等，方向不单调：请按一路变小或一路变大重排（公式第三步）")
    notes = []
    if not strongest:
        notes.append("最后一个数字不是极值（递减应落在 0 / 递增应落在最大值），建议把最强的放最后")
    return direction, strongest, notes


# ---------------------------------------------------------------- 第四步：字幕


def ollama_subtitles(six, beats):
    """调本机 ollama 给每拍润字幕；失败返回 None（调用方降级模板）。"""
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
        text = data.get("response", "")
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)  # 思考型模型先剥思考段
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


def fill_subtitles(six, beats, mode_name, use_ollama=False):
    gen = {}
    source = "模板填空"
    if use_ollama:
        gen = ollama_subtitles(six, beats) or {}
        source = "ollama(%s)（实验性：小模型可能回声式输出，逐句人工核）" % OLLAMA_MODEL
    for b in beats:
        if (b.get("subtitle") or "").strip():
            continue  # 标题卡/落板等固定字幕保留
        sub = gen.get(b["id"])
        b["subtitle"] = sub if sub else template_line(six, b)
        b["subtitle_src"] = source if sub else "模板"
    return source


def template_line(six, b):
    k = b["kind"]
    if k == "hook1":
        t = six["痛点"]
    elif k == "hook2":
        t = "先别划走，看完这段"
    elif k == "title":
        t = six["产品名"]
    elif k == "push_num":
        n = b["num"]
        t = ("%s%g%s" % (n["label"], n["value"], n["unit"])).strip() or ("%g%s" % (n["value"], n["unit"]))
    elif k == "push_step":
        t = {"01": six["一句话"], "02": "它这样解决：" + six["痛点"][:10],
             "03": "跟着走一遍就会用", "04": six["亮点"]}.get(b["step"], b["scene"])
    elif k == "merge":
        t = "四步合起来就一件事"
    elif k == "recall":
        t = six.get("反差", "") if len(six.get("反差", "")) <= 15 else "回到开头，这次能说完"
    elif k == "endboard":
        t = six["产品名"]
    else:
        t = b["scene"]
    t = t.strip()
    if len(t) > 15:
        b["manual_note"] = "模板截断，需人工润色"
        t = t[:14] + "…"
    return t


# ---------------------------------------------------------------- 分镜骨架（55 秒）


def build_storyboard(six, style_id, mode_name, nums, num_notes):
    beats = []
    p = six["痛点"]
    def beat(id, start, end, kind, scene, subtitle=None, highlight="", intra="", step=""):
        beats.append({"id": id, "start": start, "end": end, "kind": kind, "scene": scene,
                      "subtitle": subtitle, "highlight": highlight, "intra": intra,
                      "step": step, "scene_change": False, "manual_note": "", "subtitle_src": ""})

    beat("b1", 0, 4, "hook1", "开场动作：" + p, None, highlight="痛点词", intra="动作重复/停顿")
    beat("b2", 4, 6, "hook2", "同一画面继续", None, intra="文字浮现")
    beat("b3", 6, 9, "title", "标题卡：%s ＋【英文名】" % six["产品名"], six["产品名"], intra="中英双语淡入")
    if style_id == "S1":
        span0, span1 = 9, 47
        n = len(nums)
        d = max(2.0, min(8.0, (span1 - span0) / n))
        t = span0
        for i, num in enumerate(nums):
            end = span1 if i == n - 1 else round(t + d)
            beat("n%d" % (i + 1), t, end, "push_num",
                 "数字画面：%s%g%s" % (num["label"], num["value"], num["unit"]),
                 None, highlight="强调色标重点" if i == n - 1 else "",
                 intra="数字/计数器递变（元素演化，不切镜头）")
            beats[-1]["num"] = num
            t = end
    else:
        segs = [("01", "先说它在做什么：" + six["一句话"]),
                ("02", "关键操作演示（界面/截图，不放抽象图形）"),
                ("03", "跟着走一遍，看效果"),
                ("04", "亮点：" + six["亮点"])]
        t = 9
        d = 8
        for i, (step, scene) in enumerate(segs):
            beat("s%d" % (i + 1), t, t + d, "push_step", scene, None,
                 intra="步骤序号 01/02/03/04 翻页", step=step)
            t += d
        beat("m1", 41, 47, "merge", "四步合成一屏，一眼看到全貌", None, intra="四卡同屏收拢")
    beat("b4", 47, 52, "recall", "回到开场那个画面：" + p, None,
         highlight="红色只标一处", intra="同画面文字替换", )
    beats[-1]["scene_change"] = True  # 全片唯一一次场景变化：回扣开头
    beat("b5", 52, 55, "endboard", "落板：只放产品名", six["产品名"])
    return {
        "version": VERSION, "mode": mode_name, "style_id": style_id,
        "duration_s": 55, "beats": beats, "numbers": nums,
        "number_direction_notes": num_notes,
        "six": {k: six[k] for k in ("产品名", "一句话", "痛点", "数字", "亮点", "反差")},
    }


# ---------------------------------------------------------------- 输出


def write_outputs(out_dir, six, story, style, style_path, gen_source):
    os.makedirs(out_dir, exist_ok=True)
    lines = ["# 分镜表 · %s（%s / %s / %d 秒）" % (six["产品名"], story["mode"], style["name"], story["duration_s"]),
             "",
             "| 时间 | 画面 | 字幕 | 说明 |", "|---|---|---|---|"]
    for b in story["beats"]:
        notes = []
        if b.get("intra"):
            notes.append(b["intra"])
        if b.get("highlight"):
            notes.append("强调：" + b["highlight"])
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
    if not story["numbers"]:
        lines += ["", "④为空：按公式改走步骤序号型，第三步跳过。"]
    lines += ["", "生成时间：%s ｜ 字幕引擎：%s ｜ 风格文件：%s" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), gen_source, os.path.relpath(style_path, HERE))]
    io.open(os.path.join(out_dir, "分镜表.md"), "w", encoding="utf-8").write("\n".join(lines))

    tpl = style.get("prompt_template", "")
    rep = {"【产品名】": six["产品名"], "【痛点动作】": six["痛点"], "【一个跟产品痛点直接相关的动作】": six["痛点"],
           "【用户现在的笨办法】": six["痛点"], "【相关物件】": six["痛点"],
           "【早上第一个动作】": six["痛点"], "【用户现在怎么做这件事】": six["痛点"],
           "【一个抽象概念】": six["一句话"], "【一个大家默认的规矩】": six["一句话"],
           "【一个反直觉的道理】": six.get("反差", "") or six["一句话"],
           "【主题】": six["一句话"], "【亮点】": six["亮点"], "【英文名】": "【英文名】"}
    for k, v in rep.items():
        tpl = tpl.replace(k, v)
    if story["numbers"]:
        seq = " → ".join("%g%s" % (n["value"], n["unit"]) for n in story["numbers"])
        tpl = tpl.replace("【数字序列】", seq)
    io.open(os.path.join(out_dir, "提示词.txt"), "w", encoding="utf-8").write(tpl.strip() + "\n")

    results = check_storyboard(story, style)
    cl = ["# 铁律自检 · %s" % six["产品名"], "",
          "> 公式只保证及格，不保证好看；✗ 的条目改完重跑。", ""]
    ok_cnt = 0
    for r in results:
        mark = "✓" if r["ok"] else "✗"
        ok_cnt += 1 if r["ok"] else 0
        cl.append("- %s %s：%s" % (mark, r["rule"], r["detail"]))
    cl += ["", "**通过 %d / 10。**" % ok_cnt]
    io.open(os.path.join(out_dir, "check.md"), "w", encoding="utf-8").write("\n".join(cl))
    return results


def main():
    ap = argparse.ArgumentParser(description="讲稿流水线 v1")
    ap.add_argument("--json", help="题目 JSON 文件（含六格，可带 quiz）")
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
    gen_source = fill_subtitles(six, story["beats"], mode_name, use_ollama=args.ollama)
    print("[第四步] 字幕引擎：%s" % gen_source)
    print("[第五步] 视觉：%s（%s）" % (style["name"], os.path.relpath(style_path, HERE)))

    out_root = args.outdir or os.path.join(HERE, "out")
    out_dir = os.path.join(out_root, "%s_%s" % (re.sub(r'[\\/:*?"<>| ]', "", six["产品名"]) or "题目",
                                                time.strftime("%Y%m%d_%H%M%S")))
    results = write_outputs(out_dir, six, story, style, style_path, gen_source)
    print("[第六步] 铁律：%d/10 通过" % sum(1 for r in results if r["ok"]))
    for r in results:
        if not r["ok"]:
            print("  ✗ %s：%s" % (r["rule"], r["detail"]))
    print("输出目录：%s" % out_dir)


if __name__ == "__main__":
    main()
