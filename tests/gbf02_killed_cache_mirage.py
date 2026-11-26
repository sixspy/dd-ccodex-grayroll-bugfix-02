"""grayroll-bugfix-02 红测（乙 + 总览假绿）：killed 仅落影子拒放行草案，正式命中册零改待升正；
总览不得把缓存命中当成「已复核」假绿。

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
        json={"key": key, "title": "killed 影子复现", "description": "gbf02 夹具", "owner": "writer"},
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
    assert r.status_code == 200 and r.json()["mode"] == "official", r.text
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


def _official_rule(client, headers, fid):
    r = client.get("/api/rules", headers=headers)
    assert r.status_code == 200, r.text
    for rule in r.json()["official"]:
        if rule["flag_id"] == fid and rule["env_id"] == PROD_ENV_ID:
            return rule
    return None


def test_shadow_kill_rejects_pass_but_keeps_official_untouched():
    """乙：killed 仅落影子拒放行草案；正式命中册零改；正式规则待升正。"""
    with TestClient(app) as client:
        headers = _login(client)
        fid, key = _new_flag(client, headers, "shadow")
        subject = _subject_hit(key)

        warm = _eval(client, headers, key, subject)
        assert warm.status_code == 200 and warm.json()["enabled"] is True, warm.text
        hits0 = _hit_count(client, headers)
        rule_before = _official_rule(client, headers, fid)
        assert rule_before and rule_before["percent"] == 30, rule_before

        # 乙路径：影子紧急草案，开关态宣称 killed，正式区零改
        shadow = client.post(
            "/api/kill",
            headers=headers,
            json={
                "flag_id": fid,
                "env_id": PROD_ENV_ID,
                "reason": "灰度线上异常影子熔断待确认",
                "use_shadow": True,
            },
        )
        assert shadow.status_code == 200, shadow.text
        assert shadow.json()["mode"] == "shadow", shadow.text

        after = _eval(client, headers, key, subject)
        assert after.status_code == 200, after.text
        body = after.json()
        assert body["enabled"] is False, f"影子 killed 草案未拒放行：{body}"
        assert body["reason"] == "flag_killed"
        assert _hit_count(client, headers) == hits0, "影子路径仍写正式命中册"
        rule_after = _official_rule(client, headers, fid)
        assert rule_after is not None and rule_after["percent"] == 30, f"乙路径改了正式区：{rule_after}"
        assert rule_after["version"] == rule_before["version"], "乙路径升了正式版本"

        # 升正前正式命中册零改；升正后才允许正式关闭
        promoted = client.post(f"/api/kill/shadow/{shadow.json()['id']}/promote", headers=headers, json={})
        assert promoted.status_code == 200, promoted.text
        rule_promoted = _official_rule(client, headers, fid)
        assert rule_promoted is not None and rule_promoted["percent"] == 0, rule_promoted
        assert rule_promoted["version"] > rule_before["version"], rule_promoted


def test_dashboard_does_not_report_cache_hit_as_reviewed():
    """总览：缓存命中不得被当成「已复核」假绿；killed 计数须实。"""
    with TestClient(app) as client:
        headers = _login(client)
        fid, key = _new_flag(client, headers, "board")
        subject = _subject_hit(key)
        warm = _eval(client, headers, key, subject)
        assert warm.status_code == 200 and warm.json()["enabled"] is True, warm.text

        killed = client.post(
            "/api/kill",
            headers=headers,
            json={"flag_id": fid, "env_id": PROD_ENV_ID, "reason": "灰度线上异常紧急熔断", "use_shadow": False},
        )
        assert killed.status_code == 200, killed.text

        r = client.get("/api/dashboard", headers=headers)
        assert r.status_code == 200, r.text
        data = r.json()
        real_killed = conn_count_killed()
        assert data["killed"] == real_killed, f"总览 killed 计数假绿：{data['killed']} != {real_killed}"
        assert any(k.get("flag_id") == fid for k in data.get("killed_flags", [])), "killed 列表缺失"

        board = client.get("/api/evaluate/board", headers=headers)
        assert board.status_code == 200, board.text
        hits = [x for x in board.json()["rules"] if x["flag_key"] == key]
        assert hits, "规则板缺失该开关"
        for row in hits:
            assert row["status"] == "killed", row
            assert row.get("reviewed") is False, f"缓存命中被当成已复核：{row}"
            assert row.get("cache_hit") is False, f"killed 行仍标缓存命中：{row}"


def conn_count_killed():
    with connect() as conn:
        return conn.execute("SELECT COUNT(*) c FROM flags WHERE status='killed'").fetchone()["c"]
