
# -*- coding: utf-8 -*-
"""Render the two architecture flowcharts (CyberRadix control loop, IPC_CTFAgent pentest flow)."""
import os
from PIL import Image, ImageDraw, ImageFont

S = 2
F_REG  = r"C:\Windows\Fonts\msyh.ttc"
F_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"
INK, MUTED, LINE, BG, CARD = "#0f172a", "#64748b", "#dbe1e8", "#f6f7f9", "#ffffff"
BLUE, SLATE, GREEN, EMERALD, AMBER, RED = "#2563eb", "#334155", "#0f766e", "#059669", "#b45309", "#dc2626"

class Canvas:
    def __init__(self, w, h):
        self.w, self.h = w, h
        self.img = Image.new("RGB", (w*S, h*S), BG)
        self.d = ImageDraw.Draw(self.img)
        self._f = {}
    def font(self, size, bold=False):
        k = (size, bold)
        if k not in self._f:
            self._f[k] = ImageFont.truetype(F_BOLD if bold else F_REG, max(8, int(size*S)))
        return self._f[k]
    def save(self, path, crop_y=None):
        im = self.img
        if crop_y: im = im.crop((0, 0, self.w*S, int(crop_y*S)))
        im.resize((im.width//S, im.height//S), Image.LANCZOS).save(path, "PNG", optimize=True)

def toks(text):
    out, buf = [], ""
    for ch in text:
        if ord(ch) < 128 and (ch.isalnum() or ch in "_-./:%+=<>()[]{}#"): buf += ch
        elif ch == " ":
            if buf: out.append(buf); buf = ""
            out.append(" ")
        else:
            if buf: out.append(buf); buf = ""
            out.append(ch)
    if buf: out.append(buf)
    return out

def wrap(cv, text, size, max_w, bold=False):
    f = cv.font(size, bold); lines, cur = [], ""
    for tk in toks(text):
        t = cur + tk
        if f.getlength(t)/S <= max_w or not cur.strip(): cur = t
        else: lines.append(cur.rstrip()); cur = "" if tk == " " else tk
    if cur.strip(): lines.append(cur.rstrip())
    return lines

def put(cv, x, y, text, size, color, max_w, bold=False, lh=1.42, anchor="la"):
    f = cv.font(size, bold); dy = 0.0
    for ln in wrap(cv, text, size, max_w, bold):
        cv.d.text((x*S, (y+dy)*S), ln, font=f, fill=color, anchor=anchor)
        dy += size*lh
    return dy

def h_of(cv, text, size, max_w, bold=False, lh=1.42):
    return len(wrap(cv, text, size, max_w, bold))*size*lh

def card(cv, x, y, w, title, body, accent, fill=CARD, num=None, tsize=15.5, bsize=12.6,
         bw=1.1, outline=None, r=13):
    tx0 = x + (44 if num is not None else 26)
    tw = w - (tx0 - x) - 14
    h = 12 + h_of(cv, title, tsize, tw, True, 1.3) + (6 + h_of(cv, body, bsize, tw, False, 1.45) if body else 0) + 12
    cv.d.rounded_rectangle([x*S, y*S, (x+w)*S, (y+h)*S], radius=r*S, fill=fill,
                           outline=outline or LINE, width=max(1, int(bw*S)))
    cv.d.rounded_rectangle([(x+9)*S, (y+10)*S, (x+12.5)*S, (y+h-10)*S], radius=1.5*S, fill=accent)
    cy = y + 12 + tsize*0.66
    if num is not None:
        cv.d.ellipse([(x+26-10.5)*S, (cy-10.5)*S, (x+26+10.5)*S, (cy+10.5)*S], fill=accent)
        cv.d.text(((x+26)*S, cy*S), str(num), font=cv.font(11.5, True), fill="#ffffff", anchor="mm")
    used = put(cv, tx0, y+12, title, tsize, accent, tw, bold=True, lh=1.3)
    if body: put(cv, tx0, y+12+used+6, body, bsize, "#334155", tw, lh=1.45)
    return {"y0": y, "y1": y+h, "h": h, "cy": y+h/2}

def chip(cv, x, y, w, h, title, sub, accent):
    cv.d.rounded_rectangle([x*S, y*S, (x+w)*S, (y+h)*S], radius=10*S, fill="#fbfcfd",
                           outline="#e3e8ee", width=max(1, int(1.0*S)))
    cv.d.rounded_rectangle([(x+8)*S, (y+10)*S, (x+11)*S, (y+h-10)*S], radius=1.5*S, fill=accent)
    put(cv, x+18, y+9, title, 13.5, INK, w-26, bold=True, lh=1.25)
    put(cv, x+18, y+31, sub, 11.4, MUTED, w-26, lh=1.32)

def arrow(cv, pts, color=MUTED, width=1.9, head=9, label=None, lpos=None, lsize=11.5):
    cv.d.line([(p[0]*S, p[1]*S) for p in pts], fill=color, width=max(1, int(width*S)), joint="curve")
    (x1, y1), (x0, y0) = pts[-1], pts[-2]
    dx, dy = x1-x0, y1-y0; L = max((dx*dx+dy*dy)**0.5, 1e-9); ux, uy = dx/L, dy/L; px, py = -uy, ux
    cv.d.polygon([(x1*S, y1*S),
                  ((x1-ux*head+px*head*0.55)*S, (y1-uy*head+py*head*0.55)*S),
                  ((x1-ux*head-px*head*0.55)*S, (y1-uy*head-py*head*0.55)*S)], fill=color)
    if label:
        lx, ly = lpos or ((pts[0][0]+pts[-1][0])/2, (pts[0][1]+pts[-1][1])/2)
        f = cv.font(lsize); tw = f.getlength(label)/S
        cv.d.rectangle([(lx-4)*S, (ly-2)*S, (lx+tw+4)*S, (ly+lsize*1.5)*S], fill=BG)
        cv.d.text((lx*S, ly*S), label, font=f, fill=color, anchor="la")

def head(cv, t, sub):
    cv.d.text((60*S, 34*S), t, font=cv.font(26, True), fill=INK, anchor="la")
    put(cv, 60, 78, sub, 13, MUTED, cv.w-120, lh=1.4)

def legend(cv, items, x, y):
    cx = x
    for color, label in items:
        cv.d.rectangle([cx*S, (y+3)*S, (cx+13)*S, (y+13)*S], fill=color)
        cv.d.text(((cx+19)*S, y*S), label, font=cv.font(12), fill=MUTED, anchor="la")
        cx += 19 + cv.font(12).getlength(label)/S + 26

# ============================================================ figure 1
def figure1(path):
    cv = Canvas(1600, 1300)
    head(cv, "CyberRadix：控制论（Cybernetics）+ 根基（Radix）抽象",
         "一句话：把「我做过什么」升级成「还有哪里没测」。状态在引擎里显式，模型只看有界投影。")

    c1 = card(cv, 570, 132, 460, "目的与判据",
              "Goal（拿 flag / 拿权限）+ Scope；先判断这是「找到一个就停」还是「要覆盖全部」", SLATE, num=1)

    sy, sh = c1["y1"] + 22, 200
    cv.d.rounded_rectangle([400*S, sy*S, 1200*S, (sy+sh)*S], radius=14*S, fill=CARD, outline=SLATE, width=int(1.4*S))
    cv.d.ellipse([(400+26-10.5)*S, (sy+13-10.5)*S, (400+26+10.5)*S, (sy+13+10.5)*S], fill=SLATE)
    cv.d.text(((400+26)*S, (sy+13)*S), "2", font=cv.font(11.5, True), fill="#fff", anchor="mm")
    put(cv, 444, sy+12, "状态估计 State Estimator · 内核（Radix）", 16, SLATE, 720, bold=True, lh=1.3)
    chip(cv, 420, sy+48, 178, 84, "轨迹图", "做过什么：假设 / 尝试 / 结果", SLATE)
    chip(cv, 612, sy+48, 178, 84, "资产拓扑", "暴露面：模块 / 接口 / 角色", SLATE)
    chip(cv, 804, sy+48, 178, 84, "盲区前沿", "未覆盖集合（一等公民）", AMBER)
    chip(cv, 996, sy+48, 178, 84, "预算水位", "token / 时间 / 席位", AMBER)
    put(cv, 420, sy+148, "关键差别：这里存的不是「历史」，是「地图 + 缺口」；每条结论都带条件（谁、什么请求、什么前提）。",
        12, MUTED, 760, lh=1.4)

    y = sy + sh + 24
    c3 = card(cv, 470, y, 660, "规划：从 frontier 取下一项", "排序 = 覆盖增益 / 成本（不是 best-first 的「离目标多远」）", BLUE, num=3); y = c3["y1"] + 18
    c4 = card(cv, 470, y, 660, "执行：无角色 Worker x N", "只拿到有界投影（有界快照），不读全图；工具即能力", BLUE, num=4); y = c4["y1"] + 18
    c5 = card(cv, 470, y, 660, "环境：真实响应", "HTTP / DOM / 报错 —— 原始、可能说谎，但必须保真回传", GREEN, num=5); y = c5["y1"] + 18
    c6 = card(cv, 400, y, 800, "证据写入：条件化事实",
              "存（身份 + 请求 + 前提）→ 观察；未测就标「未测」，绝不把一次 403 压成「该接口不可达」", EMERALD, num=6)

    c7 = card(cv, 1240, sy, 330, "停机判据：覆盖完备",
              "frontier 为空 且 每个维度都有明确结论 → 停机。覆盖型任务可能永远等不到这一刻，所以必须同时挂预算上限（预算耗尽 = 有损停机）。",
              AMBER, fill="#fffbeb", num=7, bw=1.3, outline="#f0d9a8")

    arrow(cv, [(800, c1["y1"]), (800, sy)])
    arrow(cv, [(800, sy+sh), (800, c3["y0"])])
    arrow(cv, [(800, c3["y1"]), (800, c4["y0"])])
    arrow(cv, [(800, c4["y1"]), (800, c5["y0"])])
    arrow(cv, [(800, c5["y1"]), (800, c6["y0"])])
    arrow(cv, [(400, c6["cy"]), (180, c6["cy"]), (180, sy+sh/2), (400, sy+sh/2)], color=EMERALD,
          label="写回 · 不压缩", lpos=(196, (sy+sh/2+c6["cy"])/2 - 8))
    arrow(cv, [(1200, sy+sh/2), (1240, sy+sh/2)], color=AMBER)

    # coverage matrix inset
    mx0, my0 = 1240, c7["y1"] + 24
    cv.d.rounded_rectangle([mx0*S, my0*S, (mx0+330)*S, (my0+250)*S], radius=13*S, fill=CARD, outline=LINE, width=int(1.1*S))
    put(cv, mx0+20, my0+12, "「盲区前沿」长什么样（示意）", 13.5, AMBER, 290, bold=True, lh=1.3)
    cols = ["匿名", "普通用户", "管理员"]; rows = ["登录", "订单", "上传"]
    st = [[0,1,2],[1,1,0],[2,0,2]]  # 0 done, 1 doing, 2 blind
    gx, gy, cell, gap = mx0+86, my0+52, 42, 7
    for j, c in enumerate(cols):
        cv.d.text(((gx + j*(cell+gap) + cell/2)*S, (gy-6)*S), c, font=cv.font(10.5), fill=MUTED, anchor="ms")
    for i, rlab in enumerate(rows):
        cv.d.text(((gx-10)*S, (gy + i*(cell+gap) + cell/2)*S), rlab, font=cv.font(10.5), fill=MUTED, anchor="rm")
        for j in range(3):
            x0, y0 = gx + j*(cell+gap), gy + i*(cell+gap)
            s = st[i][j]
            if s == 0:
                cv.d.rounded_rectangle([x0*S, y0*S, (x0+cell)*S, (y0+cell)*S], radius=6*S, fill="#d1fae5", outline="#6ee7b7", width=max(1,int(1.2*S)))
            elif s == 1:
                cv.d.rounded_rectangle([x0*S, y0*S, (x0+cell)*S, (y0+cell)*S], radius=6*S, fill="#fffbeb", outline="#f59e0b", width=max(1,int(1.2*S)))
            else:
                cv.d.rounded_rectangle([x0*S, y0*S, (x0+cell)*S, (y0+cell)*S], radius=6*S, fill="#f1f5f9", outline="#cbd5e1", width=max(1,int(1.0*S)))
    lx = mx0+20; ly = gy + 3*(cell+gap) + 12
    for color, label in [("#6ee7b7", "已验证"), ("#f59e0b", "进行中"), ("#cbd5e1", "盲区")]:
        cv.d.rectangle([lx*S, (ly+2)*S, (lx+10)*S, (ly+12)*S], fill=color)
        cv.d.text(((lx+15)*S, ly*S), label, font=cv.font(10.5), fill=MUTED, anchor="la")
        lx += 15 + cv.font(10.5).getlength(label)/S + 14
    put(cv, mx0+20, ly+22, "停机看的是格子清零，不是找到了几个洞。", 11.5, "#334155", 290, lh=1.35)

    oy = c6["y1"] + 40
    cv.d.rounded_rectangle([120*S, oy*S, 1540*S, (oy+84)*S], radius=12*S, fill="#fef2f2", outline="#f3c3c3", width=int(1.1*S))
    put(cv, 146, oy+12, "被替换的旧范式（第 1 代 Cairn / Cairn-Like）", 15, RED, 1080, bold=True, lh=1.3)
    put(cv, 146, oy+38, "单张 Fact–Intent 图 → best-first 收敛 → 中心 Planner 主观判定「目标已达成」即停机；盲区无表示，覆盖率不可算。",
        12.4, "#7f1d1d", 1080, lh=1.4)
    legend(cv, [(BLUE, "表层：模型可见（越薄越好）"), (SLATE, "内核：显式状态（越厚越好）"),
                (EMERALD, "反馈闭环"), (AMBER, "停机 / 预算")], 60, oy+108)
    cv.save(path, crop_y=oy+150)

# ============================================================ figure 2
def figure2(path):
    cv = Canvas(1840, 1400)
    head(cv, "IPC_CTFAgent · pentest 模式：调度 — 规划 — 执行闭环",
         "对照代码：backend/core/orchestration/pentest.py · backend/core/diamond_planner.py · backend/pentest/diamond_actions.py · backend/agent/runtime.py")

    X, W = 90, 520
    y = 130
    c1 = card(cv, X, y, W, "入口：平台 run / 项目", "竞赛 run 绑定 competition_challenges；IPC CLI；Web API", SLATE, num=1); y = c1["y1"] + 16
    c2 = card(cv, X, y, W, "调度心跳 Orchestrator.tick", "_tick_pentest()；run 结束置 _pentest_finished 后不再调度", SLATE, num=2); y = c2["y1"] + 16
    c3 = card(cv, X, y, W, "读板 _build_pentest_board", "项目卡 · 席位（agents: role=member, state=active）· facts · findings · caps", BLUE, num=3); y = c3["y1"] + 16
    c4 = card(cv, X, y, W, "规划触发 _schedule_pentest_plans", "边沿：fingerprint 变化 / 未 bootstrap / 600s 心跳；去抖 30s（min_interval）；后台线程池", BLUE, num=4); y = c4["y1"] + 16
    c5 = card(cv, X, y, W, "DiamondPlanner（LLM 规划轮）", "有界快照 ≤24k 字符 → 规划模型 → 严格 JSON ≤12 动作：add_goal / plan_work / add_intent / dispatch_member / stop_member / noop；连续失败 3 次 → fallback 600s", BLUE, num=5); y = c5["y1"] + 16
    c6 = card(cv, X, y, W, "PentestHooks 校验落库", "pentest 侧唯一写入入口；成员写 plan_work 被 store 拒绝；钩子缺失只记 not applied", EMERALD, num=6); y = c6["y1"] + 16
    c7 = card(cv, X, y, W, "dispatch_member → Member 上线", "每项目 ≤ max_members_per_project（默认 3）席；席位围栏含跨竞赛席位", EMERALD, num=7)
    left_bottom = c7["y1"]

    bx, by, bw, bh = 660, 130, 500, 286
    cv.d.rounded_rectangle([bx*S, by*S, (bx+bw)*S, (by+bh)*S], radius=14*S, fill=CARD, outline=SLATE, width=int(1.4*S))
    put(cv, bx+26, by+14, "黑板 Blackboard（Postgres）", 16, SLATE, 430, bold=True, lh=1.3)
    rows = [("projects", "goals / work_items"), ("intents", "facts"), ("agents（席位）", "pentest_records"), ("flag_submissions", "messages / leases")]
    cw, chh = 216, 56
    for i, (a, b) in enumerate(rows):
        chip(cv, bx+26 + (i % 2)*(cw+12), by+50 + (i//2)*(chh+12), cw, chh, a, b, SLATE)
    put(cv, bx+26, by+192, "唯一事实来源：读 = 一次快照，写 = 事务；成员写事实，Diamond 写计划。", 11.8, MUTED, 440, lh=1.4)

    mx, my, mw, mh = 660, by+bh+30, 500, 340
    cv.d.rounded_rectangle([mx*S, my*S, (mx+mw)*S, (my+mh)*S], radius=14*S, fill=CARD, outline=BLUE, width=int(1.4*S))
    put(cv, mx+26, my+14, "Member Agent Loop（backend/agent/runtime.py）", 16, BLUE, 430, bold=True, lh=1.3)
    steps = ["读上下文：facts · 席位意图 · 被拒候选黑名单",
             "LLM 一轮 → 工具组顺序执行（沙箱容器 / 平台工具）",
             "结果落库：publish_fact / declare_intent / submit_flag",
             "压缩 + 看门狗 + 租约续期（长轮不误判死亡）"]
    sy = my + 50
    for i, st in enumerate(steps):
        cv.d.rounded_rectangle([(mx+26)*S, sy*S, (mx+mw-26)*S, (sy+42)*S], radius=8*S, fill="#f8fafc", outline="#e5eaf0", width=int(1.0*S))
        cv.d.ellipse([(mx+36)*S, (sy+13)*S, (mx+52)*S, (sy+29)*S], fill=BLUE)
        cv.d.text(((mx+44)*S, (sy+21)*S), str(i+1), font=cv.font(10.5, True), fill="#fff", anchor="mm")
        put(cv, mx+60, sy+11, st, 12.3, "#1e293b", mw-100, lh=1.3)
        sy += 52
    put(cv, mx+26, sy+6, "成员只写「事实」与「意图」，不写计划；也看不到别人的私有上下文。", 11.8, MUTED, 440, lh=1.4)

    rx, rw = 1220, 560
    ry = 130
    g1 = card(cv, rx, ry, rw, "flag 闸门（backend/core/flag_stats.py）",
              "按 distinct 值统计 verified / rejected。rejected ≥ 2 且 verified = 0 → 「已拿到 flag」的声明不成立；已被拒的候选再次提交 → FlagAlreadyRejected（API 409 / 工具错误）。",
              RED, fill="#fff7f7", bw=1.3, outline="#f0c9c9"); ry = g1["y1"] + 16
    g2 = card(cv, rx, ry, rw, "终止：graph_idle 与阶梯兜底",
              "idle_plans ≥ graph_idle_empty_plans（默认 6）→ park(graph_idle)。确定性阶梯 10 / 25 / 40 分钟 → help / upgrade / park，仅在规划不健康时生效。",
              AMBER, fill="#fffbeb", bw=1.3, outline="#f0d9a8"); ry = g2["y1"] + 16
    g3 = card(cv, rx, ry, rw, "收敛：完成与复盘",
              "写 writeup（wp_writer）→ 项目收敛、席位释放。规划健康时 _filter_pentest_actions 让阶梯不与 Diamond 抢动作；_planner_healthy 是唯一判据。",
              EMERALD); ry = g3["y1"] + 16
    g4 = card(cv, rx, ry, rw, "关键上限（caps / 快照）",
              "3 席每项目 · ≤12 动作每轮 · ≤24000 字符快照 · 600s 心跳 · 600s 兜底窗口，全部是 runtime / diamond_plan_* 里的配置项。",
              SLATE); ry = g4["y1"] + 16
    g5 = card(cv, rx, ry, rw, "与 ARTEX 的对应",
              "ARTEX 的 planner + goals 合成一个 DiamondPlanner；worker → Member；intent / work → 探索前沿；资产覆盖图 → IPC 尚未显式建模。",
              BLUE, tsize=15, bsize=12.2); ry = g5["y1"] + 16
    g6 = card(cv, rx, ry, rw, "对照上一张图的已知差距",
              "没有独立覆盖图与盲区集合；终止仍以 idle_plans 计数作为主观判定；Fact 未做条件化（身份 / 请求 / 前提）。",
              RED, fill="#fff7f7", bw=1.3, outline="#f0c9c9", tsize=15, bsize=12.2)

    for a, b in [(c1, c2), (c2, c3), (c3, c4), (c4, c5), (c5, c6), (c6, c7)]:
        arrow(cv, [(X+W/2, a["y1"]), (X+W/2, b["y0"])])
    arrow(cv, [(bx, by+bh-70), (X+W, by+bh-70)], color=SLATE, label="读", lpos=(604, by+bh-88))
    arrow(cv, [(X+W, c6["cy"]), (632, c6["cy"]), (632, by+bh-24), (bx, by+bh-24)], color=EMERALD)
    arrow(cv, [(X+W, c7["cy"]), (645, c7["cy"]), (645, my+mh+20), (760, my+mh+20), (760, my+mh)], color=EMERALD)
    arrow(cv, [(910, my), (910, by+bh)], color=SLATE, label="写事实", lpos=(920, by+bh+10))
    arrow(cv, [(mx+mw, my+64), (1190, my+64), (1190, g1["cy"]), (rx, g1["cy"])], color=RED)

    bottom = max(left_bottom, g6["y1"], my+mh) + 34
    cv.d.rounded_rectangle([90*S, bottom*S, 1780*S, (bottom+90)*S], radius=12*S, fill="#f1f5fb", outline="#d7e1f2", width=int(1.1*S))
    put(cv, 114, bottom+12, "闭环怎么合上", 14.5, BLUE, 1640, bold=True, lh=1.3)
    put(cv, 114, bottom+42, "成员写回的事实改变 board fingerprint → 下一轮规划立即触发；没有新证据时 idle_plans 累加，到阈值即 park。规划是 LLM（主观），终止是规则（客观）——两者分开，是这套设计成立的前提。",
        12.3, "#1e293b", 1640, lh=1.4)
    ry_end = bottom + 90
    arrow(cv, [(1500, ry_end), (1500, ry_end+46), (60, ry_end+46), (60, c2["cy"]), (X, c2["cy"])], color=BLUE, width=1.7)
    legend(cv, [(BLUE, "调度 / 规划（LLM）"), (SLATE, "黑板读写"), (EMERALD, "落库 / 派发"), (RED, "判定闸门")], 90, ry_end+74)
    cv.save(path, crop_y=ry_end+110)

out = r"C:\Users\Pure Stream\Desktop\Empty\IPC_CTFAgent\IPC_CTFAgent\docs\diagrams"
os.makedirs(out, exist_ok=True)
figure1(os.path.join(out, "cyberradix-control-loop.png"))
figure2(os.path.join(out, "ipc-agent-flow.png"))
print("OK")
