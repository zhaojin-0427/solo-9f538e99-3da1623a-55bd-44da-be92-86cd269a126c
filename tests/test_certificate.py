"""捐赠证明：合开、整份拒绝、退捐作废换发、换发链查询、并发与回滚。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import add_donation, add_sponsor, issue, trial


def make_cert(client, donation_ids, title="某公益基金会"):
    return client.post(
        "/certificates",
        json={"donation_ids": donation_ids, "title": title},
    )


def valid_certs(client):
    return [c for c in client.get("/certificates").json() if c["status"] == "valid"]


def test_issue_combined_certificate_counts_principal_only(client):
    add_sponsor(client, "甲", 10000, ["p1"])
    d1 = add_donation(client, "p1", 300, donor="张三")
    d2 = add_donation(client, "p1", 500, donor="张三")
    d3 = add_donation(client, "p1", 200, donor="李四")  # 不在证明内

    # 已开汇款单的捐款也可上证明；证明金额只计捐款本金，与配捐额无关。
    t = trial(client)
    assert issue(client, t["id"], d1["id"]).status_code == 201

    r = make_cert(client, [d1["id"], d2["id"]], title="张三")
    assert r.status_code == 201, r.text
    cert = r.json()
    assert cert["title"] == "张三"
    assert cert["status"] == "valid"
    assert cert["total_cents"] == 800  # 300 + 500，只计本金
    assert [l["donation_id"] for l in cert["lines"]] == [d1["id"], d2["id"]]
    assert all(l["amount_cents"] > 0 and not l["refunded"] for l in cert["lines"])
    assert cert["current_certificate_id"] == cert["id"]
    assert cert["replaces_id"] is None and cert["replaced_by_id"] is None

    # 捐款详情能查到当前有效证明编号；d3 没有。
    assert client.get(f"/donations/{d1['id']}").json()["certificate_id"] == cert["id"]
    assert client.get(f"/donations/{d3['id']}").json()["certificate_id"] is None


def test_issue_rejects_refunded_donation_atomically(client):
    d1 = add_donation(client, "p1", 300, donor="张三")
    d2 = add_donation(client, "p1", 500, donor="张三")
    assert client.post(f"/donations/{d2['id']}/refund", json={}).status_code == 200

    r = make_cert(client, [d1["id"], d2["id"]])
    assert r.status_code == 409
    assert "已退捐" in r.json()["detail"]
    # 整份拒绝：一份证明也没开出来，d1 仍可再开。
    assert client.get("/certificates").json() == []
    ok = make_cert(client, [d1["id"]])
    assert ok.status_code == 201


def test_issue_rejects_donation_already_on_valid_certificate(client):
    d1 = add_donation(client, "p1", 300, donor="张三")
    d2 = add_donation(client, "p1", 500, donor="张三")
    first = make_cert(client, [d1["id"]])
    assert first.status_code == 201

    r = make_cert(client, [d1["id"], d2["id"]])
    assert r.status_code == 409
    assert "已列在有效证明上" in r.json()["detail"]
    # 整份拒绝：d2 未被卷入，有效证明仍只有第一份。
    certs = valid_certs(client)
    assert len(certs) == 1 and certs[0]["id"] == first.json()["id"]
    assert make_cert(client, [d2["id"]]).status_code == 201


def test_issue_unknown_donation_rejected(client):
    d1 = add_donation(client, "p1", 300)
    assert make_cert(client, [d1["id"], 9999]).status_code == 404
    assert client.get("/certificates").json() == []
    assert client.get("/certificates/1").status_code == 404


def test_issue_validates_input(client):
    d1 = add_donation(client, "p1", 300)
    assert make_cert(client, []).status_code == 422
    assert make_cert(client, [d1["id"]], title="  ").status_code == 422
    # 重复编号去重后可正常合开
    r = make_cert(client, [d1["id"], d1["id"]])
    assert r.status_code == 201
    assert len(r.json()["lines"]) == 1


def test_refund_voids_and_reissues_certificate(client):
    d1 = add_donation(client, "p1", 300, donor="张三")
    d2 = add_donation(client, "p1", 500, donor="张三")
    d3 = add_donation(client, "p1", 200, donor="张三")
    cert = make_cert(client, [d1["id"], d2["id"], d3["id"]], title="张三").json()
    assert cert["total_cents"] == 1000

    assert client.post(f"/donations/{d2['id']}/refund", json={}).status_code == 200

    # 原证明作废，但原号、明细、金额照查。
    old = client.get(f"/certificates/{cert['id']}").json()
    assert old["status"] == "void"
    assert old["voided_at"] is not None
    assert old["total_cents"] == 1000
    assert len(old["lines"]) == 3
    refunded_line = next(l for l in old["lines"] if l["donation_id"] == d2["id"])
    assert refunded_line["refunded"] is True

    # 按原抬头换发新编号证明，只含未退款项。
    new_id = old["current_certificate_id"]
    assert new_id is not None and new_id != cert["id"]
    assert old["replaced_by_id"] == new_id
    new = client.get(f"/certificates/{new_id}").json()
    assert new["status"] == "valid"
    assert new["title"] == "张三"
    assert new["replaces_id"] == cert["id"]
    assert new["total_cents"] == 500  # 300 + 200
    assert {l["donation_id"] for l in new["lines"]} == {d1["id"], d3["id"]}
    assert all(not l["refunded"] for l in new["lines"])

    # 已退款项不在任何有效证明上；未退款项指向新证明。
    assert client.get(f"/donations/{d2['id']}").json()["certificate_id"] is None
    assert client.get(f"/donations/{d1['id']}").json()["certificate_id"] == new_id


def test_consecutive_refunds_chain_to_current_certificate(client):
    ids = [add_donation(client, "p1", 100 * (i + 1), donor="张三")["id"] for i in range(3)]
    c1 = make_cert(client, ids, title="张三").json()

    client.post(f"/donations/{ids[0]}/refund", json={})
    c2 = client.get(f"/certificates/{c1['id']}").json()["current_certificate_id"]
    client.post(f"/donations/{ids[1]}/refund", json={})

    # 链：c1 -> c2 -> c3；查任一旧号都找到当前有效证明 c3。
    c3 = client.get(f"/certificates/{c2}").json()["current_certificate_id"]
    assert len({c1["id"], c2, c3}) == 3
    for old_id in (c1["id"], c2):
        got = client.get(f"/certificates/{old_id}").json()
        assert got["status"] == "void"
        assert got["current_certificate_id"] == c3
    head = client.get(f"/certificates/{c3}").json()
    assert head["status"] == "valid"
    assert head["title"] == "张三"
    assert [l["donation_id"] for l in head["lines"]] == [ids[2]]
    assert head["total_cents"] == 300


def test_refund_all_leaves_no_valid_certificate(client):
    d1 = add_donation(client, "p1", 300, donor="张三")
    d2 = add_donation(client, "p1", 500, donor="张三")
    cert = make_cert(client, [d1["id"], d2["id"]]).json()

    client.post(f"/donations/{d1['id']}/refund", json={})
    mid = client.get(f"/certificates/{cert['id']}").json()["current_certificate_id"]
    assert mid is not None
    client.post(f"/donations/{d2['id']}/refund", json={})

    # 款项退完：查任一旧号都显示无有效证明。
    first = client.get(f"/certificates/{cert['id']}").json()
    assert first["status"] == "void"
    assert first["replaced_by_id"] == mid  # 直接后继仍可查
    assert first["current_certificate_id"] is None
    last = client.get(f"/certificates/{mid}").json()
    assert last["status"] == "void"
    assert last["replaced_by_id"] is None  # 退完无换发
    assert last["current_certificate_id"] is None
    assert valid_certs(client) == []


def test_concurrent_issue_same_donation_only_one_wins(client):
    d1 = add_donation(client, "p1", 300, donor="张三")
    d2 = add_donation(client, "p1", 500, donor="张三")

    def attempt(ids):
        return make_cert(client, ids).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, [[d1["id"], d2["id"]]] * 8))
    assert results.count(201) == 1
    assert results.count(409) == 7
    # 每笔款项至多对应一份有效证明。
    certs = valid_certs(client)
    assert len(certs) == 1
    assert certs[0]["total_cents"] == 800


def test_concurrent_issue_and_refund_keep_invariants(client):
    donations = [add_donation(client, "p1", 100, donor="张三")["id"] for _ in range(4)]
    target = donations[1]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_issue = pool.submit(make_cert, client, donations)
        f_refund = pool.submit(client.post, f"/donations/{target}/refund", json={})
        issue_resp = f_issue.result()
        refund_resp = f_refund.result()
    assert refund_resp.status_code == 200

    # 无论谁先谁后：已退款项绝不出现在有效证明中，每笔至多一份有效证明。
    seen = set()
    for cert in valid_certs(client):
        for line in cert["lines"]:
            assert line["donation_id"] != target
            assert not line["refunded"]
            assert line["donation_id"] not in seen
            seen.add(line["donation_id"])
    if issue_resp.status_code == 201:
        # 开证成功后退捐：应已换发，剩余三笔在新证明上。
        assert seen == set(donations) - {target}
    else:
        # 退捐在先：整份申请被拒，无有效证明。
        assert issue_resp.status_code == 409
        assert seen == set()


def test_failed_reissue_rolls_back_refund_and_certificate(client, monkeypatch):
    d1 = add_donation(client, "p1", 300, donor="张三")
    d2 = add_donation(client, "p1", 500, donor="张三")
    cert = make_cert(client, [d1["id"], d2["id"]]).json()

    from app import service as service_mod

    def boom(self, conn, certificate_id, now):
        raise RuntimeError("模拟写入失败")

    monkeypatch.setattr(
        service_mod.MatchingService, "_void_and_reissue_certificate", boom
    )
    with pytest.raises(RuntimeError):
        client.post(f"/donations/{d1['id']}/refund", json={})
    monkeypatch.undo()

    # 写入失败：退捐与原证明状态照旧。
    donation = client.get(f"/donations/{d1['id']}").json()
    assert donation["status"] != "已退捐"
    assert donation["refunded_at"] is None
    got = client.get(f"/certificates/{cert['id']}").json()
    assert got["status"] == "valid"
    assert got["current_certificate_id"] == cert["id"]

    # 恢复后同一退捐可正常完成作废+换发。
    assert client.post(f"/donations/{d1['id']}/refund", json={}).status_code == 200
    got = client.get(f"/certificates/{cert['id']}").json()
    assert got["status"] == "void"
    new_id = got["current_certificate_id"]
    assert new_id is not None
    assert [l["donation_id"] for l in client.get(f"/certificates/{new_id}").json()["lines"]] == [d2["id"]]


def test_certificate_chain_survives_restart(client_factory):
    c1 = client_factory()
    d1 = add_donation(c1, "p1", 300, donor="张三")
    d2 = add_donation(c1, "p1", 500, donor="张三")
    cert = make_cert(c1, [d1["id"], d2["id"]], title="张三").json()
    c1.post(f"/donations/{d1['id']}/refund", json={})
    new_id = c1.get(f"/certificates/{cert['id']}").json()["current_certificate_id"]

    # 模拟重启：同一个 SQLite 文件重新进入 lifespan。
    client_factory.stop(c1)
    c2 = client_factory()

    old = c2.get(f"/certificates/{cert['id']}").json()
    assert old["status"] == "void"
    assert old["total_cents"] == 800
    assert old["current_certificate_id"] == new_id
    head = c2.get(f"/certificates/{new_id}").json()
    assert head["status"] == "valid"
    assert head["title"] == "张三"
    assert [l["donation_id"] for l in head["lines"]] == [d2["id"]]

    # 重启后继续退捐，链继续生长。
    c2.post(f"/donations/{d2['id']}/refund", json={})
    assert c2.get(f"/certificates/{cert['id']}").json()["current_certificate_id"] is None
    assert c2.get("/certificates").json() != []
