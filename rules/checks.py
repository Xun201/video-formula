# -*- coding: utf-8 -*-
"""十条铁律的静态校验。输入分镜数据结构 + 风格规格，逐条给出 ✓/✗ 与理由。

铁律来源：讲稿公式 v1 第六步。此文件只做「能从分镜表静态判定」的部分；
观感类（帧间差异曲线、彩色像素占比）在渲染后的 v2 里做像素级复检。
"""
import re

CALL_ACTION = re.compile(r"快去|下载|关注|订阅|点赞|扫码|试试吧|链接在|马上|立即")


def check_storyboard(story, style):
    beats = story["beats"]
    six = story.get("six", {})
    results = []

    def add(rule, ok, detail):
        results.append({"rule": rule, "ok": bool(ok), "detail": detail})

    # 1 第一帧含产品名 → 打回
    first = beats[0]
    hit = six.get("产品名", "") in (first["subtitle"] or "") + (first["scene"] or "")
    add("1 第一帧不含产品名", not hit,
        "第一拍字幕/画面出现产品名" if hit else "第一拍为纯痛点动作「%s」" % first["scene"][:20])

    # 2 标题卡在 6~9s
    tb = [b for b in beats if b["kind"] == "title"]
    if tb:
        ok = 6 <= tb[0]["start"] <= 9
        add("2 标题卡在 6~9s", ok, "标题卡 %d~%ds" % (tb[0]["start"], tb[0]["end"]))
    else:
        add("2 标题卡在 6~9s", False, "没有标题卡拍")

    # 3 场景硬切 ≤ 2（允许片尾回扣 1 次）
    cuts = sum(1 for b in beats if b.get("scene_change"))
    add("3 场景硬切 ≤ 2", cuts <= 2, "硬切 %d 次（靠元素演化，不切镜头）" % cuts)

    # 4 元素变化间隔：每拍 2~8 秒；超过 4 秒的拍必须带「内部元素变化」说明
    bad = []
    for b in beats:
        d = b["end"] - b["start"]
        if d < 2 or d > 8:
            bad.append(b["id"])
        elif d > 4 and not b.get("intra"):
            bad.append(b["id"])
    add("4 元素变化间隔 2~4s（长拍需内部递变）", not bad,
        "全部拍合规" if not bad else "问题拍：%s（时长越界或缺内部变化说明）" % "、".join(bad))

    # 5 单屏字幕一行且 6~15 字（标题卡/落板豁免下限）
    bad5 = []
    for b in beats:
        sub = b["subtitle"] or ""
        if "\n" in sub:
            bad5.append(b["id"] + "(两行)")
            continue
        n = len(re.sub(r"\s", "", sub))
        if b["kind"] in ("title", "endboard"):
            if n > 15:
                bad5.append(b["id"] + "(%d字)" % n)
        elif not (6 <= n <= 15):
            bad5.append(b["id"] + "(%d字)" % n)
    add("5 字幕单行 6~15 字", not bad5,
        "全部合规" if not bad5 else "问题拍：%s" % "、".join(bad5))

    # 6 强调色一屏最多一处
    bad6 = [b["id"] for b in beats if len([h for h in [b.get("highlight", "")] if h]) > 1]
    # highlight 本身是单字段，多处以「、」计数
    bad6 = [b["id"] for b in beats if b.get("highlight", "").count("、") > 0]
    add("6 单屏彩色只标一处", not bad6,
        "各拍至多一处强调" if not bad6 else "问题拍：%s" % "、".join(bad6))

    # 7 无人出镜（人物只用火柴人/剪影）
    figures = str(style.get("figures", "无"))
    add("7 无人出镜", figures in ("无", "火柴人/剪影"), "风格规定人物：%s" % figures)

    # 8 推进方式唯一
    modes = set(b.get("mode_tag", story["mode"]) for b in beats)
    add("8 推进方式唯一", len(modes) == 1, "全片推进方式：%s" % story["mode"])

    # 9 最后一句不是行动号召
    last_sub = ""
    for b in reversed(beats):
        if (b["subtitle"] or "").strip():
            last_sub = b["subtitle"].strip()
            break
    m = CALL_ACTION.search(last_sub)
    add("9 结尾不喊行动号召", not m,
        "结尾句「%s」" % last_sub if not m else "结尾句「%s」含号召词「%s」" % (last_sub, m.group(0)))

    # 10 字体可商用
    fonts = str(style.get("font", ""))
    ok10 = ("思源宋体" in fonts) or ("思源黑体" in fonts)
    add("10 字体可商用（思源系）", ok10, "风格字体：%s" % (fonts or "未声明"))

    return results
