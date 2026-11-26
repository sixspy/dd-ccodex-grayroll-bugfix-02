"""grayroll-bugfix-02 红测（并发）：两路抢「同开关求值缓存互斥」，落败只留争用记录。

duel_eval_ignore_killed：两路并发求值同一 killed 开关，互斥保证至多一路落正式命中册；
落败只留争用记录，不得双成。争用段独立于取舍，不因 killed 闸提前返回而跳过。

修复前本文件见红。
"""
from __future__ import annotations

import threading
import uuid

from fastapi.testclient import TestClient

from app import app
from db import connect
from policies import subject_bucket

PROD_ENV_ID = 3
PROD_ENV_CODE = "prod"
CACHE_LOCK = "flag-eval-cache:"


def _login(client, user="admin", password="admin123"):
    r = client.post("/api/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _new_flag(client, headers, tag, percent=30):
    key = f"gbf02.{tag}.{uuid.uuid4().hex[:8]}"
    r = client.post(
        "/api/flags",
        headers=headers,
        json={"key": key, "title": "killed 争用复现", "description": "gbf02 夹具", "owner": "writer"},
    )
    assert r.status_code == 200, r.text
    fid = r.json()["id"]
    r = client.post(
        "/api/releases/publish",
        headers=headers,
        json={
            "flag_id": fid,
            "env_id": PROD_ENV_ID,
            "kind": "percent",
            "percent": percent,
            "summary": "复现夹具：killed 开关旧缓存 30% 命中",
            "use_shadow": False,
        },
    )
    assert r.status_code == 200 and r.json()["mode"] == "official", r.text
    return fid, key


def _subject_hit(key, percent=30):
    for i in range(8000):
        subject = f"gbf02-{key}-{i}"
        if subject_bucket(subject, key) < percent:
            return subject
    raise AssertionError("找不到落在比例内的主体键")


def _logins():
    """两个独立会话（双会话）。"""
    out = []
    for _ in range(2):
        with TestClient(app) as c:
            out.append(_login(c))
    return out


def test_duel_eval_ignore_killed_no_double_win():
    with TestClient(app) as client:
        setup_headers = _login(client)
        fid, key = _new_flag(client, setup_headers, "duel", percent=30)
        # 与夹具同口径：killed 开关仍带 30% 正式比例（旧缓存位）
        with connect() as conn:
            conn.execute("UPDATE flags SET status='killed' WHERE id=?", (fid,))
            conn.commit()
        subject = _subject_hit(key)

        barriers = threading.Barrier(2)
        results = []
        lock = threading.Lock()

        headers_a, headers_b = _logins()

        def one(headers, tag):
            with TestClient(app) as c:
                barriers.wait()
                r = c.post(
                    "/api/evaluate",
                    headers=headers,
                    json={"flag_key": key, "env_code": PROD_ENV_CODE, "subject_key": subject},
                )
                with lock:
                    results.append({"tag": tag, "status": r.status_code, "body": r.json()})

        t1 = threading.Thread(target=one, args=(headers_a, "A"))
        t2 = threading.Thread(target=one, args=(headers_b, "B"))
        t1.start(); t2.start(); t1.join(); t2.join()

        assert len(results) == 2, results
        # killed 闸当班封死：两路都不得放行
        for res in results:
            assert res["status"] == 200, res
            assert res["body"]["enabled"] is False, f"killed 开关被放行：{res}"
            assert res["body"]["reason"] == "flag_killed", res

        # 两路抢「同开关求值缓存互斥」：至多一路拿锁，另一路落败只留争用记录
        with connect() as conn:
            cache_key = f"{CACHE_LOCK}{fid}:{PROD_ENV_ID}"
            marks = conn.execute(
                "SELECT * FROM contention_marks WHERE lock_key=?", (cache_key,)
            ).fetchall()
            hits = conn.execute(
                "SELECT COUNT(*) c FROM eval_hits WHERE flag_id=? AND env_id=?",
                (fid, PROD_ENV_ID),
            ).fetchone()["c"]
        # 互斥段独立于取舍：既不是双成也不允许零记录（两路均须经互斥段落争用）
        assert len(results) == 2
        assert hits <= 1, f"双成：killed 后仍有 {hits} 条正式命中"
        assert hits == 0, "killed 后正式命中册非零"
        # 争用记录：两路并发至少一路落败并留痕（胜者拿锁、败者记 contention）
        assert len(marks) >= 1, f"并发落败未留争用记录：{marks}"
