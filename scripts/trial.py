#!/usr/bin/env python3
"""Live HTTP trial against a running stack (scripts/run-local.sh or compose).

Covers:
  A. in-flight publish (two landings, adjustable interval) + drain + success bundle
  B. capture timeout (>3s agent latency) -> no download, resume -> late report
     from round 1 cannot change its verdict or interfere with round 2
  C. injected one-shot agent failure -> immediate failure + resume
  D. slow digest (post-capture) -> acceptance resumes right after capture;
     publish + next backup during digest; two-open-round budget enforced
  E. digest failure -> only this round closes, page reason, no download

Stdlib only.  Usage: scripts/trial.py [web_base_url]
"""
from __future__ import annotations

import io
import json
import sys
import time
import urllib.error
import urllib.request
import zipfile

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PASS = "✅"
FAIL = "❌"


def call(method: str, path: str, body=None, base: str = BASE):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, (json.loads(raw) if raw else None), raw
            return resp.status, None, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw), raw
        except Exception:
            return exc.code, None, raw


def wait_round(rid: str, timeout: float = 20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st, d, _ = call("GET", f"/api/rounds/{rid}")
        r = d["round"]
        if r["terminal"]:
            return r
        time.sleep(0.1)
    raise AssertionError(f"round {rid} did not finish in {timeout}s")


def wait_download(rid: str, timeout: float = 5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st, d, _ = call("GET", f"/api/rounds/{rid}")
        if d["round"]["download_available"]:
            return True
        time.sleep(0.1)
    return False


def check(name: str, ok: bool, detail: str = ""):
    print(f"  {PASS if ok else FAIL} {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        check.failed += 1


check.failed = 0


def scenario_a():
    print("\n=== 试跑 A：在途发布 → 等写齐两卷 → 双卷成功 → 整组下载 ===")
    call("PUT", "/api/agents/index/config",
         {"delay_seconds": 0.2, "fail_mode": "none", "digest_delay_seconds": 0, "digest_fail_mode": "none"})
    call("PUT", "/api/agents/blobs/config",
         {"delay_seconds": 0.2, "fail_mode": "none", "digest_delay_seconds": 0, "digest_fail_mode": "none"})

    st, d, _ = call("POST", "/api/artifacts",
                    {"name": "试跑A-在途制品", "interval_seconds": 2.0})
    aid = d["artifact"]["id"]
    check("发布被接单 (201)", st == 201, aid)
    time.sleep(0.3)  # let the first (blob) landing happen, interval still pending

    t0 = time.monotonic()
    st, d, _ = call("POST", "/api/backup/start")
    rid = d["round"]["id"]
    check("备份轮次启动 (201)", st == 201, rid)

    st2, d2, _ = call("POST", "/api/backup/start")
    check("并发第二轮被拒 (409, 一次只跑一轮)", st2 == 409
          and d2["error_code"] == "round_already_active", f"status={st2}")

    st3, d3, _ = call("POST", "/api/artifacts", {"name": "备份期间"})
    check("暂停接单期间发布被拒 (409)", st3 == 409
          and d3["error_code"] == "acceptance_paused", f"status={st3}")

    r = wait_round(rid)
    wall = time.monotonic() - t0
    check("轮次判定成功", r["state"] == "success", r["state"])
    # 0.3s of the 2.0s interval elapsed before backup started.
    check("确实先排空在途写入 (~1.7s)", r["drain_seconds"] >= 1.55,
          f"drain={r['drain_seconds']:.2f}s wall={wall:.2f}s")
    check("两卷都按时回报成功",
          all(x.get("ok") for x in r["reports"].values()),
          ", ".join(f"{k}:{x.get('ok')}" for k, x in r["reports"].items()))

    st, s, _ = call("GET", "/api/state")
    check("成功后立即恢复接单", s["accepting"] is True and s["active_round_id"] is None)

    art = next(a for a in s["artifacts"] if a["id"] == aid)
    gap = art["index_at_unix"] - art["blob_at_unix"]
    check("两次落盘间隔可调且真实生效 (~2.0s)", gap >= 1.9, f"gap={gap:.2f}s")

    check("整组 zip 变为可下载", wait_download(rid))
    st, _, raw = call("GET", f"/api/rounds/{rid}/download")
    check("下载返回 zip (200)", st == 200 and raw[:2] == b"PK", f"{len(raw)} bytes")
    zf = zipfile.ZipFile(io.BytesIO(raw))
    names = zf.namelist()
    man = json.loads(zf.read("manifest.json"))
    check("zip 含 manifest 且轮次号一致", man["round_id"] == rid)
    check("zip 同时含 index/ 与 blobs/ 同轮快照",
          any(n.startswith("index/") for n in names)
          and any(n.startswith("blobs/") for n in names),
          f"{len(names)} entries")
    check("zip 含两卷摘要清单（抓取后后台计算）",
          "index/_digest_manifest.json" in names
          and "blobs/_digest_manifest.json" in names)
    bd = json.loads(zf.read("blobs/_digest_manifest.json"))
    check("摘要清单轮次号一致且逐文件带 sha256",
          bd["round_id"] == rid
          and all(len(f["sha256"]) == 64 for f in bd["file_manifest"]))
    print(f"  ℹ zip entries: {names[:6]}{' ...' if len(names) > 6 else ''}")


def scenario_b():
    print("\n=== 试跑 B：抓取超时（索引卷延迟 4.5s > 3s 窗口）+ 迟到回报隔离 ===")
    call("PUT", "/api/agents/index/config", {"delay_seconds": 4.5, "fail_mode": "none"})
    call("PUT", "/api/agents/blobs/config", {"delay_seconds": 0.2, "fail_mode": "none"})

    t0 = time.monotonic()
    st, d, _ = call("POST", "/api/backup/start")
    rid1 = d["round"]["id"]
    r1 = wait_round(rid1, timeout=8)
    elapsed = time.monotonic() - t0
    check("首轮在 ~3s 窗口处判超时失败",
          r1["state"] == "failed" and r1["failure_code"] == "capture_timeout",
          f"{r1['state']}/{r1.get('failure_code')} after {elapsed:.2f}s")
    check("判定耗时被 3s 窗口卡住 (<3.6s)", elapsed < 3.6, f"{elapsed:.2f}s")

    st, s, _ = call("GET", "/api/state")
    check("超时后立即恢复接单", s["accepting"] is True)
    st, _, _ = call("GET", f"/api/rounds/{rid1}/download")
    check("失败轮不提供下载 (409)", st == 409, f"status={st}")

    # Heal and immediately run the next round (while round-1 index call sleeps).
    call("PUT", "/api/agents/index/config", {"delay_seconds": 0.15})
    st, d, _ = call("POST", "/api/backup/start")
    check("恢复后可立即发起下一轮 (201)", st == 201)
    rid2 = d["round"]["id"]
    r2 = wait_round(rid2)
    check("第二轮成功", r2["state"] == "success", r2["state"])
    check("第二轮整组可下载", wait_download(rid2))

    # Wait for round 1's late report (4.5s agent latency).
    late = None
    end = time.monotonic() + 6
    while time.monotonic() < end:
        _, dd, _ = call("GET", f"/api/rounds/{rid1}")
        if dd["round"]["late_report_count"] >= 1:
            late = dd["round"]
            break
        time.sleep(0.2)
    check("首轮收到迟到回报并归档", late is not None)
    if late:
        lr = late["late_reports"][0]
        check("迟到的是索引卷且实际成功", lr["label"] == "index" and lr["report"]["ok"] is True)
        check("迟到回报未改动原结果（仍 timeout 失败）",
              late["state"] == "failed" and late["failure_code"] == "capture_timeout")

    _, d2, _ = call("GET", f"/api/rounds/{rid2}")
    r2f = d2["round"]
    check("下一轮没有被迟到回报干扰（成功且无迟到记录）",
          r2f["state"] == "success" and r2f["late_report_count"] == 0
          and all(x.get("ok") for x in r2f["reports"].values()))


def scenario_c():
    print("\n=== 试跑 C：快照端注入一次性失败 → 立即失败恢复；慢卷回报转迟到 ===")
    call("PUT", "/api/agents/index/config", {"delay_seconds": 1.2, "fail_mode": "none"})
    call("PUT", "/api/agents/blobs/config", {"delay_seconds": 0.1, "fail_mode": "none"})
    call("PUT", "/api/agents/blobs/config", {"fail_once": True})

    t0 = time.monotonic()
    st, d, _ = call("POST", "/api/backup/start")
    rid = d["round"]["id"]
    r = wait_round(rid)
    elapsed = time.monotonic() - t0
    check("任一卷失败立即判定 agent_failure",
          r["state"] == "failed" and r["failure_code"] == "agent_failure",
          f"after {elapsed:.2f}s")
    check("没有干等慢卷/窗口 (<0.7s)", elapsed < 0.7, f"{elapsed:.2f}s")
    st, s, _ = call("GET", "/api/state")
    check("失败后立即恢复接单", s["accepting"] is True)
    st, _, _ = call("GET", f"/api/rounds/{rid}/download")
    check("该轮不提供下载 (409)", st == 409)

    end = time.monotonic() + 4
    late = None
    while time.monotonic() < end:
        _, dd, _ = call("GET", f"/api/rounds/{rid}")
        if dd["round"]["late_report_count"] >= 1:
            late = dd["round"]
            break
        time.sleep(0.15)
    check("慢索引卷随后的成功回报作为迟到归档，不改结果",
          late is not None and late["state"] == "failed"
          and any(x["label"] == "index" and x["report"]["ok"] for x in late["late_reports"]))


def wait_package(rid: str, state: str, timeout: float = 20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st, d, _ = call("GET", f"/api/rounds/{rid}")
        r = d["round"]
        if r["package"]["state"] == state:
            return r
        time.sleep(0.1)
    raise AssertionError(f"round {rid} package did not reach {state} in {timeout}s")


def scenario_d():
    print("\n=== 试跑 D：慢摘要不堵接单 —— 摘要期间发布 + 再发备份 + 未结案上限 ===")
    call("PUT", "/api/agents/index/config",
         {"delay_seconds": 0.2, "fail_mode": "none", "digest_delay_seconds": 4.0, "digest_fail_mode": "none"})
    call("PUT", "/api/agents/blobs/config",
         {"delay_seconds": 0.2, "fail_mode": "none", "digest_delay_seconds": 4.0, "digest_fail_mode": "none"})

    t0 = time.monotonic()
    st, d, _ = call("POST", "/api/backup/start")
    rid1 = d["round"]["id"]
    r1 = wait_round(rid1, timeout=8)
    capture_elapsed = time.monotonic() - t0
    check("抓取成功且不等 4s 摘要就判定 (<1.5s)",
          r1["state"] == "success" and capture_elapsed < 1.5,
          f"{r1['state']} after {capture_elapsed:.2f}s")

    st, s, _ = call("GET", "/api/state")
    check("摘要进行中接单已恢复", s["accepting"] is True and s["active_round_id"] is None)
    r1_now = next(r for r in s["rounds"] if r["id"] == rid1)
    check("第一轮成包状态=摘要计算中，暂不可下载",
          r1_now["package"]["state"] == "digesting"
          and r1_now["download_available"] is False,
          r1_now["package"]["state"])
    check("未结案计数 1/2", s["open_rounds"] == 1 and s["max_open_rounds"] == 2,
          f"{s['open_rounds']}/{s['max_open_rounds']}")

    st, d, _ = call("POST", "/api/artifacts", {"name": "试跑D-摘要期间发布", "interval_seconds": 0.1})
    check("慢摘要期间可发布制品 (201)", st == 201, d["artifact"]["id"] if st == 201 else str(st))

    st, d, _ = call("POST", "/api/backup/start")
    check("慢摘要期间可发起第二轮 (201)", st == 201)
    rid2 = d["round"]["id"]
    r2 = wait_round(rid2)
    check("第二轮抓取也成功", r2["state"] == "success", r2["state"])

    st, s, _ = call("GET", "/api/state")
    check("两轮都在摘要 → 未结案 2/2", s["open_rounds"] == 2, f"{s['open_rounds']}")
    st, d, _ = call("POST", "/api/backup/start")
    check("未结案满额 → 第三轮被拒 (409 too_many_open_rounds)",
          st == 409 and d["error_code"] == "too_many_open_rounds", f"status={st}")
    st, s, _ = call("GET", "/api/state")
    check("满额拒绝不改变接单状态", s["accepting"] is True and s["active_round_id"] is None)

    # Reset digest latency, then both rounds must finish packaging.
    call("PUT", "/api/agents/index/config", {"digest_delay_seconds": 0})
    call("PUT", "/api/agents/blobs/config", {"digest_delay_seconds": 0})
    check("第一轮摘要+打包完成后开放下载", wait_download(rid1, timeout=12))
    check("第二轮摘要+打包完成后开放下载", wait_download(rid2, timeout=12))
    st, _, raw = call("GET", f"/api/rounds/{rid1}/download")
    check("第一轮 zip 可下载且含摘要清单", st == 200 and raw[:2] == b"PK"
          and "blobs/_digest_manifest.json" in zipfile.ZipFile(io.BytesIO(raw)).namelist())

    end = time.monotonic() + 8
    open_left = None
    while time.monotonic() < end:
        _, s, _ = call("GET", "/api/state")
        open_left = s["open_rounds"]
        if open_left == 0:
            break
        time.sleep(0.2)
    check("两轮均已结案 (open=0)", open_left == 0, f"open={open_left}")


def scenario_e():
    print("\n=== 试跑 E：摘要失败只结案本轮 —— 页面有原因、不供下载、接单不受影响 ===")
    call("PUT", "/api/agents/index/config",
         {"delay_seconds": 0.2, "fail_mode": "none", "digest_delay_seconds": 0, "digest_fail_once": True})
    call("PUT", "/api/agents/blobs/config",
         {"delay_seconds": 0.2, "fail_mode": "none", "digest_delay_seconds": 0, "digest_fail_mode": "none"})

    st, d, _ = call("POST", "/api/backup/start")
    rid = d["round"]["id"]
    r = wait_round(rid)
    check("抓取本身成功", r["state"] == "success", r["state"])
    r = wait_package(rid, "failed")
    check("成包判定 digest_failed 且给出原因",
          r["package"]["failure_code"] == "digest_failed"
          and bool(r["package"]["failure_message"]),
          r["package"].get("failure_message") or "")
    check("该轮已结案", r["closed"] is True)

    st, d, _ = call("GET", f"/api/rounds/{rid}/download")
    check("摘要失败轮不提供下载 (409 package_failed)",
          st == 409 and d["error_code"] == "package_failed", f"status={st}")
    st, s, _ = call("GET", "/api/state")
    check("接单未受影响", s["accepting"] is True)

    st, d, _ = call("POST", "/api/backup/start")
    check("可立即发起下一轮 (201)", st == 201)
    rid2 = d["round"]["id"]
    r2 = wait_round(rid2)
    check("下一轮抓取成功并可下载",
          r2["state"] == "success" and wait_download(rid2, timeout=8))


if __name__ == "__main__":
    print(f"针对 {BASE} 执行实况试跑")
    try:
        scenario_a()
        scenario_b()
        scenario_c()
        scenario_d()
        scenario_e()
    except Exception as exc:
        print(f"{FAIL} 试跑脚本异常: {type(exc).__name__}: {exc}")
        raise
    print(f"\n结果：{ '全部通过' if check.failed == 0 else str(check.failed) + ' 项失败'}")
    sys.exit(1 if check.failed else 0)
