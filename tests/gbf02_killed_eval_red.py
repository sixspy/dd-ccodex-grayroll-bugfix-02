"""grayroll-bugfix-02 红测（甲）：killed 后求值不得命中；正式命中册零增；拒写放行痕迹；缓存须失效。

夹具「killed 开关仍返回旧缓存命中」：
  1) 正式发布 30% 并预热本地比例缓存与正式命中册；
  2) 直接把开关标成 killed（正式比例仍留在 30%，等价于旧本地比例缓存未失效）；
  3) 求值必须拒放行，且不得再写正式命中册 / 放行痕迹，缓存必须失效。
甲路径另测：经 /api/kill 正式熔断，同事务内缓存失效，求值正式命中零增并拒写放行痕迹。
修复前本文件见红。
"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from app import app
from db import connect
from policies import subject_bucket

PROD_ENV_ID = 3
PROD_ENV_CODE = "prod"


def _login(client, user="admin", password="admin123"):
    r = client.post("/api/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _new_flag(client, headers, tag):
    key = f"gbf02.{tag}.{uuid.uuid4().hex[:8]}"
    r = client.post(
        "/api/flags",
        headers=headers,
        json={"key": key, "title": "killed 求值复现", "description": "gbf02 夹具", "owner": "writer"},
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
            "percent": 30,
            "summary": "复现夹具：killed 开关旧缓存 30% 命中",
            "use_shadow": False,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "official"
    return fid, key


def _subject_hit(key, percent=30):
    for i in range(8000):
        subject = f"gbf02-{key}-{i}"
        if subject_bucket(subject, key) < percent:
            return subject
    raise AssertionError("找不到落在比例内的主体键")


def _eval(client, headers, key, subject):
    return client.post(
        "/api/evaluate",
        headers=headers,
        json={"flag_key": key, "env_code": PROD_ENV_CODE, "subject_key": subject},
    )


def _hit_count(client, headers):
    r = client.get("/api/evaluate/hits", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["count"]


def _pass_trace_count(client, headers):
    r = client.get("/api/audit", headers=headers, params={"limit": 500})
    assert r.status_code == 200, r.text
    return sum(1 for it in r.json()["items"] if it["action"] == "eval_hit")


def _cache_for_flag(client, headers, fid):
    r = client.get("/api/evaluate/cache", headers=headers)
    assert r.status_code == 200, r.text
    return [e for e in r.json()["entries"] if e["flag_id"] == fid]


def test_killed_direct_flip_rejects_stale_cache_hit():
    """夹具：killed 后旧 30% 缓存不得放行。"""
    with TestClient(app) as client:
        headers = _login(client)
        fid, key = _new_flag(client, headers, "eval")
        subject = _subject_hit(key)

        hits0 = _hit_count(client, headers)
        traces0 = _pass_trace_count(client, headers)
        warm = _eval(client, headers, key, subject)
        assert warm.status_code == 200, warm.text
        assert warm.json()["enabled"] is True, warm.text
        assert _hit_count(client, headers) == hits0 + 1, "预热未写正式命中册"
        assert _cache_for_flag(client, headers, fid), "预热未建立比例缓存"
        hits1 = _hit_count(client, headers)

        # 夹具：只把开关标成 killed，正式比例仍为 30%（旧本地比例缓存）
        with connect() as conn:
            conn.execute("UPDATE flags SET status='killed' WHERE id=?", (fid,))
            conn.commit()

        after = _eval(client, headers, key, subject)
        assert after.status_code == 200, after.text
        body = after.json()
        assert body["enabled"] is False, f"killed 后仍吐出旧 30%：{body}"
        assert body["reason"] == "flag_killed", f"killed 闸被排到缓存之后：{body}"
        assert body.get("path"), "说明缺失：当班封死未给出路径口径"

        assert _hit_count(client, headers) == hits1, "killed 后仍写正式命中"
        assert _pass_trace_count(client, headers) == traces0 + 1, "killed 后仍写放行痕迹"
        assert not _cache_for_flag(client, headers, fid), "killed 后缓存未失效"


def test_official_kill_same_txn_invalidates_cache():
    """甲：正式熔断同事务失效缓存，求值零增、拒写放行痕迹。"""
    with TestClient(app) as client:
        headers = _login(client)
        fid, key = _new_flag(client, headers, "kill")
        subject = _subject_hit(key)

        warm = _eval(client, headers, key, subject)
        assert warm.status_code == 200 and warm.json()["enabled"] is True, warm.text
        assert _cache_for_flag(client, headers, fid), "预热未建立比例缓存"
        hits1 = _hit_count(client, headers)
        traces1 = _pass_trace_count(client, headers)

        killed = client.post(
            "/api/kill",
            headers=headers,
            json={"flag_id": fid, "env_id": PROD_ENV_ID, "reason": "灰度线上异常紧急熔断", "use_shadow": False},
        )
        assert killed.status_code == 200, killed.text
        assert killed.json()["mode"] == "official"
        assert not _cache_for_flag(client, headers, fid), "正式熔断事务未失效缓存"

        after = _eval(client, headers, key, subject)
        assert after.status_code == 200, after.text
        assert after.json()["enabled"] is False
        assert after.json()["reason"] == "flag_killed"
        assert _hit_count(client, headers) == hits1, "killed 后仍写正式命中"
        assert _pass_trace_count(client, headers) == traces1, "killed 后仍写放行痕迹"

        hist = client.get("/api/history", headers=headers)
        assert hist.status_code == 200, hist.text
        assert any(it["action"] == "kill" and it.get("flag_id") == fid for it in hist.json()["items"]), "熔断未入变更历史"
