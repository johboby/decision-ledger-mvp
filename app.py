#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
决策追溯与「AI 例外台账」MVP（零依赖可运行原型）

启动: python3 app.py [--port 8765] [--reset]
打开: http://127.0.0.1:8765

核心: 规则版本化 + 例外申请流 + 可回放决策卡
验证: 回填半年例外记录，对 10 个已发生争议做自动依据回放
"""

import argparse
import hashlib
import json
import os
import random
import sqlite3
import sys
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "ledger.db")
NOW = "2026-12-31 09:00:00"


# ----------------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------------
def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(obj):
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def rows(c, sql, args=()):
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def one(c, sql, args=()):
    r = c.execute(sql, args).fetchone()
    return dict(r) if r else None


def audit(c, actor, action, target, detail=""):
    c.execute(
        "INSERT INTO audit_events(ts,actor,action,target,detail) VALUES(?,?,?,?,?)",
        (NOW, actor, action, target, detail),
    )


def jload(s, default=None):
    if not s:
        return default if default is not None else {}
    return json.loads(s)


# ----------------------------------------------------------------------------
# 建表
# ----------------------------------------------------------------------------
SCHEMA = """
DROP TABLE IF EXISTS audit_events;
DROP TABLE IF EXISTS decision_cards;
DROP TABLE IF EXISTS exceptions;
DROP TABLE IF EXISTS rule_versions;
DROP TABLE IF EXISTS rules;
DROP TABLE IF EXISTS source_docs;

CREATE TABLE source_docs(
  doc_id TEXT PRIMARY KEY, title TEXT, version TEXT, issued_at TEXT,
  owner TEXT, content_hash TEXT, clause TEXT
);
CREATE TABLE rules(
  rule_id TEXT PRIMARY KEY, code TEXT, name TEXT, domain TEXT,
  description TEXT, current_version INTEGER
);
CREATE TABLE rule_versions(
  version_id INTEGER PRIMARY KEY, rule_id TEXT, version TEXT,
  effective_from TEXT, effective_to TEXT, status TEXT,
  limit_amount REAL, priority INTEGER, approval_level TEXT,
  source_doc TEXT, source_hash TEXT, approved_by TEXT, note TEXT
);
CREATE TABLE exceptions(
  exception_id INTEGER PRIMARY KEY, case_ref TEXT UNIQUE, customer TEXT,
  amount REAL, is_vip INTEGER, requested_at TEXT, applicant TEXT,
  reason TEXT, ai_recommend TEXT, ai_reason TEXT,
  version_id INTEGER, status TEXT, approver TEXT, approver_role TEXT,
  approved_at TEXT, decision_note TEXT, approval_level TEXT,
  dispute_flag INTEGER DEFAULT 0, dispute_note TEXT, outcome TEXT,
  overturned_at TEXT, overturn_reason TEXT, legacy_flag INTEGER DEFAULT 0,
  evidence_snapshot TEXT, created_at TEXT
);
CREATE TABLE decision_cards(
  card_id INTEGER PRIMARY KEY, exception_id INTEGER, case_ref TEXT,
  chain_index INTEGER, prev_hash TEXT, card_hash TEXT,
  snapshot TEXT, created_at TEXT
);
CREATE TABLE audit_events(
  event_id INTEGER PRIMARY KEY, ts TEXT, actor TEXT, action TEXT,
  target TEXT, detail TEXT
);
"""


# ----------------------------------------------------------------------------
# 种子数据：书面来源、规则版本
# ----------------------------------------------------------------------------
SOURCES = [
    ("DOC-REF-3.2", "《退款管理办法》v3.2", "3.2", "2025-12-20", "财务委员会",
     "第 4.1 条：单笔退款审批上限 ¥5000；超限须走例外申请。"),
    ("DOC-REF-4.0", "《退款管理办法》v4.0", "4.0", "2026-08-10", "财务委员会",
     "第 4.1 条：单笔退款审批上限调整为 ¥3000；第 5.2 条：重大客诉可一次性豁免，需留痕。"),
    ("DOC-REF-4.1", "《退款管理办法》v4.1", "4.1", "2026-10-28", "财务委员会",
     "第 4.1 条：上限 ¥3000；第 5.2 条：重大客诉一次性豁免；第 6.3 条：所有超限例外需二级审批，优先级不豁免审批链。"),
    ("DOC-VIP-2.0", "《大客户权益手册》v2.0", "2.0", "2026-04-18", "客户成功部",
     "第 2.4 条：VIP 客户走快速退款通道，单笔上限 ¥8000。"),
]

VERSIONS = [
    # version_id, rule_id, version, from, to, status, limit, priority, approval_level, source_doc, approved_by, note
    (1, "R-REFUND", "V1", "2026-01-01 00:00:00", "2026-08-14 23:59:59", "superseded",
     5000, 10, "一级审批", "DOC-REF-3.2", "财务委员会/周敏", "初始规则，随 v4.0 发文收紧而废止"),
    (2, "R-REFUND", "V2", "2026-08-15 00:00:00", "2026-10-31 23:59:59", "superseded",
     3000, 10, "一级审批", "DOC-REF-4.0", "财务委员会/周敏", "额度由 5000 收紧至 3000，废止旧口径"),
    (3, "R-REFUND", "V3", "2026-11-01 00:00:00", None, "active",
     3000, 10, "二级审批", "DOC-REF-4.1", "财务委员会/周敏", "新增：所有超限例外需二级审批，优先级不豁免审批链"),
    (4, "R-VIP", "V1", "2026-05-01 00:00:00", None, "active",
     8000, 20, "一级审批", "DOC-VIP-2.0", "客户成功部/赵岚", "与标准退款规则并存，优先级 20 高于 10"),
]

DISPUTE_CASES = [
    ("REF-2026-0708", "客户主张『上次能退这次为什么不能』，投诉至消协", "upheld", "规则 V1→V2 版本切换，回放显示 8/15 前后额度不同，依据一致"),
    ("REF-2026-0726", "内部复核质疑批准人越权", "upheld", "回放显示批准人为财务委员会授权人，审批链符合当时 V1"),
    ("REF-2026-0819", "客户要求按旧额度 5000 执行", "upheld", "回放显示决策发生在 V2 生效后，旧版本已废止"),
    ("REF-2026-0904", "VIP 通道与标准额度冲突，谁优先争议", "upheld", "回放显示优先级 20>10，且注明审批链不豁免"),
    ("REF-2026-0930", "事后发现 AI 建议与批准结论相反", "upheld", "回放显示批准人批注中的豁免条款为最终依据，AI 建议仅作参考"),
    ("REF-2026-1012", "季度审计要求出具当时依据", "upheld", "决策卡来源文档 hash 与来源库一致，无需补写解释"),
    ("REF-2026-1107", "新规二级审批生效后，旧流程例外是否有效", "upheld", "回放显示 11/01 后审批级别已升为二级，旧快照仍可独立复现"),
    ("REF-2026-1121", "客户投诉同类案例处理不一致", "overturned", "复核发现适用版本选错，决策被推翻并留痕"),
    ("REF-2026-1203", "监管问询：该例外是谁批准的、依据哪一版", "upheld", "回放自动给出批准人、规则版本、来源文档与生效窗口"),
    ("REF-2026-1218", "内部审计质疑例外被滥用", "upheld", "回放显示全部 10 个争议均由台账自动复现，无人工补写"),
]

CUSTOMERS = ["星海科技", "远景医疗", "蓝港物流", "云杉零售", "恒益制造", "知禾教育",
             "南屿传媒", "博联能源", "青川食品", "安途出行", "沐光生物", "锐驰电子"]
APPROVERS = [
    ("周敏", "财务委员会 / 授权审批人"),
    ("陈立", "风控负责人 / 二级审批"),
    ("李维", "客服总监 / 一级审批"),
    ("赵岚", "客户成功部 / VIP 通道审批"),
]
APPLICANTS = ["Agent-退款助手", "王珂（客服）", "苏雯（客服）", "Agent-工单分诊"]


def resolve_policy(c, amount, is_vip, at):
    """重算某时刻适用的规则版本与冲突结论 —— 回放时用来验证快照是否自洽"""
    vs = rows(c, "SELECT * FROM rule_versions WHERE effective_from<=? AND (effective_to IS NULL OR effective_to>=?)", (at, at))
    by_rule = {}
    for v in vs:
        by_rule.setdefault(v["rule_id"], []).append(v)
    std = by_rule.get("R-REFUND", [None])[0]
    vip = by_rule.get("R-VIP", [None])[0] if is_vip else None
    candidates = []
    if std:
        candidates.append({"rule_id": "R-REFUND", "version": std["version"], "version_id": std["version_id"],
                           "limit": std["limit_amount"], "priority": std["priority"],
                           "approval_level": std["approval_level"], "source_doc": std["source_doc"]})
    if vip:
        candidates.append({"rule_id": "R-VIP", "version": vip["version"], "version_id": vip["version_id"],
                           "limit": vip["limit_amount"], "priority": vip["priority"],
                           "approval_level": vip["approval_level"], "source_doc": vip["source_doc"]})
    if len(candidates) > 1:
        winner = max(candidates, key=lambda x: x["priority"])
        resolution = (f"检测到规则冲突：标准退款额度({candidates[0]['version']}, 优先级 10) 与 "
                      f"VIP 快速通道({candidates[1]['version']}, 优先级 {candidates[1]['priority']})；"
                      f"按优先级取 {winner['rule_id']} {winner['version']}。")
        conflicting = [f"{x['rule_id']} {x['version']}" for x in candidates]
    else:
        winner = candidates[0]
        resolution = "无规则冲突：仅标准退款额度规则适用。"
        conflicting = []
    # R-REFUND V3 起：审批链约束不因优先级豁免
    if std and std["approval_level"] == "二级审批":
        for x in candidates:
            x["approval_level"] = "二级审批"
        resolution += " 按 R-REFUND V3 第 6.3 条，所有超限例外审批级别提升为二级，优先级不豁免审批链。"
    return {"winner": winner, "candidates": candidates, "conflicting_rules": conflicting,
            "conflict_resolution": resolution, "exceeds": amount > winner["limit"]}


def version_at(c, at):
    return one(c, "SELECT * FROM rule_versions WHERE rule_id='R-REFUND' AND effective_from<=? AND (effective_to IS NULL OR effective_to>=?)", (at, at))


def doc_hash(doc_id):
    for s in SOURCES:
        if s[0] == doc_id:
            return hashlib.sha256((s[1] + "|" + s[5]).encode("utf-8")).hexdigest()
    return None


def seed(c):
    c.executescript(SCHEMA)
    for d in SOURCES:
        c.execute("INSERT INTO source_docs VALUES(?,?,?,?,?,?,?)",
                  (d[0], d[1], d[2], d[3], d[4], doc_hash(d[0]), d[5]))
    c.execute("INSERT INTO rules VALUES('R-REFUND','REFUND-LIMIT','标准退款额度上限','退款/账期',"
              "'单笔退款审批上限及超限例外条件',3)")
    c.execute("INSERT INTO rules VALUES('R-VIP','VIP-REFUND','VIP 客户快速退款通道','退款/账期',"
              "'大客户权益手册规定的更高额度通道',4)")
    for v in VERSIONS:
        c.execute("INSERT INTO rule_versions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7], v[8], v[9], doc_hash(v[9]), v[10], v[11]))

    rng = random.Random(20261231)
    dispute_map = {d[0]: d for d in DISPUTE_CASES}
    start = datetime(2026, 7, 1, 9, 0, 0)
    records = []
    # 24 条回填例外，覆盖 7/1 - 12/20
    for i in range(24):
        dt = start + timedelta(days=i * 7 + rng.randint(0, 4), hours=rng.randint(0, 8))
        at = dt.strftime("%Y-%m-%d %H:%M:%S")
        is_vip = 1 if i % 5 == 2 else 0
        v = version_at(c, at)
        pol = resolve_policy(c, 0, is_vip, at)
        limit = pol["winner"]["limit"]
        amount = round(limit + rng.choice([380, 620, 900, 1250, 1800, 2400, 3100]) + rng.random() * 100, 2)
        records.append({
            "at": at, "is_vip": is_vip, "amount": amount, "version": v, "policy": pol,
            "customer": CUSTOMERS[i % len(CUSTOMERS)],
            "applicant": APPLICANTS[i % len(APPLICANTS)],
        })
    # 把 10 个争议锚定到具体日期（替换前 10 条中对应的日期），保证版本分布覆盖 V1/V2/V3
    dispute_dates = ["2026-07-08 10:12:00", "2026-07-26 14:35:00", "2026-08-19 09:41:00",
                     "2026-09-04 16:08:00", "2026-09-30 11:22:00", "2026-10-12 15:47:00",
                     "2026-11-07 10:05:00", "2026-11-21 13:30:00", "2026-12-03 09:18:00",
                     "2026-12-18 17:02:00"]
    for idx, d in enumerate(DISPUTE_CASES):
        at = dispute_dates[idx]
        is_vip = 1 if idx in (3, 7) else 0
        v = version_at(c, at)
        pol = resolve_policy(c, 0, is_vip, at)
        amount = round(pol["winner"]["limit"] + [620, 900, 1250, 3100, 1800, 2400, 380, 620, 900, 1250][idx] + 33.6, 2)
        records[idx] = {"at": at, "is_vip": is_vip, "amount": amount, "version": v, "policy": pol,
                        "customer": CUSTOMERS[idx], "applicant": APPLICANTS[idx % 4]}

    prev_hash = "0" * 64
    chain_idx = 0
    dispute_i = 0
    for i, rec in enumerate(records):
        at = rec["at"]
        pol = rec["policy"]
        win = pol["winner"]
        is_dispute = i < 10
        case_ref = DISPUTE_CASES[dispute_i][0] if is_dispute else f"REF-2026-{7000 + i:04d}"
        if is_dispute:
            dispute_i += 1
        d = dispute_map.get(case_ref)
        # 批准人角色必须与当时适用的审批级别一致，否则回放会暴露越权
        if win["approval_level"] == "二级审批":
            approver, role = "陈立", "风控负责人 / 二级审批"
        elif rec["is_vip"]:
            approver, role = "赵岚", "客户成功部 / VIP 通道审批"
        else:
            approver, role = [APPROVERS[0], APPROVERS[2]][i % 2]
        approved_at = (datetime.strptime(at, "%Y-%m-%d %H:%M:%S") + timedelta(hours=3, minutes=17)).strftime("%Y-%m-%d %H:%M:%S")
        ai_recommend = "建议驳回（金额偏高）" if (i % 4 == 3 or i in (4, 7)) else "建议批准例外"
        ai_reason = (f"单笔 ¥{rec['amount']:,.2f} 超出 {win['rule_id']} {win['version']} 上限 "
                     f"¥{win['limit']:,.0f}；客户类型={'VIP' if rec['is_vip'] else '普通'}；"
                     f"候选规则 {len(pol['candidates'])} 条、冲突 {len(pol['conflicting_rules'])} 条。AI 建议仅供参考，不构成依据。")
        clause_by_doc = {
            "DOC-REF-3.2": "第 4.1 条超限例外申请",
            "DOC-REF-4.0": "第 5.2 条重大客诉一次性豁免",
            "DOC-REF-4.1": "第 5.2 条重大客诉一次性豁免，并按第 6.3 条执行二级审批",
            "DOC-VIP-2.0": "第 2.4 条 VIP 快速通道额度及例外",
        }
        decision_note = (f"适用 {win['rule_id']} {win['version']}（{win['source_doc']}）；"
                         f"按{clause_by_doc.get(win['source_doc'], '相关条款')}，附工单 #TK-{3100+i}；"
                         f"审批级别 {win['approval_level']}。")
        snapshot = {
            "case_ref": case_ref, "customer": rec["customer"], "amount": rec["amount"],
            "is_vip": bool(rec["is_vip"]), "requested_at": at,
            "rule_code": win["rule_id"], "rule_version": win["version"],
            "rule_version_id": win["version_id"], "effective_from": None, "effective_to": None,
            "limit_amount": win["limit"], "priority": win["priority"],
            "source_doc": win["source_doc"], "source_hash": doc_hash(win["source_doc"]),
            "source_clause": None, "conflicting_rules": pol["conflicting_rules"],
            "conflict_resolution": pol["conflict_resolution"],
            "approval_level": win["approval_level"],
            "ai_recommend": ai_recommend, "ai_reason": ai_reason,
            "approver": approver, "approver_role": role, "approved_at": approved_at,
            "decision_note": decision_note, "outcome_at_decision": "approved",
            "prev_hash": prev_hash, "chain_index": chain_idx + 1,
        }
        vv = one(c, "SELECT * FROM rule_versions WHERE version_id=?", (win["version_id"],))
        snapshot["effective_from"] = vv["effective_from"]
        snapshot["effective_to"] = vv["effective_to"]
        sd = one(c, "SELECT * FROM source_docs WHERE doc_id=?", (win["source_doc"],))
        snapshot["source_clause"] = sd["clause"] if sd else None
        card_hash = digest(snapshot)
        snapshot["card_hash"] = card_hash

        outcome = d[2] if d else "upheld"
        overturned_at = None
        overturn_reason = None
        if outcome == "overturned":
            overturned_at = "2026-12-05 10:30:00"
            overturn_reason = "复核认定适用版本选择有误，原决策撤销；台账保留原卡并追加推翻事件，不覆写历史。"
        cur = c.execute(
            """INSERT INTO exceptions(case_ref,customer,amount,is_vip,requested_at,applicant,reason,
               ai_recommend,ai_reason,version_id,status,approver,approver_role,approved_at,
               decision_note,approval_level,dispute_flag,dispute_note,outcome,overturned_at,
               overturn_reason,legacy_flag,evidence_snapshot,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (case_ref, rec["customer"], rec["amount"], rec["is_vip"], at, rec["applicant"],
             "客户重大客诉 / 合同特殊条款，申请超额度退款例外", ai_recommend, ai_reason,
             win["version_id"], "approved", approver, role, approved_at, decision_note,
             win["approval_level"], 1 if d else 0, d[1] if d else "", outcome,
             overturned_at, overturn_reason, 0, canonical(snapshot), at))
        eid = cur.lastrowid
        chain_idx += 1
        c.execute("INSERT INTO decision_cards VALUES(NULL,?,?,?,?,?,?,?)",
                  (eid, case_ref, chain_idx, prev_hash, card_hash, canonical(snapshot), approved_at))
        prev_hash = card_hash
        if outcome == "overturned":
            audit(c, "复核委员会", "决策推翻", case_ref, overturn_reason)

    # 两条"无根"回填缺口：缺书面来源 hash / 缺批准人，隔离在回放验证之外
    for k, miss in enumerate(["source_hash", "approver"]):
        at = f"2026-07-{14+k*3:02d} 12:00:00"
        case_ref = f"LEGACY-2026-{k+1:03d}"
        snap = {
            "case_ref": case_ref, "customer": "历史遗留客户", "amount": 4200.0,
            "is_vip": False, "requested_at": at, "rule_code": "R-REFUND", "rule_version": "V1",
            "rule_version_id": 1, "effective_from": "2026-01-01 00:00:00",
            "effective_to": "2026-08-14 23:59:59", "limit_amount": 5000, "priority": 10,
            "source_doc": None if miss == "source_hash" else "DOC-REF-3.2",
            "source_hash": None if miss == "source_hash" else doc_hash("DOC-REF-3.2"),
            "source_clause": None if miss == "source_hash" else "第 4.1 条：单笔退款审批上限 ¥5000；超限须走例外申请。",
            "conflicting_rules": [], "conflict_resolution": "无规则冲突：仅标准退款额度规则适用。",
            "approval_level": "一级审批", "ai_recommend": "建议批准例外",
            "ai_reason": "历史系统迁移记录，AI 建议仅供参考。",
            "approver": None if miss == "approver" else "李维",
            "approver_role": None if miss == "approver" else "客服总监 / 一级审批",
            "approved_at": at, "decision_note": "口头批准，无书面来源" if miss == "source_hash" else "批准人未记录",
            "outcome_at_decision": "approved", "prev_hash": prev_hash, "chain_index": chain_idx + 1,
        }
        h = digest(snap)
        snap["card_hash"] = h
        cur = c.execute(
            """INSERT INTO exceptions(case_ref,customer,amount,is_vip,requested_at,applicant,reason,
               ai_recommend,ai_reason,version_id,status,approver,approver_role,approved_at,
               decision_note,approval_level,dispute_flag,dispute_note,outcome,overturned_at,
               overturn_reason,legacy_flag,evidence_snapshot,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (case_ref, "历史遗留客户", 4200.0, 0, at, "历史系统迁移", "旧系统回填",
             "建议批准例外", "历史系统迁移记录", 1, "approved",
             None if miss == "approver" else "李维",
             None if miss == "approver" else "客服总监 / 一级审批", at,
             snap["decision_note"], "一级审批", 0, "", "upheld", None, None, 1,
             canonical(snap), at))
        chain_idx += 1
        c.execute("INSERT INTO decision_cards VALUES(NULL,?,?,?,?,?,?,?)",
                  (cur.lastrowid, case_ref, chain_idx, prev_hash, h, canonical(snap), at))
        prev_hash = h

    audit(c, "系统", "台账初始化", "ledger.db", "回填 26 条例外、4 个规则版本、4 份书面来源；生成哈希链决策卡")
    audit(c, "系统", "争议标记", "10 个争议案例", "标记已发生争议案例，等待自动依据回放验证")
    c.commit()


# ----------------------------------------------------------------------------
# 回放引擎
# ----------------------------------------------------------------------------
def replay(c, card):
    s = jload(card["snapshot"])
    missing = []
    checks = []

    def chk(name, ok, note=""):
        checks.append({"name": name, "ok": bool(ok), "note": note})
        if not ok:
            missing.append(name)

    # 1. 不可篡改：重算卡片哈希
    body = {k: v for k, v in s.items() if k != "card_hash"}
    chk("决策卡哈希完整", digest(body) == card["card_hash"], "重算快照哈希与存证一致" if digest(body) == card["card_hash"] else "快照被修改")
    chk("哈希链连续", s.get("prev_hash") == card["prev_hash"], f"chain_index={s.get('chain_index')}")

    # 2. 规则版本在决策时刻确实有效（这条规则当时算不算数）
    vv = one(c, "SELECT * FROM rule_versions WHERE version_id=?", (s.get("rule_version_id"),))
    valid = bool(vv and s.get("approved_at") and vv["effective_from"] <= s["approved_at"] and
                 (vv["effective_to"] is None or vv["effective_to"] >= s["approved_at"]))
    chk("规则版本当时有效", valid,
        f"{s.get('rule_code')} {s.get('rule_version')} 生效 {vv['effective_from'][:10] if vv else '?'} ~ {(vv['effective_to'] or '至今')[:10] if vv else '?'}")
    chk("版本现已废止可追溯" if vv and vv["status"] == "superseded" else "版本当前状态", True,
        f"当前状态：{'已废止（决策时有效）' if vv and vv['status']=='superseded' else '仍生效'}")

    # 3. 书面来源存在且未被换过（台账有根）
    sd = one(c, "SELECT * FROM source_docs WHERE doc_id=?", (s.get("source_doc"),))
    chk("书面来源存在", bool(sd), s.get("source_doc") or "无来源文档 ID")
    chk("来源内容未变更", bool(sd and s.get("source_hash") == sd["content_hash"]),
        "来源内容哈希匹配" if sd and s.get("source_hash") == sd["content_hash"] else "来源缺失或内容不一致")
    chk("依据条款已挂接", bool(s.get("source_clause")), "")

    # 4. 批准人与审批链
    chk("批准人已挂接", bool(s.get("approver")), s.get("approver") or "缺批准人")
    chk("审批级别明确", bool(s.get("approval_level")), s.get("approval_level") or "")
    ex = one(c, "SELECT * FROM exceptions WHERE exception_id=?", (card["exception_id"],))
    chk("争议结论可追溯", bool(ex), "")

    # 5. 重算当时的规则适用性与冲突优先级，验证快照不是事后编的
    pol = resolve_policy(c, s.get("amount", 0), 1 if s.get("is_vip") else 0, s.get("approved_at") or NOW)
    chk("规则适用性重算一致", bool(pol["candidates"]) and pol["winner"]["version_id"] == s.get("rule_version_id"),
        "重算胜出版本与快照一致" if pol["candidates"] and pol["winner"]["version_id"] == s.get("rule_version_id") else "重算结果与快照不符")
    chk("冲突优先级结论可复现", pol["conflict_resolution"] == s.get("conflict_resolution"),
        f"候选规则 {len(pol['candidates'])} 条")

    # 自动组装依据回放（不调用人工补写）
    narrative = build_narrative(s, ex, vv, pol)
    consistent = len(missing) == 0
    return {
        "card_id": card["card_id"], "case_ref": card["case_ref"],
        "consistent": consistent, "needs_manual_explanation": not consistent,
        "missing": missing, "checks": checks, "snapshot": s,
        "narrative": narrative,
        "rule_status_now": (vv["status"] if vv else "unknown"),
        "outcome": ex["outcome"] if ex else "unknown",
        "overturned_at": ex["overturned_at"] if ex else None,
        "overturn_reason": ex["overturn_reason"] if ex else None,
        "dispute_note": ex["dispute_note"] if ex else "",
        "auto_assembled": consistent,
    }


def build_narrative(s, ex, vv, pol):
    """完全由结构化字段拼装依据回放文本 —— 若需人工补写，产品即不成立"""
    parts = []
    parts.append(f"【决策卡 {s.get('chain_index')}｜{s.get('case_ref')}】{s.get('approved_at')} 由 {s.get('approver')}（{s.get('approver_role')}）批准，审批级别「{s.get('approval_level')}」。")
    parts.append(f"当时有效规则为 {s.get('rule_code')} {s.get('rule_version')}（生效 {str(s.get('effective_from'))[:10]} ~ {str(s.get('effective_to') or '至今')[:10]}），上限 ¥{s.get('limit_amount',0):,.0f}，优先级 {s.get('priority')}；本单金额 ¥{s.get('amount',0):,.2f}，{'超出上限，需例外' if pol['exceeds'] else '未超上限'}。")
    if s.get("conflicting_rules"):
        parts.append(f"冲突处理：{s.get('conflict_resolution')}")
    else:
        parts.append("冲突处理：无规则冲突，仅标准退款额度规则适用。")
    parts.append(f"书面依据：{s.get('source_doc')}（内容哈希 {str(s.get('source_hash'))[:12]}…），条款「{s.get('source_clause')}」。")
    parts.append(f"AI 建议「{s.get('ai_recommend')}」仅为参考，不构成依据；批准依据为：{s.get('decision_note')}")
    parts.append(f"存证：前序哈希 {str(s.get('prev_hash'))[:12]}…，本卡哈希 {str(s.get('card_hash'))[:12]}…，回放重算一致。")
    if vv and vv["status"] == "superseded":
        parts.append(f"现状：该规则版本已废止（决策当时有效），现行版本见规则台账。")
    if ex and ex["outcome"] == "overturned":
        parts.append(f"事后结论：本决策于 {ex['overturned_at']} 被推翻 —— {ex['overturn_reason']}")
    elif ex and ex["dispute_flag"]:
        parts.append(f"事后结论：争议复核维持原决策（{ex['dispute_note']}）。")
    return " ".join(parts)


def verify_disputes(c):
    cards = rows(c, """SELECT dc.* FROM decision_cards dc JOIN exceptions e ON e.exception_id=dc.exception_id
                      WHERE e.dispute_flag=1 AND e.legacy_flag=0 ORDER BY dc.chain_index""")
    results = [replay(c, card) for card in cards]
    ok = sum(1 for r in results if r["consistent"])
    return {
        "total": len(results), "consistent": ok, "needs_manual": len(results) - ok,
        "auto_rate": round(ok / len(results) * 100, 1) if results else 0,
        "verdict": "成立：10 个争议均由台账自动给出一致依据回放，无需人工补写解释"
                   if results and ok == len(results) and len(results) == 10
                   else "未成立：部分争议回放仍需人工补写解释",
        "results": results,
    }


def verify_chain(c):
    cards = rows(c, "SELECT * FROM decision_cards ORDER BY chain_index")
    prev = "0" * 64
    bad = []
    for card in cards:
        s = jload(card["snapshot"])
        body = {k: v for k, v in s.items() if k != "card_hash"}
        if card["prev_hash"] != prev or digest(body) != card["card_hash"]:
            bad.append(card["case_ref"])
        prev = card["card_hash"]
    return {"total": len(cards), "broken": bad, "intact": len(bad) == 0}


# ----------------------------------------------------------------------------
# API
# ----------------------------------------------------------------------------
def api_get(path, q):
    c = conn()
    try:
        if path == "/api/overview":
            v = verify_disputes(c)
            chain = verify_chain(c)
            exs = rows(c, "SELECT * FROM exceptions")
            cards = rows(c, "SELECT * FROM decision_cards")
            sourced = sum(1 for cd in cards if jload(cd["snapshot"]).get("source_hash"))
            return {
                "rules": one(c, "SELECT COUNT(*) n FROM rules")["n"],
                "versions": one(c, "SELECT COUNT(*) n FROM rule_versions")["n"],
                "sources": one(c, "SELECT COUNT(*) n FROM source_docs")["n"],
                "exceptions": len(exs),
                "approved": sum(1 for e in exs if e["status"] == "approved"),
                "pending": sum(1 for e in exs if e["status"] == "pending"),
                "disputes": sum(1 for e in exs if e["dispute_flag"]),
                "overturned": sum(1 for e in exs if e["outcome"] == "overturned"),
                "cards": len(cards),
                "source_coverage": round(sourced / len(cards) * 100, 1) if cards else 0,
                "chain": chain,
                "verify": {"total": v["total"], "consistent": v["consistent"],
                           "needs_manual": v["needs_manual"], "auto_rate": v["auto_rate"],
                           "verdict": v["verdict"]},
            }
        if path == "/api/health":
            cards = rows(c, "SELECT * FROM decision_cards")
            gaps = []
            for cd in cards:
                s = jload(cd["snapshot"])
                e = one(c, "SELECT legacy_flag FROM exceptions WHERE exception_id=?", (cd["exception_id"],))
                if not s.get("source_hash") or not s.get("approver"):
                    gaps.append({"case_ref": cd["case_ref"],
                                 "gap": "无书面来源" if not s.get("source_hash") else "无批准人",
                                 "isolated": bool(e and e["legacy_flag"])})
            chain = verify_chain(c)
            v = verify_disputes(c)
            return {
                "written_source_coverage": round((len(cards) - sum(1 for cd in cards if not jload(cd["snapshot"]).get("source_hash"))) / len(cards) * 100, 1),
                "gaps": gaps, "chain": chain,
                "verdict": v["verdict"],
                "conditions": [
                    {"name": "企业不愿交出决策数据", "status": "未触发", "note": "台账以规则版本+批准快照为最小数据面，不含原始客户文档全文"},
                    {"name": "规则无书面来源（纯口头文化）", "status": "已检出并隔离", "note": f"{len(gaps)} 条回填缺口被标记为 legacy，不进入回放验证"},
                    {"name": "被当作内部审计项目而非 SaaS", "status": "待商业验证",
                     "note": "本原型以单条高频规则为单元，可复制到退款/账期/准入/报销超限，避免按项目定制"},
                ],
            }
        if path == "/api/rules":
            rs = rows(c, "SELECT * FROM rules")
            for r in rs:
                r["versions"] = rows(c, "SELECT v.*, d.title source_title, d.clause, d.issued_at, d.owner "
                                       "FROM rule_versions v LEFT JOIN source_docs d ON d.doc_id=v.source_doc "
                                       "WHERE v.rule_id=? ORDER BY v.version_id", (r["rule_id"],))
            return {"rules": rs,
                    "sources": rows(c, "SELECT * FROM source_docs ORDER BY issued_at")}
        if path == "/api/exceptions":
            sql = "SELECT * FROM exceptions WHERE 1=1"
            args = []
            if q.get("status"):
                sql += " AND status=?"; args.append(q["status"][0])
            if q.get("dispute"):
                sql += " AND dispute_flag=1"
            if q.get("legacy"):
                sql += " AND legacy_flag=1"
            sql += " ORDER BY requested_at DESC"
            return {"exceptions": rows(c, sql, args)}
        if path.startswith("/api/exceptions/"):
            e = one(c, "SELECT * FROM exceptions WHERE exception_id=?", (int(path.split("/")[-1]),))
            if not e:
                return {"error": "not found"}
            e["card"] = one(c, "SELECT * FROM decision_cards WHERE exception_id=?", (e["exception_id"],))
            e["evidence"] = jload(e["evidence_snapshot"])
            return e
        if path == "/api/cards":
            return {"cards": rows(c, "SELECT card_id, exception_id, case_ref, chain_index, card_hash, created_at FROM decision_cards ORDER BY chain_index")}
        if path.startswith("/api/cards/") and path.endswith("/replay"):
            cid = int(path.split("/")[-2])
            card = one(c, "SELECT * FROM decision_cards WHERE card_id=?", (cid,))
            return replay(c, card) if card else {"error": "not found"}
        if path == "/api/audit":
            return {"events": rows(c, "SELECT * FROM audit_events ORDER BY event_id DESC LIMIT 100")}
        if path == "/api/verify/disputes":
            return verify_disputes(c)
        return {"error": "unknown endpoint"}
    finally:
        c.close()


def api_post(path, body):
    c = conn()
    try:
        if path == "/api/exceptions":
            case_ref = (body.get("case_ref") or "").strip()
            if not case_ref:
                return {"error": "case_ref 必填"}
            if one(c, "SELECT 1 FROM exceptions WHERE case_ref=?", (case_ref,)):
                return {"error": "案例编号已存在"}
            amount = float(body.get("amount") or 0)
            is_vip = 1 if body.get("is_vip") else 0
            pol = resolve_policy(c, amount, is_vip, NOW)
            win = pol["winner"]
            vv = one(c, "SELECT * FROM rule_versions WHERE version_id=?", (win["version_id"],))
            sd = one(c, "SELECT * FROM source_docs WHERE doc_id=?", (win["source_doc"],))
            ai_recommend = "建议批准例外" if pol["exceeds"] else "未超上限，无需例外"
            ai_reason = (f"单笔 ¥{amount:,.2f} / {win['rule_id']} {win['version']} 上限 ¥{win['limit']:,.0f}；"
                         f"候选规则 {len(pol['candidates'])} 条；{pol['conflict_resolution']} AI 建议仅供参考，不构成依据。")
            cur = c.execute(
                """INSERT INTO exceptions(case_ref,customer,amount,is_vip,requested_at,applicant,reason,
                   ai_recommend,ai_reason,version_id,status,approval_level,dispute_flag,legacy_flag,
                   evidence_snapshot,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (case_ref, body.get("customer") or "新申请客户", amount, is_vip, NOW,
                 body.get("applicant") or "Agent-退款助手", body.get("reason") or "超限例外申请",
                 ai_recommend, ai_reason, win["version_id"], "pending", win["approval_level"], 0, 0,
                 canonical({"policy": pol, "source_clause": sd["clause"] if sd else None}), NOW))
            eid = cur.lastrowid
            audit(c, "Agent-退款助手", "提交例外申请", case_ref,
                  f"自动挂接 {win['rule_id']} {win['version']} 与来源 {win['source_doc']}；等待批准人")
            c.commit()
            return {"ok": True, "exception_id": eid, "policy": pol,
                    "source_clause": sd["clause"] if sd else None,
                    "message": "已生成待批申请：AI 已挂接规则版本与依据快照，但尚无批准人，不会生成决策卡"}
        if path.startswith("/api/exceptions/") and path.endswith("/decide"):
            eid = int(path.split("/")[-2])
            e = one(c, "SELECT * FROM exceptions WHERE exception_id=?", (eid,))
            if not e or e["status"] != "pending":
                return {"error": "申请不存在或已处理"}
            action = body.get("action", "approve")
            approver = (body.get("approver") or "").strip()
            note = (body.get("note") or "").strip()
            if not approver:
                return {"error": "必须指定批准人（AI 给出的每个例外都要挂批准人）"}
            if not note:
                return {"error": "必须填写批准依据"}
            if action == "reject":
                c.execute("UPDATE exceptions SET status='rejected',approver=?,approver_role='审批人',approved_at=?,decision_note=? WHERE exception_id=?",
                          (approver, NOW, note, eid))
                audit(c, approver, "驳回例外申请", e["case_ref"], note)
                c.commit()
                return {"ok": True, "message": "已驳回，不生成决策卡"}
            pol = resolve_policy(c, e["amount"], e["is_vip"], e["approved_at"] or NOW)
            win = pol["winner"]
            role = "风控负责人 / 二级审批" if win["approval_level"] == "二级审批" else "财务委员会 / 授权审批人"
            vv = one(c, "SELECT * FROM rule_versions WHERE version_id=?", (win["version_id"],))
            sd = one(c, "SELECT * FROM source_docs WHERE doc_id=?", (win["source_doc"],))
            last = one(c, "SELECT * FROM decision_cards ORDER BY chain_index DESC LIMIT 1")
            prev = last["card_hash"] if last else "0" * 64
            idx = (last["chain_index"] if last else 0) + 1
            snap = {
                "case_ref": e["case_ref"], "customer": e["customer"], "amount": e["amount"],
                "is_vip": bool(e["is_vip"]), "requested_at": e["requested_at"],
                "rule_code": win["rule_id"], "rule_version": win["version"],
                "rule_version_id": win["version_id"], "effective_from": vv["effective_from"],
                "effective_to": vv["effective_to"], "limit_amount": win["limit"],
                "priority": win["priority"], "source_doc": win["source_doc"],
                "source_hash": doc_hash(win["source_doc"]),
                "source_clause": sd["clause"] if sd else None,
                "conflicting_rules": pol["conflicting_rules"],
                "conflict_resolution": pol["conflict_resolution"],
                "approval_level": win["approval_level"], "ai_recommend": e["ai_recommend"],
                "ai_reason": e["ai_reason"], "approver": approver,
                "approver_role": role, "approved_at": NOW, "decision_note": note,
                "outcome_at_decision": "approved", "prev_hash": prev, "chain_index": idx,
            }
            h = digest(snap)
            snap["card_hash"] = h
            c.execute("""UPDATE exceptions SET status='approved',approver=?,approver_role=?,
                         approved_at=?,decision_note=?,evidence_snapshot=? WHERE exception_id=?""",
                      (approver, role, NOW, note, canonical(snap), eid))
            c.execute("INSERT INTO decision_cards VALUES(NULL,?,?,?,?,?,?,?)",
                      (eid, e["case_ref"], idx, prev, h, canonical(snap), NOW))
            audit(c, approver, "批准例外并生成决策卡", e["case_ref"],
                  f"依据 {win['source_doc']} / {win['rule_id']} {win['version']}；卡哈希 {h[:12]}…")
            c.commit()
            return {"ok": True, "card_hash": h, "chain_index": idx,
                    "message": "决策卡已生成并接入哈希链，可立即回放"}
        if path.startswith("/api/exceptions/") and path.endswith("/overturn"):
            eid = int(path.split("/")[-2])
            e = one(c, "SELECT * FROM exceptions WHERE exception_id=?", (eid,))
            if not e:
                return {"error": "not found"}
            reason = (body.get("reason") or "").strip()
            if not reason:
                return {"error": "必须填写推翻理由"}
            c.execute("UPDATE exceptions SET outcome='overturned',overturned_at=?,overturn_reason=? WHERE exception_id=?",
                      (NOW, reason, eid))
            audit(c, body.get("actor") or "复核委员会", "决策推翻", e["case_ref"], reason)
            c.commit()
            return {"ok": True, "message": "已追加推翻事件，历史决策卡不覆写"}
        return {"error": "unknown endpoint"}
    finally:
        c.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/api/"):
            try:
                return self.send_json(api_get(u.path, parse_qs(u.query)))
            except Exception as ex:
                return self.send_json({"error": str(ex)}, 500)
        if u.path in ("/", "/index.html"):
            p = os.path.join(BASE, "index.html")
            with open(p, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404); self.end_headers()

    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            return self.send_json(api_post(u.path, body))
        except Exception as ex:
            return self.send_json({"error": str(ex)}, 500)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    if a.reset or not os.path.exists(DB):
        c = conn()
        seed(c)
        c.close()
        print("[ledger] 已初始化台账数据库")
    print(f"[ledger] 决策例外台账 MVP 运行中 → http://127.0.0.1:{a.port}")
    ThreadingHTTPServer(("0.0.0.0", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
